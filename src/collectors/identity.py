"""Conservative article identity evidence shared by collection and staging."""

from collections import defaultdict
from dataclasses import dataclass
import re
from urllib.parse import parse_qsl, urlencode, urlparse
from uuid import UUID

from bs4 import BeautifulSoup

from src.utils.urls import clean_tracking_params, extract_domain


YAHOO = "Yahoo News"
MSN = "MSN"
PLATFORMS = (YAHOO, MSN)
PLATFORM_ADAPTERS = {"YahooAdapter": YAHOO, "MSNAdapter": MSN}
_MSN_ARTICLE = re.compile(r"^/([a-z]{2}-[a-z]{2})/[^?#]+/ar-(AA[A-Za-z0-9]+)(?:/)?$", re.ASCII)


def platform_for_url(url):
    host = extract_domain(url)
    if not host:
        return None
    for domain, platform in (("yahoo.com", YAHOO), ("msn.com", MSN)):
        if host == domain or host.endswith("." + domain):
            return platform
    return None


def declared_article_platforms(article):
    """Recognized platform evidence from the local record and its adapter."""
    return {platform for platform in (article.platform, PLATFORM_ADAPTERS.get(article.source_adapter))
            if platform in PLATFORMS}


def canonicalize_url_key(url):
    clean = clean_tracking_params(url)
    if not clean:
        return ""
    parts = urlparse(clean)
    port = parts.port
    host = parts.hostname
    if port is not None and (parts.scheme, port) not in (("http", 80), ("https", 443)):
        host = f"{host}:{port}"
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    # Stable sorting by name preserves the order of values for repeated functional keys.
    query = urlencode(sorted(pairs, key=lambda pair: pair[0]))
    return parts._replace(netloc=host, query=query, fragment="").geturl()


def msn_article_key(url):
    if platform_for_url(url) == MSN:
        match = _MSN_ARTICLE.fullmatch(urlparse(url).path)
        if match:
            parts = urlparse(url)
            # A functional query can change article routing or edition.
            if not urlparse(clean_tracking_params(url)).query and not parts.params:
                return MSN, match[1], match[2]
    return None


def msn_identity_changed(requested_url, final_url):
    requested_key = msn_article_key(requested_url)
    final_key = msn_article_key(final_url)
    return bool(requested_key and final_key and requested_key != final_key)


def _yahoo_uuid(html, include_article_container=False):
    soup = BeautifulSoup(html, "html.parser")
    candidates = set()
    app_fields = {"al:ios:url", "al:android:url", "twitter:app:url:iphone", "twitter:app:url:googleplay"}
    meta_fields = {"caas-content-id", "contentid", "content-id"}
    for meta in soup.find_all("meta", content=True):
        name = str(meta.get("property") or meta.get("name") or "").lower()
        value = meta["content"].strip()
        if name in app_fields:
            link = urlparse(value)
            if (link.scheme, link.netloc, link.path) != ("yahoo", "article", "/view"):
                continue
            ids = [item for key, item in parse_qsl(link.query) if key == "uuid"]
            if len(ids) != 1:
                continue
            value = ids[0]
        elif name not in meta_fields:
            continue
        try:
            identifier = UUID(value)
            if str(identifier) == value.lower():
                candidates.add(str(identifier))
        except ValueError:
            continue
    if include_article_container and not candidates:
        for article in soup.find_all("article", attrs={"data-caas-content-id": True}):
            value = article["data-caas-content-id"]
            try:
                identifier = UUID(value)
                if str(identifier) == value.lower():
                    candidates.add(str(identifier))
            except ValueError:
                continue
    return next(iter(candidates)) if len(candidates) == 1 else None


@dataclass(frozen=True)
class ArticleIdentity:
    url: str
    platform: str | None
    aliases: tuple[str, ...] = ()
    platform_key: tuple[str, str, str] | None = None

    @classmethod
    def from_url(cls, url, *, final_url=None, canonical_url=None, html=None, include_article_container=False,
                 verified_platform_key=None):
        platform = platform_for_url(url)
        final = url
        if platform and platform_for_url(final_url) == platform and not msn_identity_changed(url, final_url):
            final = final_url
        platform_key = msn_article_key(final)
        if platform == YAHOO and html:
            identifier = _yahoo_uuid(html, include_article_container)
            if identifier:
                platform_key = (YAHOO, extract_domain(final), identifier)
        if platform == YAHOO and verified_platform_key and verified_platform_key[:2] == (YAHOO, extract_domain(final)):
            platform_key = verified_platform_key
        aliases = []
        if final and final != url:
            aliases.append(final)
        if (
            platform and platform_for_url(canonical_url) == platform
            and extract_domain(canonical_url) == extract_domain(final)
            and canonical_url not in (url, final)
        ):
            if platform == MSN:
                trusted_canonical = platform_key is not None and platform_key == msn_article_key(canonical_url)
            else:
                # Same-host Yahoo metadata can identify an alias only with article-level UUID evidence.
                trusted_canonical = platform_key is not None
            if trusted_canonical:
                aliases.append(canonical_url)
        return cls(url or "", platform, tuple(aliases), platform_key)

    @classmethod
    def from_article(cls, article):
        return cls.from_url(article.requested_url, final_url=article.resolved_url, canonical_url=article.canonical_url,
                            verified_platform_key=article.platform_article_key)

    @property
    def urls(self):
        return (self.url, *self.aliases)


@dataclass(frozen=True)
class IdentityRecord:
    identity: ArticleIdentity
    id: int | None = None
    title: str | None = None
    content_hash: str | None = None


@dataclass(frozen=True)
class IdentityMatch:
    record: IdentityRecord
    reason: str


class IdentityIndex:
    """Index every record, including canonical collisions and unrelated-source hashes."""

    def __init__(self):
        self._exact = defaultdict(list)
        self._canonical = defaultdict(list)
        self._platform = defaultdict(list)
        self._hashes = defaultdict(list)
        self._titles = defaultdict(list)
        self._records = []

    def add(self, record):
        index = len(self._records)
        self._records.append(record)
        for url in set(record.identity.urls):
            if url:
                self._exact[url].append(index)
            key = canonicalize_url_key(url)
            if key:
                self._canonical[key].append(index)
        if record.identity.platform_key:
            self._platform[record.identity.platform_key].append(index)
        if record.content_hash:
            self._hashes[record.content_hash].append(index)
        if record.title and record.title.strip():
            self._titles[record.title.strip().lower()].append(index)

    def matches(self, identity):
        matched = {}
        for url in identity.urls:
            for index in self._exact.get(url, ()):
                matched.setdefault(index, "exact URL")
        for url in identity.urls:
            for index in self._canonical.get(canonicalize_url_key(url), ()):
                matched.setdefault(index, "canonical URL")
        for index in self._platform.get(identity.platform_key, ()):
            matched.setdefault(index, "platform article ID and edition")
        return tuple(IdentityMatch(self._records[index], reason) for index, reason in sorted(matched.items()))

    def hash_matches(self, content_hash):
        return tuple(self._records[index] for index in self._hashes.get(content_hash, ()))

    def title_matches(self, title):
        key = title.strip().lower() if title else ""
        return tuple(self._records[index] for index in self._titles.get(key, ()))

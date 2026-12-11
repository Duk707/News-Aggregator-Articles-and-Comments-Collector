import re
import time
from contextlib import suppress
from html import escape
from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
from datetime import datetime, timezone
from typing import Optional, Dict, Any
from bs4 import BeautifulSoup

from src.collectors.base import BaseAdapter
from src.utils.urls import extract_domain
from src.collectors.identity import MSN, canonicalize_url_key, msn_article_key, msn_identity_changed, platform_for_url
from src.browser import BrowserManager, BrowserFetchResult
from src.extraction.metadata import MetadataExtractor, ExtractedMetadata, normalize_publication_datetime
from src.extraction.article_text import ArticleTextExtractor, ExtractedArticleText
from src.models import CommentStatus
from src.extraction.comments import CommentExtractionResult, MSNCommentExtractor


_PAGE_PARAGRAPHS = r"""() => {
    const paragraphs = [];
    const seenTexts = new Set();

    function isUnwanted(node) {
        if (!node || node.nodeType !== 1) return false;
        const tag = node.tagName.toLowerCase();
        if (['script', 'style', 'noscript', 'iframe', 'svg', 'button', 'form', 'nav', 'header', 'footer', 'aside'].includes(tag)) return true;

        const cls = (typeof node.className === 'string')
            ? node.className.toLowerCase()
            : (node.getAttribute ? (node.getAttribute('class') || '').toLowerCase() : '');
        const id = (typeof node.id === 'string')
            ? node.id.toLowerCase()
            : (node.getAttribute ? (node.getAttribute('id') || '').toLowerCase() : '');
        const role = node.getAttribute ? (node.getAttribute('role') || '').toLowerCase() : '';
        const ariaModal = node.getAttribute ? (node.getAttribute('aria-modal') || '').toLowerCase() : '';
        const dataTest = node.getAttribute ? (node.getAttribute('data-test-locator') || '').toLowerCase() : '';
        const dataComp = node.getAttribute ? (node.getAttribute('data-component') || '').toLowerCase() : '';
        const dataSubComp = node.getAttribute ? (node.getAttribute('data-sub-component') || '').toLowerCase() : '';

        // Exclude modal dialogs and video overlay containers
        if (role === 'dialog' || role === 'alertdialog' || ariaModal === 'true') {
            return true;
        }
        if (cls.includes('vjs-modal-dialog') || cls.includes('modal-dialog') || cls.includes('vjs-modal') ||
            cls.includes('vjs-control-text') || cls.includes('vjs-error-display') || cls.includes('vjs-text-track-settings')) {
            return true;
        }

        if (cls.includes('ad-') || cls.includes('advertisement') || cls.includes('recommend') ||
            cls.includes('related') || cls.includes('carousel') || cls.includes('outbrain') ||
            cls.includes('taboola') || cls.includes('feed') || cls.includes('source-link') ||
            cls.includes('provider-link') || cls.includes('article-tags') || cls.includes('syndication-footer') ||
            id.includes('ad-') || dataTest.includes('recommended') || dataTest.includes('taboola') ||
            dataComp.includes('recommend') || dataSubComp.includes('recommend') ||
            dataComp.includes('source-link') || dataComp.includes('provider-link')) {
            return true;
        }
        return false;
    }

    function walk(node) {
        if (!node) return;
        if (isUnwanted(node)) return;

        if (node.nodeType === 1 && node.tagName.toLowerCase() === 'p') {
            const txt = (node.textContent || '').trim().replace(/\\s+/g, ' ');
            const lower = txt.toLowerCase();

            // Narrowly anchored boilerplate text guardrails
            const isBoilerplate =
                /^original article source:/i.test(txt) ||
                (/^source:\s+[a-z0-9]/i.test(txt) && txt.length < 120) ||
                /^(?:read|Read) on the \w+ app/i.test(txt) ||
                txt === "READ ON THE FOX BUSINESS APP" ||
                /^provided by \w+ media/i.test(txt) ||
                /^distributed by \w+/i.test(txt);

            if (!isBoilerplate && txt.length > 20 && !seenTexts.has(txt)) {
                seenTexts.add(txt);
                paragraphs.push(txt);
            }
            return; // Do not recurse inside <p> tag
        }

        if (node.shadowRoot) {
            walk(node.shadowRoot);
        }

        const children = node.children || node.childNodes || [];
        for (let c of children) {
            walk(c);
        }
    }

    // Prefer walking main article container if present
    const articleRoot = document.querySelector('article, msn-article, [data-component="article"], main');
    if (articleRoot) {
        walk(articleRoot);
    }

    // Fall back to document.body if articleRoot yielded no paragraphs
    if (paragraphs.length === 0) {
        walk(document.body);
    }

    return paragraphs;
}"""

_MSN_HEAD_FIELDS = {
    "date": ("article:published_time",), "author": ("article:author", "author"),
    "publisher": ("og:site_name", "publisher", "twitter:site", "parsely-publisher"), "url": ("og:url",),
}
_READ_HEAD = """fields => Object.fromEntries(Object.entries(fields).map(([key, field]) => [key,
    field.map(name => document.head?.querySelector(`meta[property="${name}"], meta[name="${name}"]`)?.content?.trim())
         .find(Boolean) || ""
]))"""
_READ_HEADLINE = """() => {
    const shell = document.querySelector('views-header-wc');
    return (shell?.shadowRoot?.querySelector('h1') || document.querySelector('article h1'))?.textContent?.trim();
}"""


def _same_article(expected, declared):
    if not declared:
        return True
    key = msn_article_key(expected)
    return canonicalize_url_key(expected) == canonicalize_url_key(declared) or (key is not None and key == msn_article_key(declared))


def _head_fields(soup):
    if not soup.head:
        return {}
    fields = {}
    for key, names in _MSN_HEAD_FIELDS.items():
        for name in names:
            tag = soup.head.select_one(f'meta[property="{name}"], meta[name="{name}"]')
            if tag and tag.get("content", "").strip():
                fields[key] = tag["content"].strip()
                break
    return fields


class MSNAdapter(BaseAdapter):
    """
    Source adapter for MSN News article platform.
    """
    platform_name: str = "MSN"
    adapter_name: str = "MSNAdapter"
    METADATA_BUDGET_SEC = 3.0
    OPTIONAL_METADATA_GRACE_SEC = 0.35
    METADATA_POLL_MS = 75

    def supports(self, url: str) -> bool:
        """
        Returns True if the URL belongs to MSN News.
        """
        domain = extract_domain(url)
        if not domain:
            return False

        # Matches msn.com, www.msn.com, etc.
        return domain == "msn.com" or domain.endswith(".msn.com")

    def _capture_metadata(self, page, final_url, deadline, cancelled):
        started = time.monotonic()
        cutoff = min(deadline, started + self.METADATA_BUDGET_SEC)
        optional_cutoff = None
        observed = {}
        invalid = mismatched = False
        while not cancelled():
            fields = page.evaluate(_READ_HEAD, _MSN_HEAD_FIELDS)
            if not isinstance(fields, dict):
                break
            now = time.monotonic()
            if not _same_article(final_url, fields.get("url")):
                mismatched = True
            else:
                date = normalize_publication_datetime(fields.get("date"))
                invalid = invalid or bool(fields.get("date") and not date)
                if date:
                    observed = {key: fields.get(key) for key in ("date", "author", "publisher") if fields.get(key)}
                    if len(observed) == 3:
                        break
                    if optional_cutoff is None:
                        optional_cutoff = now + self.OPTIONAL_METADATA_GRACE_SEC
            remaining = min(cutoff, optional_cutoff or cutoff) - now
            if remaining <= 0:
                break
            page.wait_for_timeout(min(self.METADATA_POLL_MS, max(1, int(remaining * 1000))))

        html = page.content() if not cancelled() else ""
        soup = BeautifulSoup(html, "html.parser")
        captured = _head_fields(soup)
        notes = []
        consistent = True
        if not _same_article(final_url, captured.get("url")):
            notes.append("MSN metadata ignored because its declared article differs from the requested article.")
            consistent = False
        elif any(captured.get(key) != value for key, value in observed.items()):
            notes.append("MSN metadata readiness evidence changed before final capture.")
            consistent = False
        elif normalize_publication_datetime(captured.get("date")):
            notes.append("MSN publication metadata verified in the final HTML snapshot.")
            if not captured.get("author", "").strip():
                notes.append("MSN named byline was unavailable within the optional metadata window.")
        else:
            if invalid or captured.get("date"):
                notes.append("MSN publication metadata was present with an invalid timestamp.")
            elif mismatched:
                notes.append("MSN publication metadata for the requested article was unavailable.")
            notes.append("MSN publication metadata was unavailable when the readiness budget expired.")
        notes.append(f"MSN metadata readiness and capture: {round((time.monotonic() - started) * 1000)} ms.")
        return html, soup, consistent, notes

    def load_article(self, url: str, browser_manager: Optional[BrowserManager] = None, *, cancel_event=None) -> BrowserFetchResult:
        """
        Loads an MSN article using Playwright and compiles Shadow DOM paragraph tags
        into the rendered HTML content shell so downstream body extraction works reliably.
        """
        if not self.supports(url):
            return BrowserFetchResult(
                requested_url=url,
                success=False,
                error_type="UNSUPPORTED",
                error_message=f"URL '{url}' is not supported by {self.adapter_name}",
                retrieved_at=datetime.now(timezone.utc).isoformat()
            )

        def _custom_fetch(bm):
            retrieved_at = datetime.now(timezone.utc).isoformat()
            context = None
            final_url = None
            status = None

            def failure(kind, message):
                return BrowserFetchResult(requested_url=url, final_url=final_url, status_code=status,
                                          error_type=kind, error_message=message, retrieved_at=retrieved_at)

            def cancelled():
                return cancel_event is not None and cancel_event.is_set()

            try:
                if cancelled():
                    return failure("CANCELLED", "Collection cancelled before MSN navigation")
                context = bm.create_context()
                page = context.new_page()
                deadline = time.monotonic() + bm.navigation_timeout_ms / 1000
                response = page.goto(url, timeout=bm.navigation_timeout_ms, wait_until="domcontentloaded")
                final_url = page.url
                if response is None:
                    return failure("MISSING_RESPONSE", "MSN returned no main-document response")
                status = response.status
                if platform_for_url(final_url) != MSN or msn_identity_changed(url, final_url):
                    return failure("UNSUPPORTED_REDIRECT", "MSN redirected to an unsupported platform, article, or edition")
                blocked = "ACCESS_DENIED" if status == 401 else bm._check_access_or_captcha(status, None)
                if blocked:
                    return failure(blocked, f"MSN article access restricted (HTTP {status})")
                if not 200 <= status < 300:
                    return failure("HTTP_ERROR", f"MSN article returned HTTP {status}")

                html = page.content()
                blocked = bm._check_access_or_captcha(status, BeautifulSoup(html, "html.parser").get_text(" "))
                if blocked:
                    return failure(blocked, "MSN article shows an access restriction")

                paragraphs = page.evaluate(_PAGE_PARAGRAPHS)
                if not paragraphs:
                    while not cancelled():
                        remaining = max(1, int((deadline - time.monotonic()) * 1000))
                        try:
                            page.wait_for_function(f"() => ({_PAGE_PARAGRAPHS})().length > 0",
                                                   timeout=remaining if cancel_event is None else min(200, remaining))
                            break
                        except PlaywrightTimeoutError:
                            if cancel_event is None or remaining <= 200:
                                break
                    if cancelled():
                        return failure("CANCELLED", "Collection cancelled during MSN body hydration")
                    final_url = page.url
                    if platform_for_url(final_url) != MSN or msn_identity_changed(url, final_url):
                        return failure("UNSUPPORTED_REDIRECT", "MSN hydration redirected to an unsupported platform, article, or edition")
                    html = page.content()
                    blocked = bm._check_access_or_captcha(status, BeautifulSoup(html, "html.parser").get_text(" "))
                    if blocked:
                        return failure(blocked, "MSN article shows an access restriction")
                    paragraphs = page.evaluate(_PAGE_PARAGRAPHS)
                if not paragraphs and not ArticleTextExtractor.extract(html).success:
                    return failure("INCOMPLETE_HYDRATION", "MSN article body was not ready before the deadline")

                heading = page.evaluate(_READ_HEADLINE)
                hydrated_html, hydrated_soup, consistent, notes = self._capture_metadata(page, final_url, deadline, cancelled)
                if cancelled():
                    return failure("CANCELLED", "Collection cancelled during MSN metadata hydration")
                final_url = page.url
                if platform_for_url(final_url) != MSN or msn_identity_changed(url, final_url):
                    return failure("UNSUPPORTED_REDIRECT", "MSN finished on an unsupported platform, article, or edition")
                blocked = bm._check_access_or_captcha(status, hydrated_soup.get_text(" "))
                if blocked:
                    return failure(blocked, "MSN hydrated article shows an access restriction")
                if consistent:
                    # Keep fallback body HTML from the body checkpoint. Refresh its head only.
                    if not paragraphs:
                        early = BeautifulSoup(html, "html.parser")
                        if early.head and hydrated_soup.head:
                            early.head.replace_with(hydrated_soup.head)
                            html = str(early)
                    else:
                        html = hydrated_html
                else:
                    early = BeautifulSoup(html, "html.parser")
                    if not _same_article(final_url, _head_fields(early).get("url")) and early.head:
                        early.head.decompose()
                        html = str(early)
                if paragraphs:
                    headline_html = f"<h1>{escape(heading)}</h1>" if isinstance(heading, str) and heading.strip() else ""
                    body = "".join(f"<p>{escape(text)}</p>" for text in paragraphs)
                    html += f"<article class='msn-hydrated-body'>{headline_html}{body}</article>"
                return BrowserFetchResult(requested_url=url, final_url=final_url, status_code=status,
                                          html=html, success=True, retrieved_at=retrieved_at, diagnostic_notes=notes)
            except PlaywrightTimeoutError:
                return failure("TIMEOUT", "MSN navigation exceeded the configured timeout")
            except (PlaywrightError, RuntimeError) as exc:
                return failure("NAVIGATION_ERROR", f"MSN navigation or rendering failed ({type(exc).__name__})")
            finally:
                if context is not None:
                    with suppress(PlaywrightError):
                        context.close()

        if browser_manager:
            return _custom_fetch(browser_manager)
        else:
            with BrowserManager(headless=True) as bm:
                return _custom_fetch(bm)

    def extract_metadata(self, html: str, fallback_url: Optional[str] = None) -> ExtractedMetadata:
        """
        Extracts structured metadata from MSN article HTML using ordered fallbacks.
        """
        return MetadataExtractor.extract(html, fallback_canonical_url=fallback_url, article_aware=True)

    def extract_article_body(self, html: str) -> ExtractedArticleText:
        """
        Extracts article body text from MSN HTML, supporting hydrated Shadow DOM containers
        as well as standard <article> / paragraph elements.
        """
        if not html or not html.strip():
            return ExtractedArticleText(success=False, extraction_method="None")

        soup = BeautifulSoup(html, "html.parser")

        # Check hydrated Shadow DOM container first if present
        hydrated_article = soup.find("article", class_="msn-hydrated-body")
        if hydrated_article:
            # Decompose unwanted modal dialogs, Video.js containers, and ads inside hydrated body
            unwanted_selectors = [
                "[role='dialog']",
                "[role='alertdialog']",
                "[aria-modal='true']",
                ".vjs-modal-dialog",
                ".vjs-control-text",
                ".vjs-error-display",
                ".vjs-text-track-settings",
                ".modal-dialog",
                ".source-link",
                ".provider-link",
                ".article-tags",
                ".syndication-footer",
                ".caas-readmore",
                ".caas-sponsored",
                ".caas-related-articles",
                ".caas-carousel",
                ".caas-share-buttons",
                ".caas-footer",
                "#comments",
                ".comments-container"
            ]
            for sel in unwanted_selectors:
                for el in hydrated_article.select(sel):
                    el.decompose()

            paragraphs = []
            seen_texts = set()
            for p in hydrated_article.find_all("p"):
                txt = p.get_text(strip=True)
                txt_cleaned = re.sub(r'\s+', ' ', txt)
                if len(txt_cleaned) > 20 and txt_cleaned not in seen_texts:
                    if ArticleTextExtractor._is_valid_paragraph(txt_cleaned):
                        seen_texts.add(txt_cleaned)
                        paragraphs.append(txt_cleaned)
            if paragraphs:
                body_text = "\n\n".join(paragraphs)
                return ExtractedArticleText(
                    text=body_text,
                    paragraph_count=len(paragraphs),
                    char_count=len(body_text),
                    success=True,
                    extraction_method="MSN Shadow DOM Hydration"
                )

        # Fallback to standard ArticleTextExtractor
        return ArticleTextExtractor.extract(html)

    def extract_comments(
        self,
        url: str,
        html: Optional[str] = None,
        browser_manager: Optional[BrowserManager] = None,
        max_comments: int = 50
    ) -> CommentExtractionResult:
        """
        Extracts public comments from MSN article HTML or via MSN Peregrine Community API metadata.
        """
        return MSNCommentExtractor.extract(
            url=url,
            html=html,
            browser_manager=browser_manager,
            max_comments=max_comments
        )

    def get_loading_diagnostics(self, fetch_result: BrowserFetchResult) -> Dict[str, Any]:
        """
        Generates a diagnostic summary dictionary of the page loading attempt.
        """
        return {
            "platform": self.platform_name,
            "adapter": self.adapter_name,
            "requested_url": fetch_result.requested_url,
            "final_url": fetch_result.final_url,
            "status_code": fetch_result.status_code,
            "success": fetch_result.success,
            "error_type": fetch_result.error_type,
            "error_message": fetch_result.error_message,
            "retrieved_at": fetch_result.retrieved_at,
            "html_bytes": len(fetch_result.html.encode('utf-8')) if fetch_result.html else 0
        }

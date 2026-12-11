from typing import Optional
import re
from urllib.parse import parse_qsl, urlencode, urlparse


KNOWN_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "ncid", "gclid", "fbclid", "ref_", "guccounter", "guce_referrer",
    "guce_referrer_sig", "src", "soc_src", "soc_trk",
}
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


def validate_url(url: str) -> bool:
    """
    Validates whether a given string is a syntactically valid HTTP/HTTPS URL.

    Args:
        url: The string URL to validate.

    Returns:
        bool: True if the URL has a valid scheme (http/https) and network location domain.
    """
    if not isinstance(url, str) or not url.strip():
        return False

    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 or char in '\\"<>^`{}|' for char in url.strip()):
        return False
    if re.search(r"%(?![0-9a-fA-F]{2})", url):
        return False
    try:
        parsed = urlparse(url.strip())
        # Must have http/https scheme and a non-empty domain/netloc
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        if not parsed.netloc or parsed.username is not None or parsed.netloc.endswith(":") or parsed.port == 0:
            return False
        # Basic check for period in hostname (e.g., domain.tld) unless localhost
        hostname = parsed.hostname
        if not hostname or ("." not in hostname and hostname != "localhost"):
            return False
        return all(_LABEL.fullmatch(label) for label in hostname.removesuffix(".").split("."))
    except ValueError:
        return False


def normalize_url(url: str) -> str:
    """
    Normalizes a URL by stripping leading/trailing whitespace.

    Args:
        url: The input URL.

    Returns:
        str: Cleaned URL string.
    """
    return url.strip() if isinstance(url, str) else ""


def extract_domain(url: str) -> Optional[str]:
    """
    Extracts the lowercase hostname/domain from a URL.

    Args:
        url: The input URL.

    Returns:
        Optional[str]: Hostname if valid URL, else None.
    """
    if not validate_url(url):
        return None
    try:
        parsed = urlparse(url.strip())
        return parsed.hostname.lower().removesuffix(".") if parsed.hostname else None
    except Exception:
        return None


def clean_tracking_params(url: str) -> str:
    """Unwrap the observed Bing RSS route and remove known tracking keys."""
    if not validate_url(url):
        return ""
    parsed = urlparse(url.strip())
    host = extract_domain(url)
    if host in ("bing.com", "www.bing.com") and parsed.path.lower() == "/news/apiclick.aspx":
        destinations = [value for name, value in parse_qsl(parsed.query, keep_blank_values=True) if name == "url"]
        if len(destinations) != 1 or not validate_url(destinations[0]):
            return ""
        parsed = urlparse(destinations[0])
    if parsed.query:
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        retained = [(key, value) for key, value in pairs if key.lower() not in KNOWN_TRACKING_PARAMS]
        if retained != pairs:
            parsed = parsed._replace(query=urlencode(retained))
    return parsed.geturl()

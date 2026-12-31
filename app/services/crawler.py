import ipaddress
import logging
import re
import socket
from collections import deque
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urldefrag, urljoin, urlparse, urlunparse

import httpx

logger = logging.getLogger(__name__)

_SKIP_EXTENSIONS = frozenset(
    {
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".bmp",
        ".pdf", ".zip", ".tar", ".gz", ".rar", ".7z",
        ".css", ".js", ".mjs", ".map", ".woff", ".woff2", ".ttf", ".eot",
        ".mp3", ".mp4", ".avi", ".mov", ".webm", ".ogg",
        ".xml", ".json", ".rss", ".atom",
    }
)

_TRACKING_PARAMS = frozenset(
    {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid", "ref"}
)

_STRIP_TAGS = frozenset(
    {"script", "style", "noscript", "svg", "nav", "footer", "header", "aside", "form", "iframe", "canvas"}
)

_BLOCK_TAGS = frozenset(
    {"p", "div", "section", "article", "main", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre"}
)

_MULTI_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")


@dataclass
class CrawledPage:
    url: str
    title: str
    text: str
    byte_size: int


@dataclass
class CrawlResult:
    pages: list[CrawledPage] = field(default_factory=list)
    visited_urls: list[str] = field(default_factory=list)
    skipped_urls: int = 0
    total_text_bytes: int = 0
    errors: list[str] = field(default_factory=list)


class _CleanHTMLTextExtractor(HTMLParser):
    """Pure-stdlib HTML parser that strips nav/footer/scripts/styles and collects links."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _STRIP_TAGS:
            self._skip_depth += 1
            return
        if t == "title" and self._skip_depth == 0:
            self._in_title = True
        if t == "a":
            # Still collect links even inside header/nav so sitemap-style discovery works
            for k, v in attrs:
                if k.lower() == "href" and v:
                    self.links.append(v.strip())
                    break
        if self._skip_depth == 0 and t in _BLOCK_TAGS:
            self.text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _STRIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if t == "title":
            self._in_title = False
        if self._skip_depth == 0 and t in _BLOCK_TAGS:
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip_depth == 0:
            self.text_parts.append(data)

    def handle_comment(self, data: str) -> None:
        # Ignore HTML comments
        return


def parse_html_content(html: str, fallback_title: str = "") -> tuple[str, str, list[str]]:
    """Strip nav/footer/header/scripts/styles and return (title, clean_text, raw_links)."""
    parser = _CleanHTMLTextExtractor()
    parser.feed(html)
    parser.close()

    title = " ".join("".join(parser.title_parts).split()).strip() or fallback_title
    raw_text = "".join(parser.text_parts)
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in raw_text.splitlines()]
    clean_text = _MULTI_NL_RE.sub("\n\n", "\n".join(line for line in lines if line)).strip()
    return title[:300], clean_text, parser.links


def normalize_url(url: str) -> str | None:
    """Normalize HTTP(S) URL by removing fragments, tracking query params, and trailing slashes."""
    clean, _ = urldefrag(url.strip())
    parsed = urlparse(clean)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None

    host = parsed.hostname.lower()
    port = parsed.port
    netloc = host
    if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        netloc = f"{host}:{port}"

    path = parsed.path or "/"
    lower_path = path.lower()
    for ext in _SKIP_EXTENSIONS:
        if lower_path.endswith(ext):
            return None

    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS
    ]
    filtered_query.sort()
    query = urlencode(filtered_query)

    return urlunparse((scheme, netloc, path, "", query, ""))


def _is_same_domain(candidate_url: str, root_host: str) -> bool:
    cand_host = (urlparse(candidate_url).hostname or "").lower()
    return cand_host == root_host or cand_host == f"www.{root_host}" or root_host == f"www.{cand_host}"


def is_safe_public_url(url: str) -> bool:
    """SSRF protection: reject loopback, private, link-local, multicast, or reserved IPs."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return False

    hostname = parsed.hostname.lower()
    if hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return False

    try:
        ip = ipaddress.ip_address(hostname)
        return ip.is_global
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False

    if not infos:
        return False

    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
            if not ip.is_global:
                return False
        except ValueError:
            return False
    return True


async def crawl_website(
    root_url: str,
    *,
    max_pages: int = 50,
    max_text_mb: float = 10.0,
    request_timeout_seconds: float = 10.0,
    user_agent: str = "SupportBotCrawler/1.0",
    block_private_ips: bool = True,
    transport: httpx.AsyncBaseTransport | None = None,
) -> CrawlResult:
    """BFS website crawler with URL deduplication, SSRF checks, and page/byte caps."""
    start_url = normalize_url(root_url)
    if not start_url:
        raise ValueError(f"Invalid crawl root URL: {root_url}")
    if block_private_ips and not is_safe_public_url(start_url):
        raise ValueError(f"Crawl target rejected by SSRF policy: {start_url}")

    root_host = (urlparse(start_url).hostname or "").lower()
    max_text_bytes = int(max(0.1, max_text_mb) * 1024 * 1024)
    result = CrawlResult()

    queue: deque[str] = deque([start_url])
    seen: set[str] = {start_url}

    headers = {"User-Agent": user_agent, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1"}

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(request_timeout_seconds),
        follow_redirects=True,
        headers=headers,
        transport=transport,
    ) as client:
        while queue and len(result.pages) < max_pages and result.total_text_bytes < max_text_bytes:
            current_url = queue.popleft()
            if block_private_ips and not is_safe_public_url(current_url):
                result.skipped_urls += 1
                continue

            try:
                resp = await client.get(current_url)
            except Exception as exc:
                result.errors.append(f"{current_url}: {type(exc).__name__}")
                logger.warning("crawl_fetch_failed", extra={"url": current_url, "error": str(exc)})
                continue

            # Guard against redirect to disallowed host or private IP
            final_url = normalize_url(str(resp.url))
            if not final_url or not _is_same_domain(final_url, root_host):
                result.skipped_urls += 1
                continue
            if block_private_ips and not is_safe_public_url(final_url):
                result.skipped_urls += 1
                continue

            if resp.status_code >= 400:
                result.errors.append(f"{current_url}: HTTP {resp.status_code}")
                continue

            content_type = (resp.headers.get("content-type") or "").lower()
            if "html" not in content_type and "text/plain" not in content_type:
                result.skipped_urls += 1
                continue

            if final_url != current_url:
                seen.add(final_url)

            result.visited_urls.append(final_url)

            if "text/plain" in content_type:
                title = final_url.rsplit("/", 1)[-1] or root_host
                clean_text = resp.text.strip()
                links: list[str] = []
            else:
                title, clean_text, links = parse_html_content(resp.text, fallback_title=root_host)

            if clean_text:
                text_bytes = len(clean_text.encode("utf-8"))
                remaining = max_text_bytes - result.total_text_bytes
                if remaining <= 0:
                    break
                if text_bytes > remaining:
                    clean_text = clean_text.encode("utf-8")[:remaining].decode("utf-8", errors="ignore")
                    text_bytes = len(clean_text.encode("utf-8"))
                result.total_text_bytes += text_bytes
                result.pages.append(
                    CrawledPage(url=final_url, title=title, text=clean_text, byte_size=text_bytes)
                )
            else:
                result.skipped_urls += 1

            for raw_link in links:
                if raw_link.startswith(("mailto:", "tel:", "javascript:", "#")):
                    continue
                abs_link = normalize_url(urljoin(final_url, raw_link))
                if not abs_link or abs_link in seen:
                    continue
                if not _is_same_domain(abs_link, root_host):
                    continue
                seen.add(abs_link)
                if len(seen) <= max_pages * 5:
                    queue.append(abs_link)

    return result

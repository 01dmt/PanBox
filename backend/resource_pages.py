"""Resolve supported resource-page links embedded in forwarded messages."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .importers import SHARE_URL_RE


RESOURCE_PAGE_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
RESOURCE_PAGE_HOSTS = {"telegra.ph", "files.catbox.moe"}
MAX_PAGE_BYTES = 512 * 1024
FETCH_TIMEOUT = 8
MAX_PAGES = 12
MAX_DEPTH = 2
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_SECONDS = 20
MAX_PAGE_ATTEMPTS = 8


@dataclass
class PageBudget:
    deadline: float
    remaining: int


@dataclass
class PageProgress:
    depth: int
    status: str = "pending"
    section: str = ""
    attempts: int = 0
    next_retry_at: str | None = None
    error: str | None = None


class _PageRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_supported_page(newurl):
            raise ValueError("不支持的资源页跳转")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


urlopen = build_opener(_PageRedirect).open


def _clean_url(value: str) -> str:
    return value.rstrip(".,;:!?，。；！？）)]}>")


def _is_supported_page(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        if parsed.username is not None or parsed.port not in (None, 443):
            return False
    except ValueError:
        return False
    host = parsed.hostname.lower().removeprefix("www.") if parsed.hostname else ""
    return parsed.scheme.lower() == "https" and host in RESOURCE_PAGE_HOSTS and bool(parsed.path)


class _TelegraphParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.og_title: str | None = None
        self.text_parts: list[str] = []
        self.hrefs: list[str] = []
        self._in_title = False
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "noscript", "template"}:
            self._ignored_depth += 1
            return
        if self._ignored_depth:
            return
        if tag == "title":
            self._in_title = True
        if tag == "a":
            attributes = dict(attrs)
            href = attributes.get("href")
            if href and (_is_supported_source(href) or _is_supported_page(href)):
                self.hrefs.append(href)
        if tag == "meta":
            attributes = dict(attrs)
            if attributes.get("property", "").lower() == "og:title" and attributes.get("content"):
                self.og_title = attributes["content"].strip()

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "noscript", "template"} and self._ignored_depth:
            self._ignored_depth -= 1
            return
        if not self._ignored_depth and tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._ignored_depth:
            return
        value = re.sub(r"\s+", " ", data).strip()
        if not value:
            return
        if self._in_title:
            self.title_parts.append(value)
        self.text_parts.append(value)


def _is_supported_source(url: str) -> bool:
    lowered = url.lower()
    return lowered.startswith("ed2k://") or bool(SHARE_URL_RE.match(url))


def _page_title(parser: _TelegraphParser) -> str | None:
    value = (parser.og_title or " ".join(parser.title_parts)).strip()
    value = re.sub(r"\s*[–—-]\s*Telegraph\s*$", "", value, flags=re.IGNORECASE).strip()
    return value or None


def fetch_resource_page(url: str, *, budget: PageBudget | None = None) -> tuple[str | None, str]:
    """Fetch one supported page and return its title plus source-bearing text."""
    if not _is_supported_page(url):
        raise ValueError("不支持的资源页")
    request = Request(url, headers={"User-Agent": "PanBox/1.0"})
    budget = budget or PageBudget(time.monotonic() + FETCH_TIMEOUT, MAX_PAGE_BYTES + 1)
    deadline = min(budget.deadline, time.monotonic() + FETCH_TIMEOUT)
    payload = bytearray()
    with urlopen(request, timeout=max(0.1, min(FETCH_TIMEOUT, deadline - time.monotonic()))) as response:
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError("读取资源页超时")
            if budget.remaining <= 0:
                raise ValueError("资源页面超过总大小限制")
            chunk = response.read1(min(65536, MAX_PAGE_BYTES + 1 - len(payload), budget.remaining))
            if not chunk:
                break
            budget.remaining -= len(chunk)
            payload.extend(chunk)
            if len(payload) > MAX_PAGE_BYTES:
                raise ValueError("资源页面超过大小限制")
    parser = _TelegraphParser()
    parser.feed(payload.decode("utf-8", errors="replace"))
    parts = list(parser.text_parts)
    parts.extend(parser.hrefs)
    return _page_title(parser), "\n".join(parts)


def supported_page_urls(text: str) -> list[str]:
    """Return the supported resource pages mentioned in ``text``, in order and de-duplicated.

    Only HTTPS pages on the allowed hosts count, so callers can estimate the
    network cost of expanding a message without fetching anything.
    """
    urls: list[str] = []
    seen: set[str] = set()
    for match in RESOURCE_PAGE_RE.finditer(text):
        url = _clean_url(match.group(0))
        if _is_supported_page(url) and url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def expand_resource_pages(
    text: str, inherited_heading: str | None = None, *, progress: dict[str, PageProgress] | None = None,
) -> str:
    """Expand bounded, resumable pages. Keep only source lines, never the HTML."""
    pages = progress if progress is not None else {}
    queue = list(pages)[:MAX_PAGES]
    budget = PageBudget(time.monotonic() + MAX_SECONDS, MAX_TOTAL_BYTES)
    retained = sum(len(page.section.encode()) for page in pages.values())

    def enqueue(urls, depth):
        for url in urls:
            if url in pages:
                continue
            if len(pages) >= MAX_PAGES or depth > MAX_DEPTH:
                # One diagnostic row is enough, even for a page with thousands of URLs.
                if len(pages) <= MAX_PAGES:
                    pages[url] = PageProgress(depth, status="limit", error="资源页数量或嵌套层数超过限制。")
                break
            pages[url] = PageProgress(depth)
            queue.append(url)

    enqueue(supported_page_urls(text), 0)
    for url in queue:
        page = pages[url]
        now = datetime.now(timezone.utc)
        if page.status != "pending" or (page.next_retry_at and page.next_retry_at > now.isoformat(timespec="seconds")):
            continue
        if time.monotonic() >= budget.deadline or budget.remaining <= 0:
            page.error = "本轮资源页读取预算已用完，稍后续传。"
            page.next_retry_at = (now + timedelta(seconds=30)).isoformat(timespec="seconds")
            continue
        page.attempts += 1
        try:
            title, page_text = fetch_resource_page(url, budget=budget)
        except Exception as exc:
            if isinstance(exc, ValueError) or page.attempts >= MAX_PAGE_ATTEMPTS:
                page.status, page.error, page.next_retry_at = "error", "资源页无法读取或超出限制，请人工检查。", None
            else:
                page.error = "资源页读取失败，稍后重试。"
                delay = min(3600, 30 * 2 ** (page.attempts - 1))
                page.next_retry_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(timespec="seconds")
            continue
        enqueue(supported_page_urls(page_text), page.depth + 1)
        source_lines = [line for line in page_text.splitlines() if _is_supported_source(line)]
        page.status, page.next_retry_at, page.error = "done", None, None
        if not source_lines:
            continue
        if inherited_heading:
            title = inherited_heading
        elif not title:
            before = text.partition(url)[0]
            heading_match = re.findall(r"(?m)^\s*([📺🎥🎬👤🗂].+)$", before)
            title = heading_match[-1].strip() if heading_match else None
        elif urlsplit(url).hostname.lower().removeprefix("www.") == "telegra.ph":
            title = f"📺 {title}"
        section = "\n".join(([title] if title else []) + source_lines)
        size = len(section.encode())
        if retained + size > MAX_TOTAL_BYTES:
            page.status, page.error = "error", "资源页提取结果超过总大小限制。"
        else:
            page.section = section
            retained += size
    return "\n".join([text] + [page.section for page in pages.values() if page.section])

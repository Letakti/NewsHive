"""Автопоиск RSS/Atom-ленты по адресу сайта и проверка найденного фида."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import feedparser

from safe_http import SafeFetchError, UnsafeUrlError, fetch_public_url

COMMON_FEED_PATHS = (
    "/rss",
    "/rss.xml",
    "/feed",
    "/feed.xml",
    "/atom.xml",
    "/index.xml",
)
MAX_FEED_CANDIDATES = 8
MAX_DISCOVERED_LINKS = 6

_FEED_TYPES = {
    "application/rss+xml",
    "application/atom+xml",
    "application/rdf+xml",
    "application/xml",
    "text/xml",
}
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


class FeedDiscoveryError(Exception):
    """На сайте не удалось найти рабочую RSS/Atom-ленту."""


class _FeedLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs) -> None:
        if str(tag).lower() != "link":
            return
        data = {str(key).lower(): str(value or "") for key, value in attrs}
        rel = set(data.get("rel", "").lower().split())
        if "alternate" not in rel:
            return
        href = data.get("href", "").strip()
        if not href:
            return
        type_value = data.get("type", "").lower().split(";", 1)[0].strip()
        href_lower = href.lower()
        looks_like_feed_href = (
            "rss" in href_lower
            or "feed" in href_lower
            or "atom" in href_lower
            or href_lower.split("?", 1)[0].endswith(".xml")
        )
        is_feed_type = (
            type_value in _FEED_TYPES
            or "rss" in type_value
            or "atom" in type_value
        )
        if is_feed_type or (not type_value and looks_like_feed_href):
            self.links.append(href)


def _clean_text(value) -> str:
    text = _TAG_RE.sub(" ", str(value or ""))
    text = html.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def discover_feed_links(html_text: str, base_url: str) -> list[str]:
    """Ищет <link rel="alternate" type="application/rss+xml|atom+xml"> и возвращает абсолютные URL."""
    parser = _FeedLinkParser()
    try:
        parser.feed(str(html_text or ""))
        parser.close()
    except Exception:
        return []

    results: list[str] = []
    seen: set[str] = set()
    for href in parser.links:
        absolute = urljoin(str(base_url or ""), href).strip()
        parsed = urlparse(absolute)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            continue
        if absolute in seen:
            continue
        seen.add(absolute)
        results.append(absolute)
    return results


def _parse_feed(text: str):
    try:
        parsed = feedparser.parse(str(text or ""))
    except Exception:
        return None
    entries = getattr(parsed, "entries", None) or []
    if not entries:
        return None
    return parsed


def _feed_result(feed_url: str, parsed) -> dict:
    feed_title = ""
    feed_data = getattr(parsed, "feed", None)
    if isinstance(feed_data, dict):
        feed_title = _clean_text(feed_data.get("title") or "")
    if not feed_title:
        feed_title = urlparse(feed_url).hostname or ""
    entries = getattr(parsed, "entries", None) or []
    return {
        "url": feed_url,
        "title": feed_title[:200],
        "entries": len(entries),
    }


async def discover_and_validate_feed(url: str) -> dict:
    """Проверяет ссылку как RSS или находит ленту на сайте.

    Возвращает {"url": адрес проверенной ленты, "title": название, "entries": число записей}.
    Для недопустимых адресов (localhost, приватные IP и т.п.) бросает UnsafeUrlError,
    для остальных проблем — FeedDiscoveryError.
    """
    raw = str(url or "").strip()
    if not raw:
        raise FeedDiscoveryError("Пустая ссылка")

    try:
        final_url, text, _content_type = await fetch_public_url(raw)
    except UnsafeUrlError:
        raise
    except SafeFetchError as exc:
        raise FeedDiscoveryError(str(exc)) from exc

    parsed_feed = _parse_feed(text)
    if parsed_feed is not None:
        return _feed_result(final_url, parsed_feed)

    candidates = discover_feed_links(text, final_url)[:MAX_DISCOVERED_LINKS]
    base_parsed = urlparse(final_url)
    if base_parsed.scheme.lower() in {"http", "https"} and base_parsed.netloc:
        origin = f"{base_parsed.scheme.lower()}://{base_parsed.netloc}"
        for path in COMMON_FEED_PATHS:
            candidate = origin + path
            if candidate not in candidates:
                candidates.append(candidate)

    tried = 0
    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if tried >= MAX_FEED_CANDIDATES:
            break
        tried += 1
        try:
            candidate_url, candidate_text, _ = await fetch_public_url(candidate)
        except (UnsafeUrlError, SafeFetchError):
            continue
        parsed_candidate = _parse_feed(candidate_text)
        if parsed_candidate is not None:
            return _feed_result(candidate_url, parsed_candidate)

    raise FeedDiscoveryError(
        "Не удалось найти RSS-ленту на сайте. Проверьте адрес или укажите "
        "прямую ссылку на RSS."
    )

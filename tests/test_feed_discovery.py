import unittest
from unittest.mock import AsyncMock, patch

import feed_discovery
from safe_http import SafeFetchError, UnsafeUrlError

SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Example Feed</title>
    <link>https://example.com/</link>
    <description>Test feed</description>
    <item>
      <title>Новость 1</title>
      <link>https://example.com/news/1</link>
      <description>Описание 1</description>
    </item>
  </channel>
</rss>
"""

SAMPLE_RSS_NO_TITLE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><item><title>Без названия у ленты</title>
<link>https://example.com/news/2</link></item></channel></rss>
"""


class DiscoverFeedLinksTests(unittest.TestCase):
    def test_extracts_rss_and_atom_alternate_links(self) -> None:
        html_text = """
        <html><head>
          <link rel="stylesheet" href="/style.css">
          <link rel="alternate" type="application/rss+xml" title="RSS" href="/rss.xml">
          <link rel="alternate" type="application/atom+xml; charset=utf-8"
                href="https://other.example/atom">
          <link rel="alternate" type="application/rss+xml" href="/rss.xml">
          <link rel="alternate" href="/feed">
          <link rel="alternate" type="application/rss+xml" href="javascript:alert(1)">
          <link rel="canonical" type="application/rss+xml" href="/not-alternate">
        </head><body></body></html>
        """
        links = feed_discovery.discover_feed_links(html_text, "https://example.com/news/")
        self.assertEqual(
            links,
            [
                "https://example.com/rss.xml",
                "https://other.example/atom",
                "https://example.com/feed",
            ],
        )

    def test_empty_or_broken_html_returns_empty(self) -> None:
        self.assertEqual(feed_discovery.discover_feed_links("", "https://example.com/"), [])
        self.assertEqual(
            feed_discovery.discover_feed_links("<html><head>", "https://example.com/"), []
        )

    def test_feed_parser_accepts_valid_and_rejects_non_feed(self) -> None:
        parsed = feed_discovery._parse_feed(SAMPLE_RSS)
        self.assertIsNotNone(parsed)
        self.assertEqual(len(parsed.entries), 1)
        self.assertIsNone(feed_discovery._parse_feed("<html><body>Привет</body></html>"))
        self.assertIsNone(feed_discovery._parse_feed(""))
        self.assertIsNone(
            feed_discovery._parse_feed(
                '<?xml version="1.0"?><rss version="2.0"><channel><title>Empty</title></channel></rss>'
            )
        )


class DiscoverAndValidateFeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_rss_url_is_validated_without_probing(self) -> None:
        fetch_mock = AsyncMock(
            return_value=("https://example.com/rss.xml", SAMPLE_RSS, "application/rss+xml")
        )
        with patch.object(feed_discovery, "fetch_public_url", fetch_mock):
            result = await feed_discovery.discover_and_validate_feed("https://example.com/rss.xml")

        self.assertEqual(result["url"], "https://example.com/rss.xml")
        self.assertEqual(result["title"], "Example Feed")
        self.assertEqual(result["entries"], 1)
        fetch_mock.assert_awaited_once_with("https://example.com/rss.xml")

    async def test_site_html_link_to_feed_is_followed(self) -> None:
        html_text = """
        <html><head>
          <link rel="alternate" type="application/rss+xml" href="/rss.xml">
        </head></html>
        """
        calls = []

        async def fake_fetch(url, **kwargs):
            calls.append(url)
            if url == "https://example.com/":
                return url, html_text, "text/html; charset=utf-8"
            if url == "https://example.com/rss.xml":
                return url, SAMPLE_RSS, "application/rss+xml"
            raise SafeFetchError("404")

        with patch.object(feed_discovery, "fetch_public_url", AsyncMock(side_effect=fake_fetch)):
            result = await feed_discovery.discover_and_validate_feed("https://example.com/")

        self.assertEqual(result["url"], "https://example.com/rss.xml")
        self.assertEqual(result["title"], "Example Feed")
        self.assertEqual(calls, ["https://example.com/", "https://example.com/rss.xml"])

    async def test_local_discovered_link_is_skipped_and_next_feed_used(self) -> None:
        html_text = """
        <html><head>
          <link rel="alternate" type="application/rss+xml" href="http://127.0.0.1/feed">
          <link rel="alternate" type="application/rss+xml" href="/broken">
          <link rel="alternate" type="application/rss+xml" href="/good.xml">
        </head></html>
        """
        calls = []

        async def fake_fetch(url, **kwargs):
            calls.append(url)
            if url == "https://example.com/":
                return url, html_text, "text/html"
            if url == "http://127.0.0.1/feed":
                raise UnsafeUrlError("Локальные и внутренние адреса запрещены")
            if url == "https://example.com/broken":
                return url, "<html>not a feed</html>", "text/html"
            if url == "https://example.com/good.xml":
                return url, SAMPLE_RSS, "application/rss+xml"
            raise SafeFetchError("404")

        with patch.object(feed_discovery, "fetch_public_url", AsyncMock(side_effect=fake_fetch)):
            result = await feed_discovery.discover_and_validate_feed("https://example.com/")

        self.assertEqual(result["url"], "https://example.com/good.xml")
        self.assertEqual(
            calls,
            [
                "https://example.com/",
                "http://127.0.0.1/feed",
                "https://example.com/broken",
                "https://example.com/good.xml",
            ],
        )

    async def test_common_paths_are_probed_when_no_links(self) -> None:
        calls = []

        async def fake_fetch(url, **kwargs):
            calls.append(url)
            if url == "https://example.com/news":
                return url, "<html><head></head><body>site</body></html>", "text/html"
            if url == "https://example.com/rss":
                return url, SAMPLE_RSS, "application/rss+xml"
            raise SafeFetchError("404")

        with patch.object(feed_discovery, "fetch_public_url", AsyncMock(side_effect=fake_fetch)):
            result = await feed_discovery.discover_and_validate_feed("https://example.com/news")

        self.assertEqual(result["url"], "https://example.com/rss")
        self.assertEqual(calls, ["https://example.com/news", "https://example.com/rss"])

    async def test_no_feed_found_raises_clear_error(self) -> None:
        async def fake_fetch(url, **kwargs):
            return url, "<html><body>no feeds here</body></html>", "text/html"

        fetch_mock = AsyncMock(side_effect=fake_fetch)
        with patch.object(feed_discovery, "fetch_public_url", fetch_mock):
            with self.assertRaises(feed_discovery.FeedDiscoveryError) as ctx:
                await feed_discovery.discover_and_validate_feed("https://example.com/")

        self.assertIn("Не удалось найти RSS-ленту", str(ctx.exception))
        # Первый запрос — сам сайт, затем не больше MAX_FEED_CANDIDATES кандидатов.
        self.assertEqual(
            fetch_mock.await_count, 1 + len(feed_discovery.COMMON_FEED_PATHS)
        )
        self.assertLessEqual(
            fetch_mock.await_count, 1 + feed_discovery.MAX_FEED_CANDIDATES
        )

    async def test_candidate_count_is_limited(self) -> None:
        links = "".join(
            f'<link rel="alternate" type="application/rss+xml" href="/feed{i}.xml">'
            for i in range(20)
        )
        calls = []

        async def fake_fetch(url, **kwargs):
            calls.append(url)
            if url == "https://example.com/":
                return url, f"<html><head>{links}</head></html>", "text/html"
            raise SafeFetchError("404")

        with patch.object(feed_discovery, "fetch_public_url", AsyncMock(side_effect=fake_fetch)):
            with self.assertRaises(feed_discovery.FeedDiscoveryError):
                await feed_discovery.discover_and_validate_feed("https://example.com/")

        self.assertEqual(len(calls), 1 + feed_discovery.MAX_FEED_CANDIDATES)

    async def test_direct_errors_are_mapped(self) -> None:
        with patch.object(feed_discovery, "fetch_public_url", AsyncMock()) as fetch_mock:
            with self.assertRaises(feed_discovery.FeedDiscoveryError):
                await feed_discovery.discover_and_validate_feed("")
        fetch_mock.assert_not_awaited()

        with patch.object(
            feed_discovery,
            "fetch_public_url",
            AsyncMock(side_effect=SafeFetchError("Сайт ответил кодом 404")),
        ):
            with self.assertRaises(feed_discovery.FeedDiscoveryError) as ctx:
                await feed_discovery.discover_and_validate_feed("https://example.com/missing")
        self.assertIn("404", str(ctx.exception))

        with patch.object(
            feed_discovery,
            "fetch_public_url",
            AsyncMock(side_effect=UnsafeUrlError("Локальные и внутренние адреса запрещены")),
        ):
            with self.assertRaises(UnsafeUrlError):
                await feed_discovery.discover_and_validate_feed("http://localhost/rss")

    async def test_feed_title_falls_back_to_host(self) -> None:
        with patch.object(
            feed_discovery,
            "fetch_public_url",
            AsyncMock(return_value=("https://news.example/feed", SAMPLE_RSS_NO_TITLE, "text/xml")),
        ):
            result = await feed_discovery.discover_and_validate_feed("https://news.example/feed")
        self.assertEqual(result["title"], "news.example")
        self.assertEqual(result["entries"], 1)


if __name__ == "__main__":
    unittest.main()

import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import parser as parser_module

SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Feed</title>
<item>
  <title>Новость &amp; заголовок</title>
  <link>https://example.com/1</link>
  <description>&lt;p&gt;Описание &lt;b&gt;жирное&lt;/b&gt; &amp;amp; ещё&lt;/p&gt;</description>
  <pubDate>Wed, 30 Dec 2026 11:35:00 GMT</pubDate>
</item>
<item>
  <title>Без описания и даты</title>
  <link>https://example.com/2</link>
</item>
<item>
  <title>Без ссылки</title>
</item>
</channel></rss>"""


class FakeResponse:
    def __init__(self, text: str) -> None:
        self._text = text

    async def text(self, errors: str = "strict") -> str:
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url: str, **kwargs):
        return FakeResponse(SAMPLE_RSS)


def _item(index: int, source: str = "Src", **overrides) -> dict:
    item = {
        "title": f"Title {index}",
        "link": f"https://example.com/{index}",
        "source": source,
        "summary": f"Summary {index}",
        "published": datetime(2026, 12, 30, 11, 0, tzinfo=timezone.utc),
    }
    item.update(overrides)
    return item


class FetchFeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_feed_returns_structured_items(self) -> None:
        with patch.object(parser_module.aiohttp, "ClientSession", FakeSession):
            items = await parser_module.fetch_feed("https://example.com/rss", "Test Source")

        self.assertEqual(len(items), 2)
        first = items[0]
        self.assertEqual(
            set(first.keys()), {"title", "link", "source", "summary", "published"}
        )
        self.assertEqual(first["title"], "Новость & заголовок")
        self.assertEqual(first["link"], "https://example.com/1")
        self.assertEqual(first["source"], "Test Source")
        self.assertEqual(first["summary"], "Описание жирное & ещё")
        self.assertEqual(first["published"], datetime(2026, 12, 30, 11, 35, tzinfo=timezone.utc))

        second = items[1]
        self.assertEqual(second["title"], "Без описания и даты")
        self.assertEqual(second["summary"], "")
        self.assertIsNone(second["published"])

    def test_strip_html_removes_tags_scripts_and_entities(self) -> None:
        raw = "<p>Привет <b>мир</b></p><script>alert(1)</script><style>.x{}</style> &amp; &#171;цитата&#187;"
        self.assertEqual(parser_module._strip_html(raw), "Привет мир & «цитата»")


class NewsGettersReturnDataTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_latest_news_single_source_returns_dicts(self) -> None:
        items = [_item(1, "Lenta.ru")]
        with patch.object(
            parser_module, "get_user_sources", AsyncMock(return_value={"Lenta.ru": "https://l.ru/rss"})
        ), patch.object(parser_module, "fetch_feed", AsyncMock(return_value=items)) as fetch_mock:
            result = await parser_module.get_latest_news("1", "Lenta.ru")

        fetch_mock.assert_awaited_once_with("https://l.ru/rss", "Lenta.ru")
        self.assertEqual(result, items)

    async def test_get_latest_news_missing_source_returns_empty(self) -> None:
        with patch.object(parser_module, "get_user_sources", AsyncMock(return_value={})):
            self.assertEqual(await parser_module.get_latest_news("1", "Nope"), [])

    async def test_get_latest_news_category_dedupes_and_limits(self) -> None:
        sources = {"Lenta.ru": "https://l.ru/rss", "Meduza": "https://m.ru/rss"}
        by_name = {
            "Lenta.ru": [_item(i, "Lenta.ru") for i in range(1, 6)],
            "Meduza": [_item(i, "Meduza") for i in range(3, 8)],
        }

        async def fake_fetch(url, source):
            return by_name[source]

        with patch.object(parser_module, "get_user_sources", AsyncMock(return_value=sources)), \
             patch.object(parser_module, "fetch_feed", side_effect=fake_fetch):
            result = await parser_module.get_latest_news("1", "Политика", is_category=True)

        self.assertEqual(len(result), 5)
        links = [item["link"] for item in result]
        self.assertEqual(len(links), len(set(links)))
        self.assertTrue(all(isinstance(item, dict) for item in result))

    async def test_get_top_news_returns_plain_data(self) -> None:
        async def fake_fetch(url, source):
            return [
                _item(1, "Lenta.ru (Главное)"),
                {"title": "Dup", "link": "https://example.com/1", "source": source, "summary": "", "published": None},
                _item(2, "BBC (Главное)"),
            ]

        with patch.object(parser_module, "fetch_feed", side_effect=fake_fetch):
            result = await parser_module.get_top_news("1", limit=5)

        self.assertEqual([item["link"] for item in result], [
            "https://example.com/1",
            "https://example.com/2",
        ])
        self.assertTrue(all(isinstance(item, dict) for item in result))
        self.assertFalse(any(isinstance(item, str) for item in result))

    async def test_get_general_news_returns_dicts_and_respects_limit(self) -> None:
        async def fake_fetch(url, source):
            return [
                _item(1, source, title=f"{source}: новость 1", link=f"{url}/1"),
                _item(2, source, title=f"{source}: новость 2", link=f"{url}/2"),
            ]

        with patch.object(parser_module, "fetch_feed", side_effect=fake_fetch):
            result = await parser_module.get_general_news(limit=3)

        self.assertEqual(len(result), 3)
        links = [item["link"] for item in result]
        self.assertEqual(len(links), len(set(links)))
        self.assertTrue(all(isinstance(item, dict) for item in result))

    async def test_get_auto_news_includes_user_custom_sources(self) -> None:
        top_url = parser_module.NEWS_SOURCES["Lenta.ru (Главное)"]

        async def fake_fetch(url, source):
            if url == "https://my.example/rss":
                return [
                    _item(1, "Мой источник", link="https://my.example/1"),
                    _item(2, "Мой источник", link="https://dup.example/item"),
                ]
            if url == top_url:
                return [
                    _item(3, "Lenta.ru (Главное)", link="https://dup.example/item"),
                    _item(4, "Lenta.ru (Главное)", link="https://lenta.example/2"),
                ]
            return []

        with patch.object(
            parser_module,
            "get_user_sources_for_user",
            AsyncMock(return_value={"Мой источник": "https://my.example/rss"}),
        ) as custom_mock, patch.object(parser_module, "fetch_feed", side_effect=fake_fetch):
            result = await parser_module.get_auto_news("42", only_top_news=True, limit=10)

        custom_mock.assert_awaited_once_with("42")
        self.assertEqual(
            [item["link"] for item in result],
            [
                "https://my.example/1",
                "https://dup.example/item",
                "https://lenta.example/2",
            ],
        )
        self.assertEqual(result[0]["source"], "Мой источник")

    async def test_get_auto_news_does_not_fetch_custom_sources_for_group(self) -> None:
        async def fake_fetch(url, source):
            return [_item(1, source, link="https://example.com/1")]

        with patch.object(
            parser_module, "get_user_sources_for_user", AsyncMock(return_value={"Мой": "https://my/rss"})
        ) as custom_mock, patch.object(parser_module, "fetch_feed", side_effect=fake_fetch):
            result = await parser_module.get_auto_news("-1001", only_top_news=False, limit=10)

        custom_mock.assert_not_awaited()
        self.assertEqual(len(result), 1)

    async def test_get_auto_news_uses_all_standard_sources_when_not_only_top(self) -> None:
        seen_urls = []

        async def fake_fetch(url, source):
            seen_urls.append(url)
            return []

        with patch.object(
            parser_module, "get_user_sources_for_user", AsyncMock(return_value={})
        ), patch.object(parser_module, "fetch_feed", side_effect=fake_fetch):
            await parser_module.get_auto_news("42", only_top_news=False, limit=30)

        self.assertEqual(set(seen_urls), set(parser_module.NEWS_SOURCES.values()))

    async def test_get_random_news_returns_dicts(self) -> None:
        async def fake_fetch(url, source):
            return [_item(1, source), _item(2, source)]

        with patch.object(
            parser_module,
            "get_user_sources",
            AsyncMock(return_value={"A": "https://a", "B": "https://b"}),
        ), patch.object(parser_module, "fetch_feed", side_effect=fake_fetch):
            result = await parser_module.get_random_news("1")

        self.assertLessEqual(len(result), 5)
        self.assertTrue(all(isinstance(item, dict) for item in result))
        self.assertFalse(any(isinstance(item, str) for item in result))


class QuietHoursMoscowTests(unittest.TestCase):
    def test_quiet_hours_use_moscow_time(self) -> None:
        quiet = {"start": 23, "end": 7}
        # 21:30 UTC == 00:30 МСК — тихие часы
        self.assertTrue(
            parser_module._is_quiet_time(quiet, now=datetime(2026, 12, 30, 21, 30, tzinfo=timezone.utc))
        )
        # 20:30 UTC == 23:30 МСК — тихие часы
        self.assertTrue(
            parser_module._is_quiet_time(quiet, now=datetime(2026, 12, 30, 20, 30, tzinfo=timezone.utc))
        )
        # 03:59 UTC == 06:59 МСК — тихие часы
        self.assertTrue(
            parser_module._is_quiet_time(quiet, now=datetime(2026, 12, 30, 3, 59, tzinfo=timezone.utc))
        )
        # 04:00 UTC == 07:00 МСК — уже не тихие часы
        self.assertFalse(
            parser_module._is_quiet_time(quiet, now=datetime(2026, 12, 30, 4, 0, tzinfo=timezone.utc))
        )
        # 12:00 UTC == 15:00 МСК — не тихие часы
        self.assertFalse(
            parser_module._is_quiet_time(quiet, now=datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc))
        )

    def test_quiet_hours_daytime_range(self) -> None:
        quiet = {"start": 13, "end": 15}
        self.assertTrue(
            parser_module._is_quiet_time(quiet, now=datetime(2026, 12, 30, 11, 0, tzinfo=timezone.utc))
        )
        self.assertFalse(
            parser_module._is_quiet_time(quiet, now=datetime(2026, 12, 30, 13, 0, tzinfo=timezone.utc))
        )

    def test_equal_bounds_disable_quiet_hours(self) -> None:
        self.assertFalse(
            parser_module._is_quiet_time({"start": 5, "end": 5}, now=datetime(2026, 12, 30, 2, 0, tzinfo=timezone.utc))
        )

    def test_default_now_uses_moscow_time(self) -> None:
        from formatters import MSK_TZ
        from unittest.mock import patch

        # 23:30 МСК — тихие часы, даже если сервер живёт в другом часовом поясе.
        msk_time = datetime(2026, 12, 30, 23, 30, tzinfo=MSK_TZ)
        with patch.object(parser_module, "now_msk", return_value=msk_time):
            self.assertTrue(parser_module._is_quiet_time({"start": 23, "end": 7}))

        # 07:00 МСК — тихие часы уже закончились.
        morning = datetime(2026, 12, 30, 7, 0, tzinfo=MSK_TZ)
        with patch.object(parser_module, "now_msk", return_value=morning):
            self.assertFalse(parser_module._is_quiet_time({"start": 23, "end": 7}))


if __name__ == "__main__":
    unittest.main()

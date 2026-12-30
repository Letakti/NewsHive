import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import formatters
import handlers
import parser as parser_module
from keyboards import inline_news_keyboard
from storage.db import news_token


def _item(index: int, title: str, summary: str = "", source: str = "Lenta.ru") -> dict:
    return {
        "title": title,
        "link": f"https://example.com/news/{index}?a=1&b=2",
        "source": source,
        "summary": summary,
        "published": None,
    }


class InlineSearchTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        parser_module.clear_inline_cache()

    def tearDown(self) -> None:
        parser_module.clear_inline_cache()

    async def test_empty_query_returns_latest_and_uses_cache(self) -> None:
        items = [_item(i, f"Новость {i}") for i in range(1, 5)]
        with patch.object(
            parser_module, "get_auto_news", AsyncMock(return_value=items)
        ) as auto_mock:
            first = await parser_module.search_news_for_user("42", "", limit=2)
            second = await parser_module.search_news_for_user("42", "  ", limit=3)

        self.assertEqual([item["link"] for item in first], [items[0]["link"], items[1]["link"]])
        self.assertEqual(len(second), 3)
        auto_mock.assert_awaited_once_with("42", only_top_news=False, limit=200)

    async def test_query_matches_title_and_summary_case_insensitively(self) -> None:
        title_match = _item(1, "Курс доллара вырос до 95 рублей")
        summary_match = _item(2, "Новости дня", "Курс доллара и евро обсуждают")
        unrelated = _item(3, "Погода в Москве")
        with patch.object(
            parser_module,
            "get_auto_news",
            AsyncMock(return_value=[summary_match, unrelated, title_match]),
        ):
            result = await parser_module.search_news_for_user("42", "КУРС ДОЛЛАРА")

        self.assertEqual(
            [item["link"] for item in result],
            [title_match["link"], summary_match["link"]],
        )

    async def test_query_ignores_punctuation_and_yo(self) -> None:
        item = _item(1, "Елка 2026: итоги")
        with patch.object(
            parser_module, "get_auto_news", AsyncMock(return_value=[item])
        ):
            result = await parser_module.search_news_for_user("42", "  Ёлка, 2026! ")
        self.assertEqual([entry["link"] for entry in result], [item["link"]])

    async def test_substring_and_no_match(self) -> None:
        item = _item(1, "Курс доллара вырос")
        with patch.object(
            parser_module, "get_auto_news", AsyncMock(return_value=[item])
        ):
            self.assertEqual(
                len(await parser_module.search_news_for_user("42", "доллар")), 1
            )
            self.assertEqual(
                await parser_module.search_news_for_user("42", "доллар евро"), []
            )

    async def test_invalid_items_are_skipped_and_all_tokens_required(self) -> None:
        valid = _item(1, "Курс доллара вырос")
        bad_items = [
            None,
            {"title": "Без ссылки", "summary": "курс доллара"},
            {"title": "Пустая ссылка", "link": "  ", "summary": "курс доллара"},
            valid,
        ]
        with patch.object(
            parser_module, "get_auto_news", AsyncMock(return_value=bad_items)
        ):
            result = await parser_module.search_news_for_user("42", "курс доллара")
        self.assertEqual([entry["link"] for entry in result], [valid["link"]])

    async def test_limit_is_bounded(self) -> None:
        items = [_item(i, f"Новость {i}") for i in range(1, 5)]
        with patch.object(
            parser_module, "get_auto_news", AsyncMock(return_value=items)
        ):
            self.assertEqual(len(await parser_module.search_news_for_user("42", "", limit=0)), 1)
            self.assertEqual(len(await parser_module.search_news_for_user("42", "", limit="bad")), 4)

    async def test_cache_expires_after_ttl(self) -> None:
        items = [_item(1, "Новость")]
        with patch.object(
            parser_module, "get_auto_news", AsyncMock(return_value=items)
        ) as auto_mock, patch.object(
            parser_module.time, "monotonic", side_effect=[100.0, 200.0, 401.0]
        ):
            await parser_module.search_news_for_user("42", "")
            await parser_module.search_news_for_user("42", "")
            await parser_module.search_news_for_user("42", "")

        self.assertEqual(auto_mock.await_count, 2)

    async def test_cache_is_separate_for_different_users(self) -> None:
        with patch.object(
            parser_module, "get_auto_news", AsyncMock(return_value=[_item(1, "Новость")])
        ) as auto_mock, patch.object(parser_module.time, "monotonic", return_value=100.0):
            await parser_module.search_news_for_user("42", "")
            await parser_module.search_news_for_user("43", "")

        self.assertEqual(auto_mock.await_count, 2)
        parser_module.clear_inline_cache()
        self.assertEqual(parser_module._INLINE_CACHE, {})


class InlineFormattingTestCase(unittest.TestCase):
    def test_format_inline_news_and_related(self) -> None:
        item = _item(1, "Заголовок <b>", "Описание & факты", "<Lenta>")
        item["related"] = [_item(2, "Дубль", source="BBC")]
        formatted = formatters.format_inline_news(item)

        self.assertEqual(formatted["title"], "Заголовок <b>")
        self.assertIn("<Lenta>", formatted["description"])
        self.assertIn("Описание & факты", formatted["description"])
        self.assertNotIn("<b>", formatted["message_text"].split("Описание")[0].replace("<b><a", ""))
        self.assertIn("&lt;b&gt;", formatted["message_text"])
        self.assertIn("Ещё по теме", formatted["message_text"])
        self.assertLessEqual(len(formatted["description"]), 128)

    def test_format_inline_news_truncates_long_text(self) -> None:
        item = _item(1, "Т" * 300, "О" * 300, "S" * 100)
        formatted = formatters.format_inline_news(item)
        self.assertEqual(len(formatted["title"]), 100)
        self.assertTrue(formatted["title"].endswith("…"))
        self.assertLessEqual(len(formatted["description"]), 128)

    def test_inline_keyboard_only_for_http_links(self) -> None:
        keyboard = inline_news_keyboard("https://example.com/news/1")
        self.assertEqual(keyboard.inline_keyboard[0][0].text, "Читать")
        self.assertEqual(keyboard.inline_keyboard[0][0].url, "https://example.com/news/1")
        self.assertIsNone(inline_news_keyboard("javascript:alert(1)"))
        self.assertIsNone(inline_news_keyboard(""))
        self.assertIsNone(inline_news_keyboard(None))


class FakeInlineQuery:
    def __init__(self, user_id: int, query: str) -> None:
        self.from_user = SimpleNamespace(id=user_id)
        self.query = query
        self.answers: list[tuple[list, dict]] = []

    async def answer(self, results, **kwargs) -> None:
        self.answers.append((results, kwargs))


class InlineHandlerTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_inline_handler_builds_articles(self) -> None:
        items = [
            _item(1, "Курс доллара вырос", "Подробности", "Lenta.ru"),
            _item(2, "Ещё новость", "", "BBC"),
        ]
        inline_query = FakeInlineQuery(7, "  доллар ")
        with patch.object(
            handlers, "search_news_for_user", AsyncMock(return_value=items)
        ) as search_mock:
            await handlers.inline_news_query(inline_query)

        search_mock.assert_awaited_once_with("7", "доллар", limit=10)
        results, kwargs = inline_query.answers[0]
        self.assertEqual(len(results), 2)
        self.assertEqual(kwargs["cache_time"], 300)
        self.assertTrue(kwargs["is_personal"])
        first = results[0]
        self.assertEqual(first.id, news_token(items[0]["link"]))
        self.assertEqual(first.title, "Курс доллара вырос")
        self.assertIn("Lenta.ru", first.description)
        self.assertEqual(first.input_message_content.parse_mode, "HTML")
        self.assertFalse(first.input_message_content.link_preview_options.is_disabled)
        self.assertIn(
            items[0]["link"].replace("&", "&amp;"),
            first.input_message_content.message_text,
        )
        self.assertIn("Курс доллара вырос", first.input_message_content.message_text)
        self.assertEqual(
            first.reply_markup.inline_keyboard[0][0].url, items[0]["link"]
        )
        self.assertEqual(results[1].title, "Ещё новость")

    async def test_inline_handler_empty_and_error_return_no_results(self) -> None:
        inline_query = FakeInlineQuery(7, "")
        with patch.object(
            handlers, "search_news_for_user", AsyncMock(return_value=[])
        ):
            await handlers.inline_news_query(inline_query)
        self.assertEqual(inline_query.answers[0][0], [])

        error_query = FakeInlineQuery(7, "доллар")
        with patch.object(
            handlers,
            "search_news_for_user",
            AsyncMock(side_effect=RuntimeError("boom")),
        ):
            await handlers.inline_news_query(error_query)
        self.assertEqual(error_query.answers[0][0], [])

    async def test_inline_handler_deduplicates_ids(self) -> None:
        item = _item(1, "Новость")
        duplicated = dict(item, title="Дубль")
        inline_query = FakeInlineQuery(7, "новость")
        with patch.object(
            handlers,
            "search_news_for_user",
            AsyncMock(return_value=[item, duplicated]),
        ):
            await handlers.inline_news_query(inline_query)
        results = inline_query.answers[0][0]
        self.assertEqual(len(results), 2)
        self.assertNotEqual(results[0].id, results[1].id)
        self.assertLessEqual(len(results[1].id.encode("utf-8")), 64)


if __name__ == "__main__":
    unittest.main()

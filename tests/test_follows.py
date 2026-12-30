import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import parser as parser_module


def _item(index: int, title: str | None = None, summary: str = "") -> dict:
    return {
        "title": title or f"Заголовок {index}",
        "link": f"https://example.com/news/{index}",
        "source": "Lenta.ru",
        "summary": summary or f"Описание {index}",
        "published": datetime(2026, 12, 30, 11, 35, tzinfo=timezone.utc),
    }


class KeywordHelpersTestCase(unittest.TestCase):
    def test_normalize_keyword_case_spaces_and_yo(self) -> None:
        self.assertEqual(parser_module.normalize_keyword("  Курс   ДОЛЛАРА "), "курс доллара")
        self.assertEqual(parser_module.normalize_keyword("Ёлка"), "елка")
        self.assertEqual(parser_module.normalize_keyword(None), "")
        self.assertEqual(parser_module.normalize_keyword("   "), "")

    def test_is_muted_news_checks_title_and_summary(self) -> None:
        item = _item(1, title="Новости недели", summary="Цены и курс доллара растут")
        self.assertTrue(parser_module.is_muted_news(item, ["КУРС ДОЛЛАРА"]))
        self.assertTrue(parser_module.is_muted_news(_item(2, title="Реклама акции"), ["реклама"]))
        self.assertFalse(parser_module.is_muted_news(item, ["выборы", "погода"]))
        self.assertFalse(parser_module.is_muted_news(item, []))
        self.assertTrue(
            parser_module.is_muted_news(_item(3, title="Елка в городе"), ["ёлка"])
        )

    def test_is_muted_news_matches_yo_variants(self) -> None:
        item = _item(1, title="Ёлка в городе")
        self.assertTrue(parser_module.is_muted_news(item, ["елка"]))

    def test_find_follow_word_returns_first_matching_word(self) -> None:
        item = _item(1, title="Курс доллара вырос", summary="Выборы прошли")
        self.assertEqual(
            parser_module.find_follow_word(item, ["выборы", "курс доллара"]),
            "выборы",
        )
        self.assertEqual(
            parser_module.find_follow_word(item, ["погода", "курс доллара"]),
            "курс доллара",
        )
        self.assertIsNone(parser_module.find_follow_word(item, ["футбол"]))
        self.assertIsNone(parser_module.find_follow_word(item, []))

    def test_filter_muted_news_keeps_order(self) -> None:
        items = [
            _item(1, title="Обычная новость"),
            _item(2, title="Реклама"),
            _item(3, title="Ещё новость"),
        ]
        result = parser_module.filter_muted_news(items, ["реклама"])
        self.assertEqual([item["link"] for item in result], [items[0]["link"], items[2]["link"]])
        self.assertEqual(parser_module.filter_muted_news(items, []), items)


class DeliverFollowMatchesTestCase(unittest.IsolatedAsyncioTestCase):
    async def _deliver(self, follows, candidates, *, sent=None, muted=None, bot=None):
        bot = bot or AsyncMock()
        mark_mock = AsyncMock()
        with patch.object(
            parser_module, "db_load_all_follows", AsyncMock(return_value=follows)
        ), patch.object(
            parser_module, "get_mutes", AsyncMock(return_value=list(muted or []))
        ), patch.object(
            parser_module, "get_auto_news", AsyncMock(return_value=candidates)
        ) as auto_mock, patch.object(
            parser_module,
            "get_sent_links",
            AsyncMock(return_value=set(sent or [])),
        ), patch.object(
            parser_module, "remember_news_item", AsyncMock(return_value="tok123")
        ), patch.object(parser_module, "mark_links_sent", mark_mock):
            total = await parser_module.deliver_follow_matches(bot)
        return total, bot, mark_mock, auto_mock

    async def test_no_follows_does_nothing(self) -> None:
        total, bot, mark_mock, auto_mock = await self._deliver({}, [_item(1)])

        self.assertEqual(total, 0)
        bot.send_message.assert_not_awaited()
        auto_mock.assert_not_awaited()
        mark_mock.assert_not_awaited()

    async def test_matching_news_is_sent_once_with_keyboard(self) -> None:
        items = [
            _item(1, title="Выборы прошли спокойно"),
            _item(2, title="Погода на выходные"),
            _item(3, title="Итоги", summary="Курс доллара снизился"),
            _item(4, title="Выборы: повтор"),
            _item(5, title="Выборы и реклама"),
            _item(6, title="Выборы уже отправляли"),
        ]
        total, bot, mark_mock, auto_mock = await self._deliver(
            {"42": ["выборы", "курс доллара"]},
            items,
            sent=[items[3]["link"], items[5]["link"]],
            muted=["реклама"],
        )

        self.assertEqual(total, 2)
        auto_mock.assert_awaited_once_with("42", only_top_news=False, limit=200)
        sent = [call.kwargs for call in bot.send_message.await_args_list]
        self.assertEqual([call["chat_id"] for call in sent], ["42", "42"])
        self.assertEqual(sent[0]["parse_mode"], "HTML")
        self.assertIn("Совпадение по слову «выборы»", sent[0]["text"])
        self.assertIn("Выборы прошли спокойно", sent[0]["text"])
        self.assertIn("Совпадение по слову «курс доллара»", sent[1]["text"])
        self.assertIn("Итоги", sent[1]["text"])
        self.assertIn("Lenta.ru · 14:35", sent[1]["text"])
        self.assertFalse(sent[0]["link_preview_options"].is_disabled)
        buttons = sent[0]["reply_markup"].inline_keyboard[0]
        self.assertEqual(
            [button.text for button in buttons], ["Читать", "Сохранить", "Скрыть"]
        )
        self.assertEqual(buttons[0].url, items[0]["link"])
        self.assertEqual(buttons[1].callback_data, "save:tok123")
        self.assertEqual(buttons[2].callback_data, "hide:auto")

        self.assertEqual(
            [call.args for call in mark_mock.await_args_list],
            [("42", [items[0]["link"]]), ("42", [items[2]["link"]])],
        )

    async def test_no_matches_sends_nothing(self) -> None:
        total, bot, mark_mock, _ = await self._deliver(
            {"42": ["футбол"]}, [_item(1), _item(2)]
        )

        self.assertEqual(total, 0)
        bot.send_message.assert_not_awaited()
        mark_mock.assert_not_awaited()

    async def test_limit_messages_per_check(self) -> None:
        items = [_item(i, title=f"Выборы {i}") for i in range(1, 9)]

        total, bot, mark_mock, _ = await self._deliver({"42": ["выборы"]}, items)

        self.assertEqual(total, parser_module.FOLLOW_MAX_MESSAGES_PER_CHECK)
        self.assertEqual(
            bot.send_message.await_count, parser_module.FOLLOW_MAX_MESSAGES_PER_CHECK
        )
        self.assertEqual(mark_mock.await_count, parser_module.FOLLOW_MAX_MESSAGES_PER_CHECK)

    async def test_follows_are_processed_per_chat(self) -> None:
        items = [_item(1, title="Выборы в регионе")]

        total, bot, mark_mock, _ = await self._deliver(
            {"42": ["выборы"], "-1001": ["футбол"]}, items
        )

        self.assertEqual(total, 1)
        self.assertEqual(bot.send_message.await_count, 1)
        self.assertEqual(bot.send_message.await_args.kwargs["chat_id"], "42")
        mark_mock.assert_awaited_once_with("42", [items[0]["link"]])

    async def test_send_error_does_not_break_other_chats(self) -> None:
        bot = AsyncMock()
        bot.send_message.side_effect = [RuntimeError("telegram down"), None]
        items = [_item(1, title="Выборы")]

        with patch.object(
            parser_module, "db_load_all_follows",
            AsyncMock(return_value={"42": ["выборы"], "43": ["выборы"]}),
        ), patch.object(
            parser_module, "get_mutes", AsyncMock(return_value=[])
        ), patch.object(
            parser_module, "get_auto_news", AsyncMock(return_value=items)
        ), patch.object(
            parser_module, "get_sent_links", AsyncMock(return_value=set())
        ), patch.object(
            parser_module, "remember_news_item", AsyncMock(return_value="tok123")
        ), patch.object(
            parser_module, "mark_links_sent", AsyncMock()
        ) as mark_mock:
            total = await parser_module.deliver_follow_matches(bot)

        self.assertEqual(total, 1)
        self.assertEqual(bot.send_message.await_count, 2)
        mark_mock.assert_awaited_once_with("43", [items[0]["link"]])


if __name__ == "__main__":
    unittest.main()

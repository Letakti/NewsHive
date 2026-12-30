import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import parser as parser_module


def _prefs(delivery_mode="stream", only_top_news=False, max_items=2, auto=True):
    return {
        "delivery_mode": delivery_mode,
        "max_items_per_push": max_items,
        "only_top_news": only_top_news,
        "quiet_hours": {"start": 23, "end": 7},
        "auto_delivery_enabled": auto,
    }


def _item(index: int, source: str = "Lenta.ru") -> dict:
    return {
        "title": f"Заголовок {index}",
        "link": f"https://example.com/news/{index}",
        "source": source,
        "summary": f"Описание {index}",
        "published": datetime(2026, 12, 30, 11, 35, tzinfo=timezone.utc),
    }


class AutoNewsTestCase(unittest.IsolatedAsyncioTestCase):
    async def _run_one_iteration(
        self,
        bot,
        prefs,
        *,
        quiet=False,
        general=None,
        top=None,
        sent_links=None,
        mark_mock=None,
        chat_ids=None,
    ):
        mark_mock = mark_mock or AsyncMock()

        async def fake_auto_news(chat_id, *, only_top_news=True, limit=30):
            return list(top if only_top_news else general) if (top if only_top_news else general) else []

        with patch.object(
            parser_module, "get_auto_delivery_chat_ids",
            AsyncMock(return_value=chat_ids if chat_ids is not None else ["-1001"]),
        ), \
             patch.object(parser_module, "get_preferences", AsyncMock(return_value=prefs)), \
             patch.object(parser_module, "_is_quiet_time", return_value=quiet), \
             patch.object(parser_module, "get_auto_news", side_effect=fake_auto_news) as auto_mock, \
             patch.object(
                 parser_module, "get_sent_links", AsyncMock(return_value=set(sent_links or []))
             ), \
             patch.object(parser_module, "mark_links_sent", mark_mock), \
             patch.object(parser_module.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await parser_module.send_auto_news(bot)
        self.last_auto_mock = auto_mock
        return mark_mock

    async def test_stream_mode_sends_each_item(self) -> None:
        bot = AsyncMock()
        items = [_item(1), _item(2)]
        mark_mock = await self._run_one_iteration(bot, _prefs(), general=items)

        sent = [call.kwargs for call in bot.send_message.await_args_list]
        self.assertEqual(len(sent), 2)
        for call, item in zip(sent, items):
            self.assertEqual(call["chat_id"], "-1001")
            self.assertEqual(call["parse_mode"], "HTML")
            self.assertIn(f"<b><a href=\"{item['link']}\">Заголовок", call["text"])
            self.assertIn("Описание", call["text"])
            self.assertIn("Lenta.ru · 14:35", call["text"])
            # Превью включено.
            self.assertFalse(call["link_preview_options"].is_disabled)
            image_buttons = call["reply_markup"].inline_keyboard[0]
            self.assertEqual([button.text for button in image_buttons], ["Читать", "Скрыть"])
            self.assertEqual(image_buttons[0].url, item["link"])
            self.assertEqual(image_buttons[1].callback_data, "hide:auto")

        self.assertEqual(
            [call.args for call in mark_mock.await_args_list],
            [("-1001", [items[0]["link"]]), ("-1001", [items[1]["link"]])],
        )

    async def test_digest_mode_sends_grouped_message_without_numbering(self) -> None:
        bot = AsyncMock()
        items = [_item(1, "Lenta.ru"), _item(2, "BBC")]
        mark_mock = await self._run_one_iteration(
            bot, _prefs(delivery_mode="digest", only_top_news=True), top=items
        )

        self.assertEqual(bot.send_message.await_count, 1)
        call = bot.send_message.await_args.kwargs
        text = call["text"]
        self.assertIn("Дайджест новостей", text)
        self.assertIn("▪️ ", text)
        self.assertIn("<b>Lenta.ru</b>", text)
        self.assertIn("<b>BBC</b>", text)
        self.assertNotIn("1. ", text)
        self.assertNotIn("2. ", text)
        self.assertTrue(call["disable_web_page_preview"])
        mark_mock.assert_awaited_once_with("-1001", [items[0]["link"], items[1]["link"]])

    async def test_already_sent_links_are_skipped(self) -> None:
        bot = AsyncMock()
        items = [_item(1), _item(2), _item(3)]
        mark_mock = await self._run_one_iteration(
            bot,
            _prefs(max_items=2),
            general=items,
            sent_links=[items[0]["link"]],
        )

        self.assertEqual(bot.send_message.await_count, 2)
        texts = [call.kwargs["text"] for call in bot.send_message.await_args_list]
        self.assertTrue(any("Заголовок 2" in text for text in texts))
        self.assertTrue(any("Заголовок 3" in text for text in texts))
        self.assertFalse(any("Заголовок 1" in text for text in texts))
        self.assertEqual(
            [call.args[1] for call in mark_mock.await_args_list],
            [[items[1]["link"]], [items[2]["link"]]],
        )

    async def test_all_links_already_sent_sends_nothing(self) -> None:
        bot = AsyncMock()
        items = [_item(1)]
        mark_mock = await self._run_one_iteration(
            bot, _prefs(), general=items, sent_links=[items[0]["link"]]
        )

        self.assertEqual(bot.send_message.await_count, 0)
        mark_mock.assert_not_awaited()

    async def test_quiet_hours_skip_sending_and_fetching(self) -> None:
        bot = AsyncMock()
        await self._run_one_iteration(bot, _prefs(), quiet=True, general=[_item(1)])

        self.assertEqual(bot.send_message.await_count, 0)

    async def test_empty_news_list_is_not_sent(self) -> None:
        bot = AsyncMock()
        await self._run_one_iteration(bot, _prefs(), general=[])

        self.assertEqual(bot.send_message.await_count, 0)

    async def test_private_chat_receives_auto_delivery(self) -> None:
        bot = AsyncMock()
        items = [_item(1)]
        await self._run_one_iteration(
            bot, _prefs(), general=items, chat_ids=["123456"]
        )

        self.assertEqual(bot.send_message.await_count, 1)
        self.assertEqual(bot.send_message.await_args.kwargs["chat_id"], "123456")
        self.last_auto_mock.assert_awaited_once_with(
            "123456", only_top_news=False, limit=30
        )

    async def test_disabled_auto_delivery_is_not_sent(self) -> None:
        bot = AsyncMock()
        items = [_item(1)]
        with patch.object(parser_module, "get_auto_delivery_chat_ids", AsyncMock(return_value=[])):
            await self._run_one_iteration(
                bot, _prefs(auto=False), general=items, chat_ids=["-1001"]
            )

        self.assertEqual(bot.send_message.await_count, 0)


if __name__ == "__main__":
    unittest.main()

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import parser as parser_module


def _prefs(delivery_mode="stream", only_top_news=False, max_items=2):
    return {
        "delivery_mode": delivery_mode,
        "max_items_per_push": max_items,
        "only_top_news": only_top_news,
        "quiet_hours": {"start": 23, "end": 7},
    }


class AutoNewsTestCase(unittest.IsolatedAsyncioTestCase):
    async def _run_one_iteration(self, bot, prefs, *, quiet=False, general=None, top=None):
        with patch.object(parser_module, "get_bot_group_ids", AsyncMock(return_value=["-1001"])), \
             patch.object(parser_module, "get_preferences", AsyncMock(return_value=prefs)), \
             patch.object(parser_module, "_is_quiet_time", return_value=quiet), \
             patch.object(parser_module, "get_general_news", AsyncMock(return_value=general or [])), \
             patch.object(parser_module, "get_top_news", AsyncMock(return_value=top or [])), \
             patch.object(parser_module.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await parser_module.send_auto_news(bot)

    async def test_stream_mode_sends_each_item(self) -> None:
        bot = AsyncMock()
        await self._run_one_iteration(bot, _prefs(), general=["n1", "n2"])

        sent = [call.kwargs for call in bot.send_message.await_args_list]
        self.assertEqual([item["text"] for item in sent], ["n1", "n2"])
        for item in sent:
            self.assertEqual(item["chat_id"], "-1001")
            self.assertEqual(item["parse_mode"], "HTML")

    async def test_digest_mode_sends_single_message(self) -> None:
        bot = AsyncMock()
        await self._run_one_iteration(bot, _prefs(delivery_mode="digest", only_top_news=True), top=["a", "b"])

        self.assertEqual(bot.send_message.await_count, 1)
        text = bot.send_message.await_args.kwargs["text"]
        self.assertIn("Дайджест новостей", text)
        self.assertIn("1. a", text)
        self.assertIn("2. b", text)

    async def test_quiet_hours_skip_sending_and_fetching(self) -> None:
        bot = AsyncMock()
        await self._run_one_iteration(bot, _prefs(), quiet=True, general=["n1"])

        self.assertEqual(bot.send_message.await_count, 0)

    async def test_empty_news_list_is_not_sent(self) -> None:
        bot = AsyncMock()
        await self._run_one_iteration(bot, _prefs(), general=[])

        self.assertEqual(bot.send_message.await_count, 0)


if __name__ == "__main__":
    unittest.main()

import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import parser as parser_module


def _prefs(
    delivery_mode="stream",
    only_top_news=False,
    max_items=2,
    auto=True,
    schedule="hourly",
    last_slot=None,
):
    return {
        "delivery_mode": delivery_mode,
        "max_items_per_push": max_items,
        "only_top_news": only_top_news,
        "quiet_hours": {"start": 23, "end": 7},
        "auto_delivery_enabled": auto,
        "auto_schedule": schedule,
        "last_auto_slot": last_slot,
    }


def _msk(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 30, hour, minute, tzinfo=parser_module.MSK_TZ)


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
        now=None,
        muted_words=None,
    ):
        mark_mock = mark_mock or AsyncMock()
        slot_mock = AsyncMock()

        async def fake_auto_news(chat_id, *, only_top_news=True, limit=30):
            return list(top if only_top_news else general) if (top if only_top_news else general) else []

        with patch.object(
            parser_module, "get_auto_delivery_chat_ids",
            AsyncMock(return_value=chat_ids if chat_ids is not None else ["-1001"]),
        ), \
             patch.object(parser_module, "get_preferences", AsyncMock(return_value=prefs)), \
             patch.object(parser_module, "now_msk", return_value=now or _msk(12)), \
             patch.object(parser_module, "_is_quiet_time", return_value=quiet), \
             patch.object(parser_module, "get_auto_news", side_effect=fake_auto_news) as auto_mock, \
             patch.object(
                 parser_module, "get_sent_links", AsyncMock(return_value=set(sent_links or []))
             ), \
             patch.object(parser_module, "mark_links_sent", mark_mock), \
             patch.object(parser_module, "mark_auto_slot", slot_mock), \
             patch.object(
                 parser_module, "get_mutes", AsyncMock(return_value=list(muted_words or []))
             ), \
             patch.object(parser_module, "remember_news_item", AsyncMock(return_value="tok123")) as remember_mock, \
             patch.object(parser_module, "deliver_follow_matches", AsyncMock()) as follow_mock, \
             patch.object(parser_module, "deliver_morning_digests", AsyncMock()) as morning_mock, \
             patch.object(parser_module.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await parser_module.send_auto_news(bot)
        self.last_auto_mock = auto_mock
        self.last_slot_mock = slot_mock
        self.last_follow_mock = follow_mock
        self.last_morning_mock = morning_mock
        self.last_remember_mock = remember_mock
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
            self.assertEqual(
                [button.text for button in image_buttons], ["Читать", "Сохранить", "Скрыть"]
            )
            self.assertEqual(image_buttons[0].url, item["link"])
            self.assertEqual(image_buttons[1].callback_data, "save:tok123")
            self.assertEqual(image_buttons[2].callback_data, "hide:auto")
        self.assertEqual(self.last_remember_mock.await_count, 2)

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

    async def test_muted_news_is_filtered_from_delivery(self) -> None:
        bot = AsyncMock()
        items = [
            _item(1),
            {**_item(2), "title": "Реклама: скидки"},
            _item(3),
        ]
        await self._run_one_iteration(
            bot,
            _prefs(max_items=2),
            general=items,
            muted_words=["реклама"],
        )

        texts = [call.kwargs["text"] for call in bot.send_message.await_args_list]
        self.assertEqual(len(texts), 2)
        self.assertTrue(any("Заголовок 1" in text for text in texts))
        self.assertTrue(any("Заголовок 3" in text for text in texts))
        self.assertFalse(any("Реклама" in text for text in texts))

    async def test_muted_by_summary_is_hidden(self) -> None:
        bot = AsyncMock()
        items = [
            _item(1),
            {**_item(2), "summary": "В тексте упоминается КУРС ДОЛЛАРА"},
        ]
        await self._run_one_iteration(
            bot, _prefs(max_items=5), general=items, muted_words=["курс доллара"]
        )

        self.assertEqual(bot.send_message.await_count, 1)
        self.assertIn("Заголовок 1", bot.send_message.await_args.kwargs["text"])

    async def test_follow_matches_are_checked_even_if_no_auto_chats(self) -> None:
        bot = AsyncMock()
        await self._run_one_iteration(
            bot, _prefs(), general=[_item(1)], chat_ids=[]
        )

        self.last_follow_mock.assert_awaited_once()
        self.last_morning_mock.assert_awaited_once()
        self.assertEqual(bot.send_message.await_count, 0)

    async def test_morning_digests_are_checked_even_if_no_auto_chats(self) -> None:
        bot = AsyncMock()
        await self._run_one_iteration(
            bot, _prefs(), general=[_item(1)], chat_ids=[]
        )

        self.last_morning_mock.assert_awaited_once()
        self.assertEqual(bot.send_message.await_count, 0)

    async def test_stream_mode_merges_similar_headlines_into_one_message(self) -> None:
        bot = AsyncMock()
        first = _item(1, source="Lenta.ru")
        first["title"] = "Курс доллара вырос до 95 рублей"
        duplicate = _item(2, source="BBC")
        duplicate["title"] = "Курс доллара вырос до 95 рублей на торгах"
        other = _item(3, source="RIA")
        other["title"] = "Погода в Москве 30 декабря"
        mark_mock = await self._run_one_iteration(
            bot, _prefs(max_items=5), general=[first, duplicate, other]
        )

        self.assertEqual(bot.send_message.await_count, 2)
        merged = bot.send_message.await_args_list[0].kwargs
        self.assertIn("Курс доллара вырос до 95 рублей", merged["text"])
        self.assertIn(first["link"], merged["text"])
        self.assertIn(duplicate["link"], merged["text"])
        self.assertIn("Ещё по теме", merged["text"])
        self.assertIn(">BBC</a>", merged["text"])
        self.assertEqual(
            merged["reply_markup"].inline_keyboard[0][0].url, first["link"]
        )
        self.assertIn("Погода в Москве", bot.send_message.await_args_list[1].kwargs["text"])
        self.assertEqual(
            [call.args for call in mark_mock.await_args_list],
            [
                ("-1001", [first["link"], duplicate["link"]]),
                ("-1001", [other["link"]]),
            ],
        )

    async def test_digest_mode_merges_similar_headlines_into_one_bullet(self) -> None:
        bot = AsyncMock()
        first = _item(1, source="Lenta.ru")
        first["title"] = "Курс доллара вырос до 95 рублей"
        duplicate = _item(2, source="BBC")
        duplicate["title"] = "Курс доллара вырос до 95 рублей на торгах"
        other = _item(3, source="RIA")
        other["title"] = "Погода в Москве 30 декабря"
        mark_mock = await self._run_one_iteration(
            bot,
            _prefs(delivery_mode="digest", max_items=5),
            general=[first, duplicate, other],
        )

        self.assertEqual(bot.send_message.await_count, 1)
        text = bot.send_message.await_args.kwargs["text"]
        self.assertEqual(text.count("▪️ "), 2)
        self.assertEqual(text.count("Курс доллара вырос до 95 рублей"), 1)
        self.assertIn(duplicate["link"], text)
        self.assertIn(">BBC</a>", text)
        mark_mock.assert_awaited_once_with(
            "-1001", [first["link"], duplicate["link"], other["link"]]
        )

    async def test_story_with_any_sent_link_is_not_resent(self) -> None:
        bot = AsyncMock()
        first = _item(1, source="Lenta.ru")
        first["title"] = "Курс доллара вырос до 95 рублей"
        duplicate = _item(2, source="BBC")
        duplicate["title"] = "Курс доллара вырос до 95 рублей на торгах"
        other = _item(3, source="RIA")
        other["title"] = "Погода в Москве 30 декабря"
        await self._run_one_iteration(
            bot,
            _prefs(max_items=5),
            general=[first, duplicate, other],
            sent_links=[duplicate["link"]],
        )

        self.assertEqual(bot.send_message.await_count, 1)
        self.assertIn("Погода в Москве", bot.send_message.await_args.kwargs["text"])
        self.assertNotIn("Курс доллара", bot.send_message.await_args.kwargs["text"])

    async def test_limit_counts_stories_not_merged_links(self) -> None:
        bot = AsyncMock()
        first = _item(1, source="Lenta.ru")
        first["title"] = "Курс доллара вырос до 95 рублей"
        duplicate = _item(2, source="BBC")
        duplicate["title"] = "Курс доллара вырос до 95 рублей на торгах"
        other = _item(3, source="RIA")
        other["title"] = "Погода в Москве 30 декабря"
        mark_mock = await self._run_one_iteration(
            bot, _prefs(max_items=1), general=[first, duplicate, other]
        )

        self.assertEqual(bot.send_message.await_count, 1)
        self.assertIn(duplicate["link"], bot.send_message.await_args.kwargs["text"])
        mark_mock.assert_awaited_once_with("-1001", [first["link"], duplicate["link"]])


class AutoScheduleTests(unittest.IsolatedAsyncioTestCase):
    def test_current_auto_slot_hourly(self) -> None:
        self.assertEqual(
            parser_module.current_auto_slot("hourly", now=_msk(12, 5)),
            "hourly:2026-12-30T12",
        )
        self.assertEqual(
            parser_module.current_auto_slot("hourly", now=_msk(0, 59)),
            "hourly:2026-12-30T00",
        )

    def test_current_auto_slot_every_three_hours(self) -> None:
        cases = {
            0: "3h:2026-12-30T00",
            2: "3h:2026-12-30T00",
            3: "3h:2026-12-30T03",
            5: "3h:2026-12-30T03",
            8: "3h:2026-12-30T06",
            11: "3h:2026-12-30T09",
            12: "3h:2026-12-30T12",
            17: "3h:2026-12-30T15",
            23: "3h:2026-12-30T21",
        }
        for hour, expected in cases.items():
            with self.subTest(hour=hour):
                self.assertEqual(
                    parser_module.current_auto_slot("every_3_hours", now=_msk(hour, 30)),
                    expected,
                )

    def test_current_auto_slot_morning_and_evening_windows(self) -> None:
        self.assertIsNone(parser_module.current_auto_slot("morning_evening", now=_msk(6, 59)))
        self.assertEqual(
            parser_module.current_auto_slot("morning_evening", now=_msk(7, 0)),
            "me:2026-12-30:morning",
        )
        self.assertEqual(
            parser_module.current_auto_slot("morning_evening", now=_msk(11, 59)),
            "me:2026-12-30:morning",
        )
        self.assertIsNone(parser_module.current_auto_slot("morning_evening", now=_msk(12, 0)))
        self.assertIsNone(parser_module.current_auto_slot("morning_evening", now=_msk(17, 59)))
        self.assertEqual(
            parser_module.current_auto_slot("morning_evening", now=_msk(18, 0)),
            "me:2026-12-30:evening",
        )
        self.assertEqual(
            parser_module.current_auto_slot("morning_evening", now=_msk(22, 59)),
            "me:2026-12-30:evening",
        )
        self.assertIsNone(parser_module.current_auto_slot("morning_evening", now=_msk(23, 0)))

    def test_unknown_schedule_has_no_slot(self) -> None:
        self.assertIsNone(parser_module.current_auto_slot("unknown", now=_msk(12)))

    async def _run(self, bot, prefs, **kwargs):
        helper = AutoNewsTestCase()
        return await helper._run_one_iteration(bot, prefs, **kwargs), helper

    async def test_hourly_marks_current_slot_after_send(self) -> None:
        bot = AsyncMock()
        mark, helper = await self._run(bot, _prefs(schedule="hourly"), general=[_item(1)])

        self.assertEqual(bot.send_message.await_count, 1)
        helper.last_slot_mock.assert_awaited_once_with("-1001", "hourly:2026-12-30T12")

    async def test_same_slot_is_not_repeated_after_restart(self) -> None:
        bot = AsyncMock()
        mark, helper = await self._run(
            bot,
            _prefs(schedule="hourly", last_slot="hourly:2026-12-30T12"),
            general=[_item(1)],
        )

        self.assertEqual(bot.send_message.await_count, 0)
        helper.last_auto_mock.assert_not_awaited()
        helper.last_slot_mock.assert_not_awaited()

    async def test_new_slot_is_sent_again(self) -> None:
        bot = AsyncMock()
        mark, helper = await self._run(
            bot,
            _prefs(schedule="hourly", last_slot="hourly:2026-12-30T11"),
            general=[_item(1)],
        )

        self.assertEqual(bot.send_message.await_count, 1)
        helper.last_slot_mock.assert_awaited_once_with("-1001", "hourly:2026-12-30T12")

    async def test_every_three_hours_respects_block(self) -> None:
        bot = AsyncMock()
        await self._run(
            bot,
            _prefs(schedule="every_3_hours", last_slot="3h:2026-12-30T12"),
            general=[_item(1)],
        )
        self.assertEqual(bot.send_message.await_count, 0)

        bot = AsyncMock()
        mark, helper = await self._run(
            bot,
            _prefs(schedule="every_3_hours", last_slot="3h:2026-12-30T09"),
            general=[_item(1)],
        )
        self.assertEqual(bot.send_message.await_count, 1)
        helper.last_slot_mock.assert_awaited_once_with("-1001", "3h:2026-12-30T12")

        # 13:00 всё ещё относится к блоку 12:00.
        bot = AsyncMock()
        await self._run(
            bot,
            _prefs(schedule="every_3_hours", last_slot="3h:2026-12-30T12"),
            general=[_item(1)],
            now=_msk(13, 10),
        )
        self.assertEqual(bot.send_message.await_count, 0)

    async def test_morning_evening_sends_only_in_windows(self) -> None:
        for hour, should_send in ((8, True), (12, False), (20, True), (23, False)):
            with self.subTest(hour=hour):
                bot = AsyncMock()
                mark, helper = await self._run(
                    bot,
                    _prefs(schedule="morning_evening"),
                    general=[_item(1)],
                    now=_msk(hour),
                )
                self.assertEqual(bot.send_message.await_count, 1 if should_send else 0)
                self.assertEqual(helper.last_auto_mock.await_count, 1 if should_send else 0)

    async def test_morning_evening_slot_not_repeated(self) -> None:
        bot = AsyncMock()
        await self._run(
            bot,
            _prefs(schedule="morning_evening", last_slot="me:2026-12-30:morning"),
            general=[_item(1)],
            now=_msk(9),
        )
        self.assertEqual(bot.send_message.await_count, 0)

        bot = AsyncMock()
        mark, helper = await self._run(
            bot,
            _prefs(schedule="morning_evening", last_slot="me:2026-12-30:morning"),
            general=[_item(1)],
            now=_msk(19),
        )
        self.assertEqual(bot.send_message.await_count, 1)
        helper.last_slot_mock.assert_awaited_once_with("-1001", "me:2026-12-30:evening")

    async def test_quiet_hours_do_not_mark_slot(self) -> None:
        bot = AsyncMock()
        mark, helper = await self._run(
            bot, _prefs(schedule="hourly"), general=[_item(1)], quiet=True
        )

        self.assertEqual(bot.send_message.await_count, 0)
        helper.last_auto_mock.assert_not_awaited()
        helper.last_slot_mock.assert_not_awaited()

    async def test_no_fresh_marks_slot_so_cycle_is_not_rechecked_every_minute(self) -> None:
        bot = AsyncMock()
        mark, helper = await self._run(
            bot,
            _prefs(schedule="hourly"),
            general=[_item(1)],
            sent_links=[_item(1)["link"]],
        )

        self.assertEqual(bot.send_message.await_count, 0)
        helper.last_slot_mock.assert_awaited_once_with("-1001", "hourly:2026-12-30T12")

    async def test_send_error_does_not_mark_slot(self) -> None:
        bot = AsyncMock()
        bot.send_message.side_effect = RuntimeError("telegram down")
        mark, helper = await self._run(bot, _prefs(schedule="hourly"), general=[_item(1)])

        helper.last_slot_mock.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()

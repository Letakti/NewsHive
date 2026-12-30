import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

import debug_panel
import parser as parser_module
import storage.db as db
from config import NEWS_SOURCES
from formatters import MSK_TZ


def _msk(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 30, hour, minute, tzinfo=MSK_TZ)


def _news(index: int, title: str | None = None) -> dict:
    return {
        "title": title or f"Новость {index}",
        "link": f"https://example.com/{index}",
        "source": "Lenta.ru",
        "summary": f"Описание {index}",
        "published": datetime(2026, 12, 30, 9, 0, tzinfo=MSK_TZ),
    }


class DebugWebPanelTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self._db_path = str(Path(self._tmpdir.name) / "test.db")
        patcher = patch.object(db, "DB_PATH", self._db_path)
        patcher.start()
        self.addCleanup(patcher.stop)

        await db.init_db()
        await db.add_user_source("100", "My Feed", "https://example.com/rss")
        await db.update_preferences("100", max_items_per_push=5)
        await db.add_bot_group("-1001")

        self.client = TestClient(TestServer(debug_panel.create_debug_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_index_page_returns_html(self) -> None:
        response = await self.client.get("/")
        self.assertEqual(response.status, 200)
        body = await response.text()
        self.assertIn("NewsHive", body)
        self.assertIn("Проверить авторассылки", body)
        self.assertIn("Рассылка сообщений", body)
        self.assertIn("Всем пользователям", body)
        self.assertIn("Только админам", body)

    async def test_api_broadcast_recipients(self) -> None:
        with patch.object(debug_panel.broadcast, "ADMIN_IDS", {"100", "200"}):
            response = await self.client.get("/api/broadcast/recipients")
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload["all"], {"count": 1, "ids": ["100"]})
        self.assertEqual(payload["admins"], {"count": 2, "ids": ["100", "200"]})

    async def test_api_broadcast_preview(self) -> None:
        response = await self.client.post(
            "/api/broadcast/preview", json={"text": "**Привет** <мир>"}
        )
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload["html"], "<b>Привет</b> &lt;мир&gt;")

        empty = await self.client.post("/api/broadcast/preview", json={"text": "   "})
        self.assertEqual(empty.status, 400)
        self.assertIn("текст", (await empty.json())["error"].lower())

        bad_json = await self.client.post(
            "/api/broadcast/preview",
            data="not-json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(bad_json.status, 400)

    async def test_api_broadcast_send_requires_running_bot(self) -> None:
        with patch.dict(debug_panel._RUNTIME, {"bot": None}):
            response = await self.client.post(
                "/api/broadcast/send", json={"text": "Привет", "audience": "all"}
            )
        self.assertEqual(response.status, 503)
        self.assertIn("Бот ещё не запущен", (await response.json())["error"])

    async def test_api_broadcast_send_calls_bot(self) -> None:
        fake_bot = AsyncMock()
        with patch.dict(debug_panel._RUNTIME, {"bot": fake_bot}), \
             patch.object(debug_panel.broadcast, "ADMIN_IDS", {"200"}):
            response = await self.client.post(
                "/api/broadcast/send", json={"text": "**Всем** привет", "audience": "all"}
            )
            admin_response = await self.client.post(
                "/api/broadcast/send", json={"text": "Админ", "audience": "admins"}
            )

        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload["sent"], 1)
        self.assertEqual(payload["failed"], 0)
        fake_bot.send_message.assert_any_await(
            chat_id="100", text="<b>Всем</b> привет", parse_mode="HTML"
        )
        self.assertEqual(admin_response.status, 200)
        fake_bot.send_message.assert_any_await(
            chat_id="200", text="Админ", parse_mode="HTML"
        )
        self.assertEqual(fake_bot.send_message.await_count, 2)

    async def test_api_broadcast_send_validation_errors(self) -> None:
        fake_bot = AsyncMock()
        with patch.dict(debug_panel._RUNTIME, {"bot": fake_bot}):
            bad_audience = await self.client.post(
                "/api/broadcast/send", json={"text": "Привет", "audience": "groups"}
            )
            empty_text = await self.client.post(
                "/api/broadcast/send", json={"text": "", "audience": "all"}
            )
        self.assertEqual(bad_audience.status, 400)
        self.assertEqual(empty_text.status, 400)
        fake_bot.send_message.assert_not_awaited()

        with patch.dict(debug_panel._RUNTIME, {"bot": fake_bot}), \
             patch.object(debug_panel.broadcast, "ADMIN_IDS", set()):
            no_recipients = await self.client.post(
                "/api/broadcast/send", json={"text": "Привет", "audience": "admins"}
            )
        self.assertEqual(no_recipients.status, 400)
        self.assertIn("Нет получателей", (await no_recipients.json())["error"])

    async def test_api_status(self) -> None:
        response = await self.client.get("/api/status")
        self.assertEqual(response.status, 200)
        payload = await response.json()

        self.assertEqual(payload["db_path"], self._db_path)
        self.assertEqual(payload["user_sources_count"], 1)
        self.assertEqual(payload["user_preferences_count"], 1)
        self.assertEqual(payload["bot_groups_count"], 1)
        self.assertIn("uptime_human", payload)

    async def test_api_db(self) -> None:
        response = await self.client.get("/api/db")
        self.assertEqual(response.status, 200)
        payload = await response.json()

        self.assertEqual(
            payload["user_sources"][0]["source_name"], "My Feed"
        )
        self.assertEqual(payload["user_preferences"]["100"]["max_items_per_push"], 5)
        self.assertEqual(payload["user_preferences"]["100"]["delivery_mode"], "stream")
        self.assertEqual(payload["bot_groups"], ["-1001"])

    async def test_api_logs_returns_requested_number_of_lines(self) -> None:
        response = await self.client.get("/api/logs?lines=5")
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertIsInstance(payload["lines"], list)
        self.assertLessEqual(len(payload["lines"]), 5)

    async def test_api_rss_uses_checker(self) -> None:
        sample = [
            {
                "name": "My Feed",
                "url": "https://example.com/rss",
                "group": "custom",
                "owner": "100",
                "ok": True,
                "http_status": 200,
                "items": 3,
                "latency_ms": 42,
                "error": None,
                "first_title": "Title",
            }
        ]
        with patch.object(debug_panel, "check_rss_sources", AsyncMock(return_value=sample)):
            response = await self.client.get("/api/rss")
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload["results"], sample)

    async def test_api_auto_uses_checker(self) -> None:
        sample = {"now_msk": "12:00 30.12.2026", "groups_count": 0, "groups": []}
        with patch.object(debug_panel, "check_auto_deliveries", AsyncMock(return_value=sample)):
            response = await self.client.get("/api/auto")
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload, sample)

    async def test_token_auth(self) -> None:
        with patch.object(debug_panel, "DEBUG_PANEL_TOKEN", "secret"):
            unauthorized = await self.client.get("/api/status")
            self.assertEqual(unauthorized.status, 401)

            by_query = await self.client.get("/api/status?token=secret")
            self.assertEqual(by_query.status, 200)

            by_header = await self.client.get("/api/status", headers={"X-Debug-Token": "secret"})
            self.assertEqual(by_header.status, 200)


class RssCheckTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_check_rss_includes_standard_and_custom_sources(self) -> None:
        custom_rows = [
            {"user_id": "100", "source_name": "My Feed", "source_url": "https://example.com/rss"}
        ]

        async def fake_probe(session, name, url, group, owner):
            return {"name": name, "url": url, "group": group, "owner": owner, "ok": True}

        with patch.object(db, "get_all_user_sources", AsyncMock(return_value=custom_rows)), \
             patch.object(debug_panel, "_probe_feed", side_effect=fake_probe):
            results = await debug_panel.check_rss_sources()

        self.assertEqual(len(results), len(NEWS_SOURCES) + 1)
        self.assertTrue(any(r["group"] == "custom" and r["owner"] == "100" for r in results))
        self.assertTrue(any(r["group"] == "standard" for r in results))


class AutoDeliveryCheckTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self._db_path = str(Path(self._tmpdir.name) / "test.db")
        patcher = patch.object(db, "DB_PATH", self._db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        await db.init_db()

    async def test_ready_digest_report(self) -> None:
        await db.add_bot_group("-1001")
        await db.update_preferences(
            "-1001",
            auto_delivery_enabled=True,
            delivery_mode="digest",
            max_items_per_push=2,
            only_top_news=True,
            quiet_hours_start=23,
            quiet_hours_end=7,
        )
        await db.mark_links_sent("-1001", ["https://example.com/1"])
        candidates = [_news(1), _news(2), _news(3)]

        with patch.object(debug_panel, "_current_msk", return_value=_msk(12)), \
             patch.object(parser_module, "get_auto_news", AsyncMock(return_value=candidates)) as auto_mock:
            report = await debug_panel.check_auto_deliveries()

        self.assertEqual(report["groups_count"], 1)
        self.assertEqual(report["now_msk"], "12:00 30.12.2026")
        group = report["groups"][0]
        self.assertEqual(group["action"], "ready")
        self.assertFalse(group["quiet_now"])
        self.assertEqual(group["candidates_count"], 3)
        self.assertEqual(group["already_sent_count"], 1)
        self.assertEqual(group["fresh_count"], 2)
        self.assertEqual(group["sent_links_count"], 1)
        self.assertIsNotNone(group["last_sent_msk"])
        self.assertEqual(group["would_send_messages"], 1)
        self.assertEqual(group["sample_titles"], ["Новость 2", "Новость 3"])
        auto_mock.assert_awaited_once_with("-1001", only_top_news=True, limit=9)

    async def test_ready_stream_report_with_general_news(self) -> None:
        await db.add_bot_group("-1002")
        await db.update_preferences(
            "-1002",
            auto_delivery_enabled=True,
            delivery_mode="stream",
            max_items_per_push=2,
            only_top_news=False,
        )
        candidates = [_news(1), _news(2), _news(3)]

        with patch.object(debug_panel, "_current_msk", return_value=_msk(12)), \
             patch.object(parser_module, "get_auto_news", AsyncMock(return_value=candidates)) as auto_mock:
            report = await debug_panel.check_auto_deliveries()

        group = report["groups"][0]
        self.assertEqual(group["action"], "ready")
        self.assertEqual(group["fresh_count"], 2)
        self.assertEqual(group["would_send_messages"], 2)
        self.assertEqual(group["sent_links_count"], 0)
        self.assertIsNone(group["last_sent_msk"])
        auto_mock.assert_awaited_once_with("-1002", only_top_news=False, limit=30)

    async def test_quiet_hours_skip_rss_check(self) -> None:
        await db.add_bot_group("-1001")
        await db.update_preferences(
            "-1001",
            auto_delivery_enabled=True,
            only_top_news=True,
            quiet_hours_start=23,
            quiet_hours_end=7,
        )

        with patch.object(debug_panel, "_current_msk", return_value=_msk(23, 30)), \
             patch.object(parser_module, "get_auto_news", AsyncMock()) as auto_mock:
            report = await debug_panel.check_auto_deliveries()

        group = report["groups"][0]
        self.assertEqual(group["action"], "quiet")
        self.assertTrue(group["quiet_now"])
        self.assertIsNone(group["fresh_count"])
        self.assertEqual(group["would_send_messages"], 0)
        self.assertEqual(group["sample_titles"], [])
        auto_mock.assert_not_awaited()

    async def test_no_fresh_links_means_no_fresh(self) -> None:
        await db.add_bot_group("-1001")
        await db.update_preferences("-1001", auto_delivery_enabled=True, only_top_news=True)
        candidates = [_news(1), _news(2)]
        await db.mark_links_sent("-1001", [item["link"] for item in candidates])

        with patch.object(debug_panel, "_current_msk", return_value=_msk(12)), \
             patch.object(parser_module, "get_auto_news", AsyncMock(return_value=candidates)):
            report = await debug_panel.check_auto_deliveries()

        group = report["groups"][0]
        self.assertEqual(group["action"], "no_fresh")
        self.assertEqual(group["candidates_count"], 2)
        self.assertEqual(group["already_sent_count"], 2)
        self.assertEqual(group["fresh_count"], 0)
        self.assertEqual(group["would_send_messages"], 0)

    async def test_fetch_error_is_reported(self) -> None:
        await db.add_bot_group("-1001")
        await db.update_preferences("-1001", auto_delivery_enabled=True, only_top_news=True)

        with patch.object(debug_panel, "_current_msk", return_value=_msk(12)), \
             patch.object(parser_module, "get_auto_news", AsyncMock(side_effect=RuntimeError("boom"))):
            report = await debug_panel.check_auto_deliveries()

        group = report["groups"][0]
        self.assertEqual(group["action"], "error")
        self.assertEqual(group["error"], "boom")
        self.assertEqual(group["would_send_messages"], 0)

    async def test_no_groups_report(self) -> None:
        report = await debug_panel.check_auto_deliveries()
        self.assertEqual(report["groups_count"], 0)
        self.assertEqual(report["groups"], [])
        text = debug_panel.format_auto_text(report)
        self.assertIn("авторассылкой нет", text)

    async def test_disabled_chat_is_not_checked(self) -> None:
        await db.add_bot_group("-1001")
        await db.update_preferences("-1001", auto_delivery_enabled=False)

        with patch.object(debug_panel, "_current_msk", return_value=_msk(12)), \
             patch.object(parser_module, "get_auto_news", AsyncMock()) as auto_mock:
            report = await debug_panel.check_auto_deliveries()

        self.assertEqual(report["groups_count"], 0)
        auto_mock.assert_not_awaited()

    async def test_morning_evening_outside_window_is_off_schedule(self) -> None:
        await db.add_bot_group("-1001")
        await db.update_preferences(
            "-1001",
            auto_delivery_enabled=True,
            auto_schedule="morning_evening",
        )

        with patch.object(debug_panel, "_current_msk", return_value=_msk(12)), \
             patch.object(parser_module, "get_auto_news", AsyncMock()) as auto_mock:
            report = await debug_panel.check_auto_deliveries()

        group = report["groups"][0]
        self.assertEqual(group["action"], "off_schedule")
        self.assertEqual(group["auto_schedule_label"], "Утром и вечером")
        self.assertIsNone(group["current_slot"])
        self.assertEqual(group["would_send_messages"], 0)
        auto_mock.assert_not_awaited()

    async def test_already_done_slot_is_not_checked(self) -> None:
        await db.add_bot_group("-1001")
        await db.update_preferences(
            "-1001",
            auto_delivery_enabled=True,
            auto_schedule="every_3_hours",
        )
        await db.set_auto_slot("-1001", "3h:2026-12-30T12")

        with patch.object(debug_panel, "_current_msk", return_value=_msk(12, 30)), \
             patch.object(parser_module, "get_auto_news", AsyncMock()) as auto_mock:
            report = await debug_panel.check_auto_deliveries()

        group = report["groups"][0]
        self.assertEqual(group["action"], "already_done")
        self.assertTrue(group["slot_done"])
        self.assertEqual(group["last_auto_slot"], "3h:2026-12-30T12")
        self.assertEqual(group["auto_schedule_label"], "Каждые 3 часа")
        auto_mock.assert_not_awaited()
        text = debug_panel.format_auto_text(report)
        self.assertIn("Расписание: Каждые 3 часа", text)
        self.assertIn("слот уже обработан", text)

    async def test_muted_candidates_are_not_counted_as_fresh(self) -> None:
        await db.add_bot_group("-1001")
        await db.update_preferences(
            "-1001", auto_delivery_enabled=True, only_top_news=True
        )
        await db.add_user_mute("-1001", "реклама")
        candidates = [
            _news(1, "Обычная новость"),
            _news(2, "Реклама: распродажа"),
            _news(3, "Ещё новость"),
        ]

        with patch.object(debug_panel, "_current_msk", return_value=_msk(12)), \
             patch.object(parser_module, "get_auto_news", AsyncMock(return_value=candidates)):
            report = await debug_panel.check_auto_deliveries()

        group = report["groups"][0]
        self.assertEqual(group["action"], "ready")
        self.assertEqual(group["candidates_count"], 3)
        self.assertEqual(group["fresh_count"], 2)
        self.assertEqual(group["sample_titles"], ["Обычная новость", "Ещё новость"])

    async def test_all_candidates_muted_means_no_fresh(self) -> None:
        await db.add_bot_group("-1001")
        await db.update_preferences(
            "-1001", auto_delivery_enabled=True, only_top_news=True
        )
        await db.add_user_mute("-1001", "реклама")
        candidates = [_news(1, "Реклама: распродажа")]

        with patch.object(debug_panel, "_current_msk", return_value=_msk(12)), \
             patch.object(parser_module, "get_auto_news", AsyncMock(return_value=candidates)):
            report = await debug_panel.check_auto_deliveries()

        group = report["groups"][0]
        self.assertEqual(group["action"], "no_fresh")
        self.assertEqual(group["fresh_count"], 0)
        self.assertEqual(group["would_send_messages"], 0)

    async def test_similar_headlines_are_counted_as_one_story(self) -> None:
        await db.add_bot_group("-1001")
        await db.update_preferences(
            "-1001",
            auto_delivery_enabled=True,
            delivery_mode="stream",
            max_items_per_push=2,
            only_top_news=False,
        )
        candidates = [
            _news(1, "Курс доллара вырос до 95 рублей"),
            _news(2, "Курс доллара вырос до 95 рублей на торгах"),
            _news(3, "Погода в Москве 30 декабря"),
        ]

        with patch.object(debug_panel, "_current_msk", return_value=_msk(12)), \
             patch.object(parser_module, "get_auto_news", AsyncMock(return_value=candidates)):
            report = await debug_panel.check_auto_deliveries()

        group = report["groups"][0]
        self.assertEqual(group["action"], "ready")
        self.assertEqual(group["fresh_count"], 2)
        self.assertEqual(group["would_send_messages"], 2)
        self.assertEqual(
            group["sample_titles"],
            ["Курс доллара вырос до 95 рублей", "Погода в Москве 30 декабря"],
        )


class DebugFormattingTestCase(unittest.TestCase):
    def test_format_db_text_escapes_html(self) -> None:
        snapshot = {
            "user_sources": [
                {
                    "user_id": "1",
                    "source_name": "<script>alert(1)</script>",
                    "source_url": "https://example.com/?a=1&b=2",
                    "created_at": "2026-01-01T00:00:00+00:00",
                }
            ],
            "user_preferences": {},
            "bot_groups": [],
        }
        text = debug_panel.format_db_text(snapshot)
        self.assertNotIn("<script>", text)
        self.assertIn("&lt;script&gt;", text)
        self.assertIn("a=1&amp;b=2", text)

    def test_format_auto_text_escapes_and_shows_details(self) -> None:
        report = {
            "now_msk": "12:00 30.12.2026",
            "groups": [
                {
                    "chat_id": "-1001",
                    "delivery_mode": "digest",
                    "max_items_per_push": 2,
                    "only_top_news": True,
                    "quiet_hours": {"start": 23, "end": 7},
                    "quiet_now": False,
                    "sent_links_count": 5,
                    "last_sent_msk": "10:00 30.12",
                    "action": "ready",
                    "candidates_count": 3,
                    "already_sent_count": 1,
                    "fresh_count": 2,
                    "would_send_messages": 1,
                    "sample_titles": ["<script>alert(1)</script>", "Новость & ещё"],
                    "error": None,
                },
                {
                    "chat_id": "-1002",
                    "delivery_mode": "stream",
                    "max_items_per_push": 3,
                    "only_top_news": False,
                    "quiet_hours": {"start": 23, "end": 7},
                    "quiet_now": True,
                    "sent_links_count": 0,
                    "last_sent_msk": None,
                    "action": "quiet",
                    "candidates_count": None,
                    "already_sent_count": None,
                    "fresh_count": None,
                    "would_send_messages": 0,
                    "sample_titles": [],
                    "error": None,
                },
                {
                    "chat_id": "-1003",
                    "delivery_mode": "stream",
                    "max_items_per_push": 3,
                    "only_top_news": True,
                    "quiet_hours": {"start": 23, "end": 7},
                    "quiet_now": False,
                    "sent_links_count": 0,
                    "last_sent_msk": None,
                    "action": "error",
                    "candidates_count": None,
                    "already_sent_count": None,
                    "fresh_count": None,
                    "would_send_messages": 0,
                    "sample_titles": [],
                    "error": "<img onerror=alert(1)>",
                },
            ],
        }
        text = debug_panel.format_auto_text(report)

        self.assertNotIn("<script>", text)
        self.assertNotIn("<img", text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", text)
        self.assertIn("&lt;img onerror=alert(1)&gt;", text)
        self.assertIn("Новость &amp; ещё", text)
        self.assertIn("Чат -1001", text)
        self.assertIn("готова к отправке", text)
        self.assertIn("Режим: дайджест, макс. 2, только топ: да", text)
        self.assertIn("Тихие часы: 23:00–07:00 МСК (сейчас не действуют)", text)
        self.assertIn("Отправлено ссылок: 5, последняя: 10:00 30.12 МСК", text)
        self.assertIn("Будет отправлено: 1 сообщ. (дайджест)", text)
        self.assertIn("Чат -1002", text)
        self.assertIn("тихие часы — пропуск", text)
        self.assertIn("сейчас действуют", text)
        self.assertIn("Ошибка: &lt;img onerror=alert(1)&gt;", text)

    def test_format_logs_chunks_escape_and_limit(self) -> None:
        lines = ["<b>line</b> " + "x" * 5000]
        chunks = debug_panel.format_logs_chunks(lines, limit=500)
        self.assertEqual(len(chunks), 1)
        self.assertTrue(chunks[0].startswith("<pre>"))
        self.assertTrue(chunks[0].endswith("</pre>"))
        self.assertNotIn("<b>", chunks[0])
        self.assertLess(len(chunks[0]), 4096)


if __name__ == "__main__":
    unittest.main()

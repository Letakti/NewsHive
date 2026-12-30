import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

import debug_panel
import storage.db as db
from config import NEWS_SOURCES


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

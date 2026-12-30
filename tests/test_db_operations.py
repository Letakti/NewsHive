import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import storage.db as db


class DbOperationsTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self._db_path = str(Path(self._tmpdir.name) / "test.db")
        patcher = patch.object(db, "DB_PATH", self._db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        await db.init_db()

    async def test_init_db_enables_wal_and_is_idempotent(self) -> None:
        await db.init_db()
        await db.init_db()

        conn = sqlite3.connect(self._db_path)
        try:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(journal_mode.lower(), "wal")

    async def test_update_preferences_defaults_for_new_user(self) -> None:
        prefs = await db.update_preferences("100", max_items_per_push=4)

        self.assertEqual(
            prefs,
            {
                "delivery_mode": "stream",
                "max_items_per_push": 4,
                "only_top_news": True,
                "quiet_hours": {"start": 23, "end": 7},
                "auto_delivery_enabled": False,
                "auto_schedule": "hourly",
                "last_auto_slot": None,
            },
        )

    async def test_partial_update_preserves_other_preferences(self) -> None:
        await db.update_preferences(
            "100",
            delivery_mode="digest",
            max_items_per_push=5,
            only_top_news=False,
            quiet_hours_start=22,
            quiet_hours_end=8,
        )

        prefs = await db.update_preferences("100", max_items_per_push=7)

        self.assertEqual(
            prefs,
            {
                "delivery_mode": "digest",
                "max_items_per_push": 7,
                "only_top_news": False,
                "quiet_hours": {"start": 22, "end": 8},
                "auto_delivery_enabled": False,
                "auto_schedule": "hourly",
                "last_auto_slot": None,
            },
        )

        prefs = await db.update_preferences("100", quiet_hours_start=0)
        self.assertEqual(
            prefs,
            {
                "delivery_mode": "digest",
                "max_items_per_push": 7,
                "only_top_news": False,
                "quiet_hours": {"start": 0, "end": 8},
                "auto_delivery_enabled": False,
                "auto_schedule": "hourly",
                "last_auto_slot": None,
            },
        )

    async def test_auto_schedule_and_slot_are_persisted(self) -> None:
        await db.update_preferences("100", auto_delivery_enabled=True)
        prefs = await db.update_preferences("100", auto_schedule="every_3_hours")
        self.assertEqual(prefs["auto_schedule"], "every_3_hours")
        self.assertTrue(prefs["auto_delivery_enabled"])
        self.assertIsNone(prefs["last_auto_slot"])

        await db.set_auto_slot("100", "3h:2026-12-30T12")
        prefs = await db.get_preferences("100")
        self.assertEqual(prefs["last_auto_slot"], "3h:2026-12-30T12")

        # Смена расписания не сбрасывает отметку слота и остальные настройки.
        prefs = await db.update_preferences("100", auto_schedule="morning_evening")
        self.assertEqual(prefs["auto_schedule"], "morning_evening")
        self.assertEqual(prefs["last_auto_slot"], "3h:2026-12-30T12")

    async def test_auto_delivery_requires_explicit_enable(self) -> None:
        await db.update_preferences("42", max_items_per_push=2)
        await db.update_preferences("-1001", auto_delivery_enabled=True)
        await db.update_preferences("43", auto_delivery_enabled=True)

        self.assertEqual(await db.get_auto_delivery_chat_ids(), ["-1001", "43"])
        prefs = await db.get_preferences("42")
        self.assertFalse(prefs["auto_delivery_enabled"])

        prefs = await db.update_preferences("42", auto_delivery_enabled=True)
        self.assertTrue(prefs["auto_delivery_enabled"])
        self.assertIn("42", await db.get_auto_delivery_chat_ids())

        prefs = await db.update_preferences("42", auto_delivery_enabled=False)
        self.assertFalse(prefs["auto_delivery_enabled"])
        self.assertNotIn("42", await db.get_auto_delivery_chat_ids())

    async def test_old_database_migrates_without_losing_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            old_path = str(Path(tmpdir) / "old.db")
            conn = sqlite3.connect(old_path)
            try:
                conn.execute(
                    """
                    CREATE TABLE user_preferences (
                        user_id TEXT PRIMARY KEY,
                        delivery_mode TEXT,
                        max_items_per_push INTEGER,
                        only_top_news BOOLEAN,
                        quiet_start INTEGER,
                        quiet_end INTEGER,
                        updated_at TIMESTAMP
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO user_preferences VALUES
                    ('100', 'digest', 4, 0, 22, 8, '2026-01-01T00:00:00+00:00')
                    """
                )
                conn.commit()
            finally:
                conn.close()

            with patch.object(db, "DB_PATH", old_path):
                await db.init_db()
                await db.init_db()
                prefs = await db.get_preferences("100")
                enabled = await db.get_auto_delivery_chat_ids()

            self.assertEqual(prefs["delivery_mode"], "digest")
            self.assertEqual(prefs["max_items_per_push"], 4)
            self.assertEqual(prefs["quiet_hours"], {"start": 22, "end": 8})
            self.assertFalse(prefs["auto_delivery_enabled"])
            self.assertEqual(prefs["auto_schedule"], "hourly")
            self.assertIsNone(prefs["last_auto_slot"])
            self.assertEqual(enabled, [])

            conn = sqlite3.connect(old_path)
            try:
                versions = [
                    row[0]
                    for row in conn.execute(
                        "SELECT version FROM schema_migrations ORDER BY version"
                    ).fetchall()
                ]
                columns = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(user_preferences)").fetchall()
                }
            finally:
                conn.close()
            self.assertEqual(versions, [1, 2, 3, 4, 5])
            self.assertIn("auto_delivery_enabled", columns)
            self.assertIn("auto_schedule", columns)
            self.assertIn("last_auto_slot", columns)

            conn = sqlite3.connect(old_path)
            try:
                tables = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
            finally:
                conn.close()
            for table in (
                "user_follows",
                "user_mutes",
                "news_cache",
                "saved_news",
                "morning_settings",
            ):
                self.assertIn(table, tables)

    async def test_saved_news_lifecycle(self) -> None:
        published = datetime(2026, 12, 30, 11, 35, tzinfo=timezone.utc)
        item = {
            "title": "Заголовок <b>",
            "link": "https://example.com/news/1?a=1&b=2",
            "source": "Lenta.ru",
            "summary": "Описание",
            "published": published,
        }
        token = await db.remember_news_item(item)
        self.assertEqual(len(token), 16)
        self.assertEqual(token, db.news_token(item["link"]))
        self.assertEqual(await db.remember_news_item(dict(item, title="Новый заголовок")), token)
        self.assertEqual(await db.remember_news_item({"title": "Без ссылки"}), "")

        cached = await db.get_cached_news(token)
        self.assertEqual(cached["title"], "Новый заголовок")
        self.assertEqual(cached["source"], "Lenta.ru")
        self.assertEqual(cached["published"], published.isoformat())
        self.assertIsNone(await db.get_cached_news("nope"))

        self.assertTrue(await db.add_saved_news("42", cached))
        self.assertFalse(await db.add_saved_news("42", cached))
        self.assertTrue(await db.add_saved_news("43", cached))
        self.assertFalse(await db.add_saved_news("42", {"title": "Без ссылки"}))

        saved = await db.get_saved_news("42")
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["token"], token)
        self.assertEqual(saved[0]["title"], "Новый заголовок")
        self.assertEqual(saved[0]["link"], item["link"])
        self.assertEqual(saved[0]["source"], "Lenta.ru")
        self.assertIsNotNone(saved[0]["saved_at"])
        self.assertEqual(len(await db.get_saved_news("43")), 1)
        self.assertEqual(await db.get_saved_news("44"), [])

        self.assertTrue(await db.remove_saved_news("42", token))
        self.assertFalse(await db.remove_saved_news("42", token))
        self.assertEqual(await db.get_saved_news("42"), [])
        self.assertEqual(len(await db.get_saved_news("43")), 1)

    async def test_morning_settings_lifecycle(self) -> None:
        default = await db.get_morning_settings("42")
        self.assertEqual(
            default,
            {
                "enabled": False,
                "city": None,
                "weather_enabled": False,
                "currency_enabled": False,
                "last_morning_date": None,
            },
        )
        self.assertEqual(await db.get_morning_digest_chat_ids(), [])

        updated = await db.update_morning_settings("42", enabled=True)
        self.assertTrue(updated["enabled"])
        self.assertFalse(updated["weather_enabled"])
        self.assertEqual(await db.get_morning_digest_chat_ids(), ["42"])

        await db.update_morning_settings("43", enabled=True, city="Москва")
        updated = await db.update_morning_settings(
            "42", city="Санкт-Петербург", weather_enabled=True, currency_enabled=True
        )
        self.assertEqual(updated["city"], "Санкт-Петербург")
        self.assertTrue(updated["weather_enabled"])
        self.assertTrue(updated["currency_enabled"])
        self.assertTrue(updated["enabled"])
        self.assertEqual(await db.get_morning_digest_chat_ids(), ["42", "43"])

        # Повторное включение без явного города не должно затирать город.
        updated = await db.update_morning_settings("42", enabled=False)
        self.assertFalse(updated["enabled"])
        self.assertEqual(updated["city"], "Санкт-Петербург")
        self.assertEqual(await db.get_morning_digest_chat_ids(), ["43"])

        await db.set_morning_date("43", "2026-12-30")
        settings_43 = await db.get_morning_settings("43")
        self.assertEqual(settings_43["last_morning_date"], "2026-12-30")
        self.assertEqual(await db.get_morning_settings("44"), db.DEFAULT_MORNING_SETTINGS)

    async def test_follows_and_mutes_are_isolated_per_chat(self) -> None:
        self.assertEqual(await db.get_user_follows("1"), [])
        self.assertEqual(await db.get_user_mutes("1"), [])
        self.assertEqual(await db.load_all_follows(), {})

        self.assertTrue(await db.add_user_follow("1", "выборы"))
        self.assertFalse(await db.add_user_follow("1", "выборы"))
        self.assertTrue(await db.add_user_follow("1", "курс доллара"))
        self.assertTrue(await db.add_user_follow("2", "погода"))
        self.assertTrue(await db.add_user_mute("1", "реклама"))
        self.assertFalse(await db.add_user_mute("1", "реклама"))

        self.assertEqual(await db.get_user_follows("1"), ["выборы", "курс доллара"])
        self.assertEqual(await db.get_user_follows("2"), ["погода"])
        self.assertEqual(
            await db.load_all_follows(),
            {"1": ["выборы", "курс доллара"], "2": ["погода"]},
        )
        self.assertEqual(await db.get_user_mutes("1"), ["реклама"])
        self.assertEqual(await db.get_user_mutes("2"), [])

        self.assertTrue(await db.remove_user_follow("1", "выборы"))
        self.assertFalse(await db.remove_user_follow("1", "выборы"))
        self.assertTrue(await db.remove_user_mute("1", "реклама"))
        self.assertFalse(await db.remove_user_mute("1", "реклама"))
        self.assertEqual(await db.get_user_follows("1"), ["курс доллара"])
        self.assertEqual(await db.get_user_mutes("1"), [])

    async def test_update_preferences_isolated_between_users(self) -> None:
        await db.update_preferences("1", delivery_mode="digest")
        prefs = await db.update_preferences("2", only_top_news=False)

        self.assertEqual(prefs["delivery_mode"], "stream")
        self.assertFalse(prefs["only_top_news"])

        prefs_user_1 = await db.get_preferences("1")
        self.assertEqual(prefs_user_1["delivery_mode"], "digest")
        self.assertTrue(prefs_user_1["only_top_news"])

    async def test_add_duplicate_and_remove_user_source(self) -> None:
        self.assertTrue(await db.add_user_source("100", "My Feed", "https://example.com/rss"))
        self.assertFalse(await db.add_user_source("100", "My Feed", "https://example.com/rss"))

        sources = await db.get_user_sources_for_user("100")
        self.assertEqual(sources, {"My Feed": "https://example.com/rss"})
        self.assertEqual(await db.get_user_sources_for_user("200"), {})

        self.assertTrue(await db.remove_user_source("100", "My Feed"))
        self.assertFalse(await db.remove_user_source("100", "My Feed"))
        self.assertEqual(await db.get_user_sources_for_user("100"), {})

    async def test_bot_groups_lifecycle(self) -> None:
        self.assertEqual(await db.get_bot_group_ids(), [])

        await db.add_bot_group("-1001")
        await db.add_bot_group("-1001")
        await db.add_bot_group("-1002")
        self.assertEqual(sorted(await db.get_bot_group_ids()), ["-1001", "-1002"])

        await db.remove_bot_group("-1001")
        self.assertEqual(await db.get_bot_group_ids(), ["-1002"])

    async def test_sent_news_links_are_stored_per_chat(self) -> None:
        self.assertEqual(await db.get_sent_links("-1001"), set())

        await db.mark_links_sent("-1001", ["https://example.com/1", "https://example.com/2"])
        await db.mark_links_sent("-1001", ["https://example.com/1", "https://example.com/3"])
        await db.mark_links_sent("-1002", ["https://example.com/1"])

        self.assertEqual(
            await db.get_sent_links("-1001"),
            {
                "https://example.com/1",
                "https://example.com/2",
                "https://example.com/3",
            },
        )
        self.assertEqual(await db.get_sent_links("-1002"), {"https://example.com/1"})
        self.assertEqual(await db.get_sent_links("-1003"), set())

    async def test_remember_user_and_get_all_user_ids(self) -> None:
        await db.remember_user("42", "alice", "Alice A")
        await db.remember_user("42", "alice_new", "Alice B")
        await db.remember_user("-1001", "", "Group")
        await db.remember_user("abc", "", "Invalid")
        await db.remember_user("0", "", "Zero")
        await db.update_preferences("7", max_items_per_push=2)
        await db.update_preferences("-1002", max_items_per_push=2)
        await db.add_user_source("8", "Feed", "https://example.com/rss")

        self.assertEqual(await db.get_all_user_ids(), ["7", "8", "42"])

        conn = sqlite3.connect(self._db_path)
        try:
            row = conn.execute(
                "SELECT username, full_name FROM bot_users WHERE user_id = '42'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row, ("alice_new", "Alice B"))

    async def test_sent_news_stats(self) -> None:
        self.assertEqual(
            await db.get_sent_news_stats("-1001"),
            {"count": 0, "last_sent_at": None},
        )

        await db.mark_links_sent("-1001", ["https://example.com/1", "https://example.com/2"])
        stats = await db.get_sent_news_stats("-1001")
        self.assertEqual(stats["count"], 2)
        self.assertIsNotNone(stats["last_sent_at"])
        self.assertEqual((await db.get_sent_news_stats("-1002"))["count"], 0)


if __name__ == "__main__":
    unittest.main()

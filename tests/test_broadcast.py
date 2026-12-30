import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import broadcast
import storage.db as db


class BroadcastFormattingTestCase(unittest.TestCase):
    def test_editor_markup_is_converted_and_escaped(self) -> None:
        source = (
            "**Жирный** и *курсив* и `код`\n"
            "Ссылка [сайт](https://example.com/?a=1&b=2)\n"
            "> Цитата <b>не тег</b>\n"
            "Обычный <script>alert(1)</script>"
        )
        html_text = broadcast.editor_to_telegram_html(source)

        self.assertIn("<b>Жирный</b>", html_text)
        self.assertIn("<i>курсив</i>", html_text)
        self.assertIn("<code>код</code>", html_text)
        self.assertIn(
            '<a href="https://example.com/?a=1&amp;b=2">сайт</a>', html_text
        )
        self.assertIn("<blockquote>Цитата &lt;b&gt;не тег&lt;/b&gt;</blockquote>", html_text)
        self.assertIn("Обычный &lt;script&gt;alert(1)&lt;/script&gt;", html_text)
        self.assertNotIn("<script>", html_text)

    def test_unsafe_link_stays_plain_text(self) -> None:
        html_text = broadcast.editor_to_telegram_html("[клик](javascript:alert(1))")

        self.assertNotIn("<a ", html_text)
        self.assertIn("[клик](javascript:alert(1))", html_text)

    def test_link_attributes_are_escaped(self) -> None:
        html_text = broadcast.editor_to_telegram_html(
            '[x](https://example.com/?q="><b)'
        )

        self.assertIn("<a href=\"https://example.com/?q=&quot;&gt;&lt;b\">x</a>", html_text)
        self.assertNotIn('href="https://example.com/?q=">', html_text)

    def test_line_endings_are_normalized(self) -> None:
        html_text = broadcast.editor_to_telegram_html("a\r\n> b\rc")

        self.assertEqual(html_text, "a\n<blockquote>b</blockquote>\nc")

    def test_validate_broadcast_text(self) -> None:
        normalized, html_text = broadcast.validate_broadcast_text("  Привет\r\nмир  ")
        self.assertEqual(normalized, "Привет\nмир")
        self.assertEqual(html_text, "Привет\nмир")

        for bad in ("", "   \n ", 123, None, "x" * 4097):
            with self.assertRaises(broadcast.BroadcastValidationError):
                broadcast.validate_broadcast_text(bad)

    def test_validate_accepts_max_length(self) -> None:
        normalized, html_text = broadcast.validate_broadcast_text("x" * 4096)
        self.assertEqual(len(normalized), 4096)
        self.assertEqual(len(html_text), 4096)


class BroadcastRecipientsAndSendTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self._db_path = str(Path(self._tmpdir.name) / "test.db")
        patcher = patch.object(db, "DB_PATH", self._db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        await db.init_db()

        await db.remember_user("10", "alice", "Alice")
        await db.remember_user("20", "bob", "Bob")
        await db.update_preferences("30", max_items_per_push=5)
        await db.add_user_source("40", "Feed", "https://example.com/rss")
        await db.update_preferences("-1001", max_items_per_push=2)
        await db.remember_user("-1001", "", "Group")
        await db.remember_user("not-a-number", "", "Bad")

    async def test_recipient_stats_and_audiences(self) -> None:
        with patch.object(broadcast, "ADMIN_IDS", {"10", "99"}):
            stats = await broadcast.get_recipient_stats()
            all_ids = await broadcast.resolve_recipients("all")
            admin_ids = await broadcast.resolve_recipients("admins")

        self.assertEqual(stats["all"]["count"], 4)
        self.assertEqual(stats["all"]["ids"], ["10", "20", "30", "40"])
        self.assertEqual(stats["admins"], {"count": 2, "ids": ["10", "99"]})
        self.assertEqual(all_ids, ["10", "20", "30", "40"])
        self.assertEqual(admin_ids, ["10", "99"])

    async def test_unknown_audience_is_rejected(self) -> None:
        with self.assertRaises(broadcast.BroadcastValidationError):
            await broadcast.resolve_recipients("groups")

    async def test_send_broadcast_to_all_reports_success_and_failure(self) -> None:
        bot = AsyncMock()
        bot.send_message.side_effect = [None, RuntimeError("blocked"), None, None]

        with patch.object(broadcast, "ADMIN_IDS", {"10"}):
            result = await broadcast.send_broadcast(
                bot, "**Привет** <всем>", "all", delay=0
            )

        self.assertEqual(result["audience"], "all")
        self.assertEqual(result["total"], 4)
        self.assertEqual(result["sent"], 3)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(
            [entry["chat_id"] for entry in result["results"]],
            ["10", "20", "30", "40"],
        )
        self.assertEqual(result["results"][1]["ok"], False)
        self.assertIn("blocked", result["results"][1]["error"])
        self.assertEqual(bot.send_message.await_count, 4)
        first_call = bot.send_message.await_args_list[0]
        self.assertEqual(first_call.kwargs["chat_id"], "10")
        self.assertEqual(first_call.kwargs["text"], "<b>Привет</b> &lt;всем&gt;")
        self.assertEqual(first_call.kwargs["parse_mode"], "HTML")

    async def test_send_broadcast_to_admins_only(self) -> None:
        bot = AsyncMock()

        with patch.object(broadcast, "ADMIN_IDS", {"99"}):
            result = await broadcast.send_broadcast(bot, "Только админам", "admins", delay=0)

        self.assertEqual(result["total"], 1)
        self.assertEqual(result["sent"], 1)
        self.assertEqual(result["failed"], 0)
        bot.send_message.assert_awaited_once_with(
            chat_id="99", text="Только админам", parse_mode="HTML"
        )

    async def test_send_broadcast_without_recipients(self) -> None:
        bot = AsyncMock()
        await db.update_preferences("100", max_items_per_push=1)
        await db.add_user_source("200", "Feed", "https://example.com/rss")
        # Очищаем всех известных пользователей, чтобы проверить нулевую аудиторию.
        conn = await db._connect()
        try:
            await conn.execute("DELETE FROM bot_users")
            await conn.execute("DELETE FROM user_preferences")
            await conn.execute("DELETE FROM user_sources")
            await conn.commit()
        finally:
            await conn.close()

        result = await broadcast.send_broadcast(bot, "Привет", "all", delay=0)
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["sent"], 0)
        bot.send_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()

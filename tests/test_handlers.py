import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import handlers


class FakeMessage:
    def __init__(self, user_id: int = 1, text: str = "") -> None:
        self.from_user = SimpleNamespace(id=user_id)
        self.text = text
        self.answers: list[tuple[str, dict]] = []

    async def answer(self, text: str, **kwargs) -> None:
        self.answers.append((text, kwargs))


class HandlersTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_top_command_sends_top_news(self) -> None:
        message = FakeMessage(text="/top")
        with patch.object(handlers, "get_top_news", AsyncMock(return_value=['1. <a href="https://e.com">X</a>'])):
            await handlers.top_news_command(message)

        self.assertEqual(len(message.answers), 1)
        text, kwargs = message.answers[0]
        self.assertIn("Главные новости", text)
        self.assertIn("https://e.com", text)
        self.assertEqual(kwargs["parse_mode"], "HTML")

    async def test_unknown_message_gets_single_fallback_reply(self) -> None:
        message = FakeMessage(text="непонятный текст")
        await handlers.handle_custom_source(message)

        self.assertEqual(len(message.answers), 1)
        self.assertIn("Не понимаю команду", message.answers[0][0])

    async def test_valid_source_url_sends_single_confirmation(self) -> None:
        message = FakeMessage(text="https://example.com/rss")
        state = AsyncMock()
        state.get_data.return_value = {"source_name": "My Feed"}

        with patch.object(handlers, "add_user_source", AsyncMock(return_value="✅ Источник добавлен")), \
             patch.object(handlers, "sources_menu", AsyncMock(return_value="menu")):
            await handlers.handle_source_url_input(message, state)

        state.clear.assert_awaited_once()
        self.assertEqual(len(message.answers), 1)
        self.assertEqual(message.answers[0][0], "✅ Источник добавлен")

    async def test_invalid_source_url_gets_hint(self) -> None:
        message = FakeMessage(text="not a url")
        await handlers.handle_invalid_source_url(message)

        self.assertEqual(len(message.answers), 1)
        self.assertIn("Некорректная ссылка", message.answers[0][0])


class FakeCallback:
    def __init__(self, user_id: int, data: str, message: FakeMessage) -> None:
        self.from_user = SimpleNamespace(id=user_id)
        self.data = data
        self.message = message
        self.answer = AsyncMock()


def _status_sample() -> dict:
    return {
        "started_at": "2026-01-01T00:00:00+00:00",
        "uptime_seconds": 10,
        "uptime_human": "0ч 0м 10с",
        "bot_username": "newshiverubot",
        "lock_path": "lock",
        "db_path": "test.db",
        "db_size_bytes": 1024,
        "log_file": "bot.log",
        "log_size_bytes": 2048,
        "user_sources_count": 1,
        "user_preferences_count": 2,
        "bot_groups_count": 3,
        "news_sessions_count": 4,
        "python_version": "3.14.0",
        "platform": "win32",
    }


class DebugHandlersTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_debug_command_allowed_for_admin(self) -> None:
        message = FakeMessage(user_id=42, text="/debug")
        with patch.object(handlers, "ADMIN_IDS", {"42"}), \
             patch.object(handlers, "collect_status", AsyncMock(return_value=_status_sample())):
            await handlers.debug_command(message)

        self.assertEqual(len(message.answers), 1)
        text, kwargs = message.answers[0]
        self.assertIn("Статус NewsHive", text)
        self.assertIn("reply_markup", kwargs)

    async def test_debug_command_denied_for_non_admin(self) -> None:
        message = FakeMessage(user_id=43, text="/debug")
        with patch.object(handlers, "ADMIN_IDS", {"42"}), \
             patch.object(handlers, "collect_status", AsyncMock()) as collect_mock:
            await handlers.debug_command(message)

        collect_mock.assert_not_awaited()
        self.assertEqual(len(message.answers), 1)
        self.assertIn("только администратору", message.answers[0][0])

    async def test_debug_callback_status_edits_message(self) -> None:
        message = FakeMessage(user_id=42)
        message.edit_text = AsyncMock()
        callback = FakeCallback(user_id=42, data="debug:status", message=message)

        with patch.object(handlers, "ADMIN_IDS", {"42"}), \
             patch.object(handlers, "collect_status", AsyncMock(return_value=_status_sample())):
            await handlers.handle_debug_callback(callback)

        message.edit_text.assert_awaited_once()
        callback.answer.assert_awaited_once_with("Обновлено")

    async def test_debug_callback_rss_sends_results(self) -> None:
        message = FakeMessage(user_id=42)
        callback = FakeCallback(user_id=42, data="debug:rss", message=message)
        results = [
            {
                "name": "Feed",
                "url": "https://example.com/rss",
                "group": "standard",
                "owner": None,
                "ok": True,
                "http_status": 200,
                "items": 5,
                "latency_ms": 100,
                "error": None,
                "first_title": "Title",
            }
        ]

        with patch.object(handlers, "ADMIN_IDS", {"42"}), \
             patch.object(handlers, "check_rss_sources", AsyncMock(return_value=results)):
            await handlers.handle_debug_callback(callback)

        callback.answer.assert_awaited_once_with("Проверяю RSS-источники…")
        self.assertEqual(len(message.answers), 1)
        self.assertIn("Проверка RSS", message.answers[0][0])
        self.assertIn("Feed", message.answers[0][0])

    async def test_debug_callback_denied_for_non_admin(self) -> None:
        message = FakeMessage(user_id=43)
        callback = FakeCallback(user_id=43, data="debug:logs", message=message)

        with patch.object(handlers, "ADMIN_IDS", {"42"}):
            await handlers.handle_debug_callback(callback)

        callback.answer.assert_awaited_once_with(
            "⛔ Доступ только для администратора", show_alert=True
        )
        self.assertEqual(message.answers, [])


if __name__ == "__main__":
    unittest.main()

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


class UserTrackingMiddlewareTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_private_user_is_remembered(self) -> None:
        middleware = handlers.UserTrackingMiddleware()
        handler = AsyncMock(return_value="handled")
        event = SimpleNamespace(chat=SimpleNamespace(type="private"))
        data = {
            "event_from_user": SimpleNamespace(
                id=55, is_bot=False, username="tester", full_name="Test User"
            )
        }

        with patch.object(handlers, "remember_user", AsyncMock()) as remember_mock:
            result = await middleware(handler, event, data)

        self.assertEqual(result, "handled")
        remember_mock.assert_awaited_once_with("55", "tester", "Test User")
        handler.assert_awaited_once_with(event, data)

    async def test_group_and_bot_events_are_not_remembered(self) -> None:
        middleware = handlers.UserTrackingMiddleware()
        handler = AsyncMock(return_value="ok")
        bot_data = {
            "event_from_user": SimpleNamespace(id=56, is_bot=True, username="bot", full_name="Bot")
        }
        group_data = {
            "event_from_user": SimpleNamespace(id=57, is_bot=False, username="u", full_name="U")
        }

        with patch.object(handlers, "remember_user", AsyncMock()) as remember_mock:
            await middleware(handler, SimpleNamespace(chat=SimpleNamespace(type="private")), bot_data)
            await middleware(handler, SimpleNamespace(chat=SimpleNamespace(type="supergroup")), group_data)

        remember_mock.assert_not_awaited()


class HandlersTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_top_command_sends_top_news(self) -> None:
        message = FakeMessage(text="/top")
        items = [
            {
                "title": "Первый <заголовок>",
                "link": "https://e.com/1?a=1&b=2",
                "source": "Lenta.ru",
                "summary": "ignored",
                "published": None,
            },
            {
                "title": "Второй",
                "link": "https://e.com/2",
                "source": "BBC",
                "summary": "",
                "published": None,
            },
        ]
        with patch.object(handlers, "get_top_news", AsyncMock(return_value=items)):
            await handlers.top_news_command(message)

        self.assertEqual(len(message.answers), 1)
        text, kwargs = message.answers[0]
        self.assertIn("Главные новости", text)
        self.assertIn("<b>Lenta.ru</b>", text)
        self.assertIn("<b>BBC</b>", text)
        self.assertIn("▪️ ", text)
        self.assertIn('<a href="https://e.com/1?a=1&amp;b=2">Первый &lt;заголовок&gt;</a>', text)
        self.assertNotIn("1. ", text)
        self.assertNotIn("Первый <", text)
        self.assertEqual(kwargs["parse_mode"], "HTML")
        self.assertTrue(kwargs["disable_web_page_preview"])

    async def test_top_command_without_news_reports_empty(self) -> None:
        message = FakeMessage(text="/top")
        with patch.object(handlers, "get_top_news", AsyncMock(return_value=[])):
            await handlers.top_news_command(message)

        self.assertEqual(len(message.answers), 1)
        self.assertIn("Нет свежих главных новостей", message.answers[0][0])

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

    async def test_news_batch_groups_by_source_and_paginates(self) -> None:
        handlers.news_sessions.clear()
        message = FakeMessage(user_id=7)
        items = [
            {
                "title": f"Новость {i}",
                "link": f"https://e.com/{i}",
                "source": "Lenta.ru" if i % 2 else "BBC",
                "summary": f"Описание {i}",
                "published": None,
            }
            for i in range(1, 6)
        ]

        await handlers._send_news_batch(message, "7", items, "📰 Lenta.ru", "source")

        self.assertEqual(len(message.answers), 1)
        text, kwargs = message.answers[0]
        self.assertIn("<b>Lenta.ru</b>", text)
        self.assertIn("<b>BBC</b>", text)
        self.assertEqual(text.count("▪️ "), 4)
        self.assertNotIn("Новость 5", text)
        self.assertNotIn("1. ", text)
        self.assertTrue(kwargs["disable_web_page_preview"])
        self.assertEqual(kwargs["parse_mode"], "HTML")
        labels = [button.text for row in kwargs["reply_markup"].inline_keyboard for button in row]
        self.assertEqual(labels, ["Ещё", "Сменить источник", "Скрыть"])

        session_id = next(iter(handlers.news_sessions))
        edit_message = FakeMessage(user_id=7)
        edit_message.edit_text = AsyncMock()
        callback = FakeCallback(user_id=7, data=f"news:more:{session_id}:1", message=edit_message)
        await handlers.handle_news_pagination(callback)

        edit_message.edit_text.assert_awaited_once()
        edit_text = edit_message.edit_text.await_args.args[0]
        edit_kwargs = edit_message.edit_text.await_args.kwargs
        self.assertIn("Новость 5", edit_text)
        self.assertIn("▪️ ", edit_text)
        self.assertTrue(edit_kwargs["disable_web_page_preview"])
        page_labels = [
            button.text for row in edit_kwargs["reply_markup"].inline_keyboard for button in row
        ]
        self.assertEqual(page_labels, ["Сменить источник", "Скрыть"])
        callback.answer.assert_awaited_once_with()
        handlers.news_sessions.clear()

    async def test_feed_settings_toggle_auto_delivery(self) -> None:
        current = {
            "delivery_mode": "stream",
            "max_items_per_push": 3,
            "only_top_news": True,
            "quiet_hours": {"start": 23, "end": 7},
            "auto_delivery_enabled": False,
        }
        updated = {**current, "auto_delivery_enabled": True}
        callback = FakeCallback(user_id=7, data="prefs:toggle_auto", message=SimpleNamespace(
            chat=SimpleNamespace(id=7),
            edit_reply_markup=AsyncMock(),
        ))

        with patch.object(handlers, "get_preferences", AsyncMock(side_effect=[current, updated])), \
             patch.object(handlers, "update_preferences", AsyncMock(return_value=updated)) as update_mock, \
             patch.object(handlers, "feed_settings_menu", return_value="menu"):
            await handlers.handle_feed_preferences(callback)

        update_mock.assert_awaited_once_with("7", auto_delivery_enabled=True)
        callback.message.edit_reply_markup.assert_awaited_once_with(reply_markup="menu")
        callback.answer.assert_awaited_once_with("Сохранено")

    async def test_feed_settings_menu_shows_auto_toggle(self) -> None:
        prefs = {
            "delivery_mode": "stream",
            "max_items_per_push": 3,
            "only_top_news": True,
            "quiet_hours": {"start": 23, "end": 7},
            "auto_delivery_enabled": False,
        }
        from keyboards import feed_settings_menu

        menu = feed_settings_menu(prefs)
        callbacks = [b.callback_data for row in menu.inline_keyboard for b in row]
        labels = [b.text for row in menu.inline_keyboard for b in row]
        self.assertIn("prefs:toggle_auto", callbacks)
        self.assertIn("Авторассылка в этот чат: Выкл", labels)
        self.assertIn("prefs:cycle_schedule", callbacks)
        self.assertIn("Расписание: Каждый час", labels)

    async def test_feed_settings_cycle_schedule(self) -> None:
        for start, expected in (
            ("hourly", "every_3_hours"),
            ("every_3_hours", "morning_evening"),
            ("morning_evening", "hourly"),
        ):
            with self.subTest(start=start):
                current = {
                    "delivery_mode": "stream",
                    "max_items_per_push": 3,
                    "only_top_news": True,
                    "quiet_hours": {"start": 23, "end": 7},
                    "auto_delivery_enabled": True,
                    "auto_schedule": start,
                }
                updated = {**current, "auto_schedule": expected}
                callback = FakeCallback(
                    user_id=7,
                    data="prefs:cycle_schedule",
                    message=SimpleNamespace(
                        chat=SimpleNamespace(id=7),
                        edit_reply_markup=AsyncMock(),
                    ),
                )

                with patch.object(
                    handlers, "get_preferences", AsyncMock(side_effect=[current, updated])
                ), patch.object(
                    handlers, "update_preferences", AsyncMock(return_value=updated)
                ) as update_mock, patch.object(
                    handlers, "feed_settings_menu", return_value="menu"
                ):
                    await handlers.handle_feed_preferences(callback)

                update_mock.assert_awaited_once_with("7", auto_schedule=expected)
                callback.message.edit_reply_markup.assert_awaited_once_with(
                    reply_markup="menu"
                )
                callback.answer.assert_awaited_once_with("Сохранено")

    async def test_feed_settings_menu_shows_schedule_label(self) -> None:
        from keyboards import feed_settings_menu

        prefs = {
            "delivery_mode": "digest",
            "max_items_per_push": 3,
            "only_top_news": True,
            "quiet_hours": {"start": 23, "end": 7},
            "auto_delivery_enabled": True,
            "auto_schedule": "morning_evening",
        }
        menu = feed_settings_menu(prefs)
        labels = [b.text for row in menu.inline_keyboard for b in row]
        self.assertIn("Расписание: Утром и вечером", labels)

    async def test_hide_auto_news_deletes_message(self) -> None:
        message = FakeMessage(user_id=7)
        message.delete = AsyncMock()
        callback = FakeCallback(user_id=7, data="hide:auto", message=message)

        await handlers.handle_hide_auto_news(callback)

        message.delete.assert_awaited_once_with()
        callback.answer.assert_awaited_once_with("Скрыто")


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
        callbacks = [
            button.callback_data
            for row in kwargs["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertIn("debug:auto", callbacks)
        self.assertIn("debug:rss", callbacks)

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

    async def test_debug_callback_auto_sends_report(self) -> None:
        message = FakeMessage(user_id=42)
        callback = FakeCallback(user_id=42, data="debug:auto", message=message)
        report = {
            "now_msk": "12:00 30.12.2026",
            "groups_count": 1,
            "groups": [
                {
                    "chat_id": "-1001",
                    "delivery_mode": "stream",
                    "max_items_per_push": 3,
                    "only_top_news": True,
                    "quiet_hours": {"start": 23, "end": 7},
                    "quiet_now": False,
                    "sent_links_count": 0,
                    "last_sent_msk": None,
                    "action": "ready",
                    "candidates_count": 3,
                    "already_sent_count": 0,
                    "fresh_count": 3,
                    "would_send_messages": 3,
                    "sample_titles": ["Новость 1"],
                    "error": None,
                }
            ],
        }

        with patch.object(handlers, "ADMIN_IDS", {"42"}), \
             patch.object(handlers, "check_auto_deliveries", AsyncMock(return_value=report)):
            await handlers.handle_debug_callback(callback)

        callback.answer.assert_awaited_once_with("Проверяю авторассылки…")
        self.assertEqual(len(message.answers), 1)
        text, kwargs = message.answers[0]
        self.assertIn("Проверка авторассылок", text)
        self.assertIn("Чат -1001", text)
        self.assertIn("Новость 1", text)
        self.assertEqual(kwargs["parse_mode"], "HTML")
        self.assertTrue(kwargs["disable_web_page_preview"])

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

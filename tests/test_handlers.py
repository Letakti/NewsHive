import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import handlers


class FakeMessage:
    def __init__(self, user_id: int = 1, text: str = "", chat_id: int | None = None) -> None:
        self.from_user = SimpleNamespace(id=user_id)
        self.chat = SimpleNamespace(id=user_id if chat_id is None else chat_id)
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
    async def test_help_command_lists_all_user_commands(self) -> None:
        message = FakeMessage(text="/help")
        await handlers.help(message)

        self.assertEqual(len(message.answers), 1)
        text, kwargs = message.answers[0]
        for token in (
            "/news",
            "/top",
            "/sources",
            "/saved",
            "/follow",
            "/unfollow",
            "/mute",
            "/unmute",
            "/follows",
            "/morning",
            "@newshiverubot",
            "Настройки ленты",
        ):
            self.assertIn(token, text)
        self.assertEqual(kwargs["parse_mode"], "HTML")
        self.assertTrue(kwargs["disable_web_page_preview"])
        self.assertEqual(text.count("<b>"), text.count("</b>"))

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

    async def test_valid_source_url_discovers_feed_and_confirms(self) -> None:
        message = FakeMessage(user_id=7, text="https://example.com")
        state = AsyncMock()
        state.get_data.return_value = {"source_name": "My Feed"}
        found = {
            "url": "https://example.com/rss.xml",
            "title": "Example News",
            "entries": 3,
        }
        with patch.object(
            handlers, "discover_and_validate_feed", AsyncMock(return_value=found)
        ) as discover_mock, patch.object(
            handlers,
            "add_user_source",
            AsyncMock(return_value="✅ Источник My Feed добавлен в вашу коллекцию!"),
        ) as add_mock, patch.object(handlers, "sources_menu", AsyncMock(return_value="menu")):
            await handlers.handle_source_url_input(message, state)

        discover_mock.assert_awaited_once_with("https://example.com")
        add_mock.assert_awaited_once_with("7", "My Feed", "https://example.com/rss.xml")
        state.clear.assert_awaited_once()
        self.assertEqual(len(message.answers), 1)
        text, kwargs = message.answers[0]
        self.assertIn("✅ Источник My Feed добавлен", text)
        self.assertIn("https://example.com/rss.xml", text)
        self.assertIn("Example News", text)
        self.assertEqual(kwargs["reply_markup"], "menu")

    async def test_valid_source_url_duplicate_does_not_claim_success(self) -> None:
        message = FakeMessage(text="https://example.com/rss")
        state = AsyncMock()
        state.get_data.return_value = {"source_name": "My Feed"}
        found = {"url": "https://example.com/rss", "title": "", "entries": 1}
        duplicate = "⚠️ У вас уже есть такой источник!"
        with patch.object(
            handlers, "discover_and_validate_feed", AsyncMock(return_value=found)
        ), patch.object(
            handlers, "add_user_source", AsyncMock(return_value=duplicate)
        ), patch.object(handlers, "sources_menu", AsyncMock(return_value="menu")):
            await handlers.handle_source_url_input(message, state)

        state.clear.assert_awaited_once()
        self.assertEqual(message.answers[0][0], duplicate)

    async def test_source_url_discovery_error_keeps_state(self) -> None:
        message = FakeMessage(text="https://example.com/page")
        state = AsyncMock()
        state.get_data.return_value = {"source_name": "My Feed"}
        error = handlers.FeedDiscoveryError("Не удалось найти RSS-ленту на сайте.")
        with patch.object(
            handlers, "discover_and_validate_feed", AsyncMock(side_effect=error)
        ), patch.object(handlers, "add_user_source", AsyncMock()) as add_mock:
            await handlers.handle_source_url_input(message, state)

        add_mock.assert_not_awaited()
        state.clear.assert_not_awaited()
        self.assertEqual(len(message.answers), 1)
        self.assertIn("Не удалось добавить источник", message.answers[0][0])
        self.assertIn("Не удалось найти RSS-ленту", message.answers[0][0])
        self.assertEqual(message.answers[0][1], {})

    async def test_source_url_unsafe_address_is_rejected(self) -> None:
        message = FakeMessage(text="http://127.0.0.1/rss")
        state = AsyncMock()
        state.get_data.return_value = {"source_name": "Local"}
        error = handlers.UnsafeUrlError("Локальные и внутренние адреса запрещены")
        with patch.object(
            handlers, "discover_and_validate_feed", AsyncMock(side_effect=error)
        ), patch.object(handlers, "add_user_source", AsyncMock()) as add_mock:
            await handlers.handle_source_url_input(message, state)

        add_mock.assert_not_awaited()
        state.clear.assert_not_awaited()
        self.assertIn("Локальные и внутренние адреса запрещены", message.answers[0][0])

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


class KeywordCommandsTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_follow_adds_normalized_word(self) -> None:
        message = FakeMessage(user_id=7, text="/follow  Курс   ДОЛЛАРА ")
        with patch.object(handlers, "add_follow", AsyncMock(return_value=True)) as add_mock:
            await handlers.follow_command(message)

        add_mock.assert_awaited_once_with("7", "курс доллара")
        self.assertEqual(len(message.answers), 1)
        self.assertIn("Подписка на слово «курс доллара» добавлена", message.answers[0][0])

    async def test_follow_duplicate_reports_existing(self) -> None:
        message = FakeMessage(user_id=7, text="/follow выборы")
        with patch.object(handlers, "add_follow", AsyncMock(return_value=False)):
            await handlers.follow_command(message)

        self.assertIn("уже следите", message.answers[0][0])

    async def test_follow_uses_chat_id_for_groups(self) -> None:
        message = FakeMessage(user_id=7, text="/follow выборы", chat_id=-1001)
        with patch.object(handlers, "add_follow", AsyncMock(return_value=True)) as add_mock:
            await handlers.follow_command(message)

        add_mock.assert_awaited_once_with("-1001", "выборы")

    async def test_follow_rejects_empty_and_too_long_word(self) -> None:
        long_message = FakeMessage(
            user_id=7, text="/follow " + "а" * (handlers.KEYWORD_MAX_LEN + 1)
        )
        empty_message = FakeMessage(user_id=7, text="/follow !!!")
        with patch.object(handlers, "add_follow", AsyncMock()) as add_mock:
            await handlers.follow_command(long_message)
            await handlers.follow_command(empty_message)

        add_mock.assert_not_awaited()
        self.assertIn("не длиннее", long_message.answers[0][0])
        self.assertIn("непустым", empty_message.answers[0][0])

    async def test_unfollow_removes_word(self) -> None:
        message = FakeMessage(user_id=7, text="/unfollow Выборы")
        with patch.object(handlers, "remove_follow", AsyncMock(return_value=True)) as remove_mock:
            await handlers.unfollow_command(message)

        remove_mock.assert_awaited_once_with("7", "выборы")
        self.assertIn("Подписка на слово «выборы» удалена", message.answers[0][0])

    async def test_unfollow_missing_word(self) -> None:
        message = FakeMessage(user_id=7, text="/unfollow футбол")
        with patch.object(handlers, "remove_follow", AsyncMock(return_value=False)):
            await handlers.unfollow_command(message)

        self.assertIn("Подписки на слово «футбол» нет", message.answers[0][0])

    async def test_mute_and_unmute(self) -> None:
        mute_message = FakeMessage(user_id=7, text="/mute Реклама")
        with patch.object(handlers, "add_mute", AsyncMock(return_value=True)) as add_mock:
            await handlers.mute_command(mute_message)

        add_mock.assert_awaited_once_with("7", "реклама")
        self.assertIn("добавлено в стоп-лист", mute_message.answers[0][0])

        duplicate = FakeMessage(user_id=7, text="/mute реклама")
        with patch.object(handlers, "add_mute", AsyncMock(return_value=False)):
            await handlers.mute_command(duplicate)
        self.assertIn("уже в стоп-листе", duplicate.answers[0][0])

        unmute_message = FakeMessage(user_id=7, text="/unmute Реклама")
        with patch.object(
            handlers, "remove_mute", AsyncMock(return_value=True)
        ) as remove_mock:
            await handlers.unmute_command(unmute_message)
        remove_mock.assert_awaited_once_with("7", "реклама")
        self.assertIn("убрано из стоп-листа", unmute_message.answers[0][0])

        missing = FakeMessage(user_id=7, text="/unmute реклама")
        with patch.object(handlers, "remove_mute", AsyncMock(return_value=False)):
            await handlers.unmute_command(missing)
        self.assertIn("нет в стоп-листе", missing.answers[0][0])

    async def test_follows_command_lists_both_lists(self) -> None:
        message = FakeMessage(user_id=7, text="/follows")
        with patch.object(
            handlers, "get_follows", AsyncMock(return_value=["выборы", "курс доллара"])
        ), patch.object(handlers, "get_mutes", AsyncMock(return_value=["реклама"])):
            await handlers.follows_command(message)

        text = message.answers[0][0]
        self.assertIn("Подписки на слова:", text)
        self.assertIn("• выборы", text)
        self.assertIn("• курс доллара", text)
        self.assertIn("Стоп-слова", text)
        self.assertIn("• реклама", text)

    async def test_keyword_command_without_argument_shows_lists_and_usage(self) -> None:
        message = FakeMessage(user_id=7, text="/follow")
        with patch.object(handlers, "get_follows", AsyncMock(return_value=[])), patch.object(
            handlers, "get_mutes", AsyncMock(return_value=[])
        ):
            await handlers.follow_command(message)

        self.assertEqual(len(message.answers), 2)
        self.assertIn("пока пусто", message.answers[0][0])
        self.assertIn("/follow слово", message.answers[1][0])


def _saved_item(token: str, title: str = "Сохранённая новость") -> dict:
    return {
        "token": token,
        "title": title,
        "link": f"https://example.com/{token}",
        "source": "Lenta.ru",
        "summary": "Описание",
        "published": "2026-12-30T11:35:00+00:00",
        "saved_at": "2026-12-30T12:00:00+00:00",
    }


class SavedNewsHandlersTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_save_button_callback_statuses(self) -> None:
        cases = (
            ("saved", "Сохранено в /saved"),
            ("duplicate", "Уже сохранено"),
            ("missing", "Новость устарела, попробуйте открыть её заново"),
        )
        for status, expected_answer in cases:
            with self.subTest(status=status):
                callback = FakeCallback(
                    user_id=7, data="save:tok123", message=SimpleNamespace()
                )
                with patch.object(
                    handlers, "save_news_from_token", AsyncMock(return_value=status)
                ) as save_mock:
                    await handlers.handle_save_news(callback)

                save_mock.assert_awaited_once_with("7", "tok123")
                callback.answer.assert_awaited_once_with(expected_answer)

    async def test_saved_command_without_items(self) -> None:
        message = FakeMessage(user_id=7, text="/saved")
        with patch.object(handlers, "get_saved_news", AsyncMock(return_value=[])):
            await handlers.saved_command(message)

        self.assertEqual(len(message.answers), 1)
        self.assertIn("Сохранённых новостей пока нет", message.answers[0][0])
        self.assertNotIn("parse_mode", message.answers[0][1])

    async def test_saved_command_lists_items_with_delete_buttons(self) -> None:
        message = FakeMessage(user_id=7, text="/saved")
        items = [
            _saved_item("tok1", "Первая новость"),
            _saved_item("tok2", "Вторая новость"),
        ]
        with patch.object(handlers, "get_saved_news", AsyncMock(return_value=items)) as get_mock:
            await handlers.saved_command(message)

        get_mock.assert_awaited_once_with("7")
        self.assertEqual(len(message.answers), 1)
        text, kwargs = message.answers[0]
        self.assertIn("Сохранённые новости", text)
        self.assertIn("Первая новость", text)
        self.assertIn("Вторая новость", text)
        self.assertEqual(kwargs["parse_mode"], "HTML")
        self.assertTrue(kwargs["disable_web_page_preview"])
        keyboard = kwargs["reply_markup"]
        buttons = [row[0] for row in keyboard.inline_keyboard]
        self.assertEqual(
            [button.callback_data for button in buttons],
            ["saved:del:tok1", "saved:del:tok2"],
        )
        self.assertEqual(buttons[0].text, "Удалить: Первая новость")

    async def test_saved_delete_updates_message(self) -> None:
        callback = FakeCallback(
            user_id=7,
            data="saved:del:tok1",
            message=SimpleNamespace(edit_text=AsyncMock()),
        )
        remaining = [_saved_item("tok2", "Вторая новость")]
        with patch.object(
            handlers, "remove_saved_news", AsyncMock(return_value=True)
        ) as remove_mock, patch.object(
            handlers, "get_saved_news", AsyncMock(return_value=remaining)
        ):
            await handlers.handle_saved_delete(callback)

        remove_mock.assert_awaited_once_with("7", "tok1")
        edit_kwargs = callback.message.edit_text.await_args.kwargs
        self.assertIn("Вторая новость", callback.message.edit_text.await_args.args[0])
        self.assertEqual(edit_kwargs["parse_mode"], "HTML")
        keyboard = edit_kwargs["reply_markup"]
        self.assertEqual(
            keyboard.inline_keyboard[0][0].callback_data, "saved:del:tok2"
        )
        callback.answer.assert_awaited_once_with("Удалено")

    async def test_saved_delete_last_item_shows_empty_state(self) -> None:
        callback = FakeCallback(
            user_id=7,
            data="saved:del:tok1",
            message=SimpleNamespace(edit_text=AsyncMock()),
        )
        with patch.object(
            handlers, "remove_saved_news", AsyncMock(return_value=True)
        ), patch.object(handlers, "get_saved_news", AsyncMock(return_value=[])):
            await handlers.handle_saved_delete(callback)

        callback.message.edit_text.assert_awaited_once_with(
            "💾 Сохранённых новостей пока нет.", reply_markup=None
        )
        callback.answer.assert_awaited_once_with("Удалено")

    async def test_saved_delete_missing_item(self) -> None:
        callback = FakeCallback(
            user_id=7,
            data="saved:del:tok1",
            message=SimpleNamespace(edit_text=AsyncMock()),
        )
        with patch.object(handlers, "remove_saved_news", AsyncMock(return_value=False)):
            await handlers.handle_saved_delete(callback)

        callback.message.edit_text.assert_not_awaited()
        callback.answer.assert_awaited_once_with("Новость уже удалена")

    async def test_stream_keyboard_has_save_button_only_with_token(self) -> None:
        from keyboards import stream_news_keyboard

        without_token = stream_news_keyboard("https://example.com/1")
        self.assertEqual(
            [button.text for button in without_token.inline_keyboard[0]],
            ["Читать", "Скрыть"],
        )
        with_token = stream_news_keyboard("https://example.com/1", save_token="abc")
        buttons = with_token.inline_keyboard[0]
        self.assertEqual([button.text for button in buttons], ["Читать", "Сохранить", "Скрыть"])
        self.assertEqual(buttons[1].callback_data, "save:abc")


def _morning_settings(**overrides) -> dict:
    data = {
        "enabled": False,
        "city": None,
        "weather_enabled": False,
        "currency_enabled": False,
        "last_morning_date": None,
    }
    data.update(overrides)
    return data


class FakeEditMessage:
    def __init__(self, chat_id: int = 7, chat_type: str = "private") -> None:
        self.chat = SimpleNamespace(id=chat_id, type=chat_type)
        self.edit_text = AsyncMock()
        self.answer = AsyncMock()


class MorningHandlersTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_morning_command_in_private_chat_shows_settings(self) -> None:
        message = FakeMessage(user_id=7, text="/morning")
        settings = _morning_settings(city="Москва")
        with patch.object(
            handlers, "get_morning_settings", AsyncMock(return_value=settings)
        ) as get_mock:
            await handlers.morning_command(message)

        get_mock.assert_awaited_once_with("7")
        self.assertEqual(len(message.answers), 1)
        text, kwargs = message.answers[0]
        self.assertIn("Утренняя сводка", text)
        self.assertEqual(kwargs["parse_mode"], "HTML")
        callbacks = [
            button.callback_data
            for row in kwargs["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertEqual(
            callbacks,
            [
                "morning:toggle",
                "morning:toggle_weather",
                "morning:toggle_currency",
                "morning:city",
            ],
        )

    async def test_morning_command_in_group_is_rejected(self) -> None:
        message = FakeMessage(user_id=7, text="/morning", chat_id=-1001)
        with patch.object(handlers, "get_morning_settings", AsyncMock()) as get_mock:
            await handlers.morning_command(message)

        get_mock.assert_not_awaited()
        self.assertEqual(len(message.answers), 1)
        self.assertIn("личном чате", message.answers[0][0])

    async def test_morning_menu_button_opens_settings(self) -> None:
        message = FakeMessage(user_id=7, text="☀️ Утренняя сводка")
        with patch.object(
            handlers, "get_morning_settings", AsyncMock(return_value=_morning_settings())
        ):
            await handlers.handle_morning_button(message)
        self.assertEqual(len(message.answers), 1)
        self.assertIn("Утренняя сводка", message.answers[0][0])

    async def _run_callback(self, data: str, settings: dict, *, chat_type="private"):
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=7),
            data=data,
            message=FakeEditMessage(chat_id=7 if chat_type == "private" else -1001, chat_type=chat_type),
            answer=AsyncMock(),
        )
        state = AsyncMock()
        with patch.object(
            handlers, "get_morning_settings", AsyncMock(return_value=settings)
        ), patch.object(
            handlers, "update_morning_settings", AsyncMock(return_value=settings)
        ) as update_mock:
            await handlers.handle_morning_callback(callback, state)
        return callback, state, update_mock

    async def test_morning_callback_toggles_flag(self) -> None:
        callback, _, update_mock = await self._run_callback(
            "morning:toggle", _morning_settings(enabled=False)
        )
        update_mock.assert_awaited_once_with("7", enabled=True)
        callback.message.edit_text.assert_awaited_once()
        self.assertEqual(callback.answer.await_args.args, ("Сохранено",))

    async def test_morning_callback_weather_requires_city(self) -> None:
        callback, _, update_mock = await self._run_callback(
            "morning:toggle_weather", _morning_settings(city=None)
        )
        update_mock.assert_not_awaited()
        callback.message.edit_text.assert_not_awaited()
        self.assertEqual(callback.answer.await_args.kwargs["show_alert"], True)
        self.assertIn("Сначала выберите город", callback.answer.await_args.args[0])

    async def test_morning_callback_weather_with_city(self) -> None:
        _, _, update_mock = await self._run_callback(
            "morning:toggle_weather", _morning_settings(city="Москва", weather_enabled=False)
        )
        update_mock.assert_awaited_once_with("7", weather_enabled=True)

    async def test_morning_callback_currency(self) -> None:
        _, _, update_mock = await self._run_callback(
            "morning:toggle_currency", _morning_settings(currency_enabled=False)
        )
        update_mock.assert_awaited_once_with("7", currency_enabled=True)

    async def test_morning_callback_city_asks_for_input(self) -> None:
        callback, state, update_mock = await self._run_callback(
            "morning:city", _morning_settings()
        )
        state.set_state.assert_awaited_once_with(handlers.MorningForm.waiting_for_city)
        callback.message.answer.assert_awaited_once()
        self.assertIn("Введите название города", callback.message.answer.await_args.args[0])
        self.assertEqual(callback.answer.await_args.args, ())
        update_mock.assert_not_awaited()

    async def test_morning_callback_in_group_is_rejected(self) -> None:
        callback, state, update_mock = await self._run_callback(
            "morning:toggle", _morning_settings(), chat_type="supergroup"
        )
        update_mock.assert_not_awaited()
        state.set_state.assert_not_awaited()
        self.assertIn("только в личном чате", callback.answer.await_args.args[0])

    async def test_morning_city_input_saves_resolved_city(self) -> None:
        message = FakeMessage(user_id=7, text="  Казань ")
        state = AsyncMock()
        location = {"label": "Казань, Россия", "latitude": 55.79, "longitude": 49.12}
        updated = _morning_settings(city="Казань, Россия")
        with patch.object(
            handlers, "resolve_city", AsyncMock(return_value=location)
        ) as resolve_mock, patch.object(
            handlers, "update_morning_settings", AsyncMock(return_value=updated)
        ) as update_mock:
            await handlers.handle_morning_city_input(message, state)

        resolve_mock.assert_awaited_once_with("Казань")
        update_mock.assert_awaited_once_with("7", city="Казань, Россия")
        state.clear.assert_awaited_once()
        self.assertEqual(len(message.answers), 1)
        text, kwargs = message.answers[0]
        self.assertIn("Город сохранён", text)
        self.assertIn("Казань, Россия", text)
        self.assertEqual(kwargs["parse_mode"], "HTML")

    async def test_morning_city_input_not_found_keeps_state(self) -> None:
        message = FakeMessage(user_id=7, text="Атлантида-12345")
        state = AsyncMock()
        with patch.object(
            handlers, "resolve_city", AsyncMock(return_value=None)
        ), patch.object(handlers, "update_morning_settings", AsyncMock()) as update_mock:
            await handlers.handle_morning_city_input(message, state)

        update_mock.assert_not_awaited()
        state.clear.assert_not_awaited()
        self.assertIn("Не удалось найти город", message.answers[0][0])

    async def test_morning_city_input_back_or_slash_cancels(self) -> None:
        for text in ("🔙 Назад", "/cancel"):
            with self.subTest(text=text):
                message = FakeMessage(user_id=7, text=text)
                state = AsyncMock()
                with patch.object(handlers, "resolve_city", AsyncMock()) as resolve_mock:
                    await handlers.handle_morning_city_input(message, state)
                resolve_mock.assert_not_awaited()
                state.clear.assert_awaited_once()
                self.assertEqual(len(message.answers), 1)
                self.assertIn("reply_markup", message.answers[0][1])

    async def test_morning_keyboard_and_main_menu_include_entry(self) -> None:
        from keyboards import main_menu, morning_settings_menu

        labels = [
            button.text for row in main_menu().keyboard for button in row
        ]
        self.assertIn("☀️ Утренняя сводка", labels)
        markup = morning_settings_menu(
            {"enabled": True, "city": "Очень длинное название города " * 3,
             "weather_enabled": False, "currency_enabled": True}
        )
        buttons = [button for row in markup.inline_keyboard for button in row]
        self.assertEqual(buttons[0].text, "Утренняя сводка: Вкл")
        self.assertEqual(buttons[1].text, "Погода: Выкл")
        self.assertEqual(buttons[2].text, "Курсы валют: Вкл")
        self.assertEqual(buttons[3].callback_data, "morning:city")
        self.assertTrue(buttons[3].text.endswith("…"))
        self.assertLessEqual(len(buttons[3].text), len("Город: ") + 25)
        self.assertTrue(
            all(len(button.callback_data.encode("utf-8")) <= 64 for button in buttons)
        )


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

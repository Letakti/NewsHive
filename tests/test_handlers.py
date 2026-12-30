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


if __name__ == "__main__":
    unittest.main()

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import morning
import parser as parser_module


def _msk(hour: int, minute: int = 0, day: int = 30) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=parser_module.MSK_TZ)


def _news(index: int, published=None, source: str = "Lenta.ru") -> dict:
    return {
        "title": f"Новость {index}",
        "link": f"https://example.com/news/{index}",
        "source": source,
        "summary": f"Описание {index}",
        "published": published,
    }


def _settings(**overrides) -> dict:
    data = {
        "enabled": True,
        "city": "Москва",
        "weather_enabled": False,
        "currency_enabled": False,
        "last_morning_date": None,
    }
    data.update(overrides)
    return data


class FakeResponse:
    def __init__(self, payload, status: int = 200) -> None:
        self.payload = payload
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self, content_type=None):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class FakeSession:
    payload = {}
    calls: list = []

    def __init__(self, timeout=None) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, params=None, headers=None):
        FakeSession.calls.append((url, params, headers))
        return FakeResponse(FakeSession.payload.get(url))


class ParsingMorningSourcesTests(unittest.TestCase):
    def test_parse_geocoding(self) -> None:
        parsed = morning.parse_geocoding(
            {
                "results": [
                    {
                        "name": "Москва",
                        "country": "Россия",
                        "latitude": 55.75,
                        "longitude": 37.61,
                    }
                ]
            }
        )
        self.assertEqual(parsed["label"], "Москва, Россия")
        self.assertEqual(parsed["latitude"], 55.75)
        self.assertIsNone(morning.parse_geocoding({"results": []}))
        self.assertIsNone(morning.parse_geocoding(None))
        self.assertIsNone(morning.parse_geocoding({"results": [{"name": "X"}]}))

        same_country = morning.parse_geocoding(
            {"results": [{"name": "Москва", "country": "москва", "latitude": 1, "longitude": 2}]}
        )
        self.assertEqual(same_country["label"], "Москва")

    def test_parse_weather(self) -> None:
        parsed = morning.parse_weather(
            {
                "current": {
                    "temperature_2m": -3.4,
                    "apparent_temperature": -7.1,
                    "weather_code": 71,
                    "wind_speed_10m": 4.6,
                },
                "daily": {"temperature_2m_max": [1], "temperature_2m_min": [-6]},
            }
        )
        self.assertEqual(parsed["description"], "Небольшой снег")
        self.assertEqual(parsed["temperature"], -3.4)
        self.assertEqual(parsed["apparent"], -7.1)
        self.assertEqual(parsed["wind_speed"], 4.6)
        self.assertEqual(parsed["temp_max"], 1.0)
        self.assertEqual(parsed["temp_min"], -6.0)
        self.assertIsNone(morning.parse_weather({}))
        self.assertIsNone(morning.parse_weather({"current": {}}))

    def test_weather_description_unknown_code(self) -> None:
        self.assertEqual(morning.weather_description(0), "Ясно")
        self.assertEqual(morning.weather_description("bad"), "Погода")
        self.assertEqual(morning.weather_description(12345), "Погода")

    def test_parse_currency_and_nominal(self) -> None:
        parsed = morning.parse_currency(
            {
                "Date": "2026-12-30T11:30:00+03:00",
                "Valute": {
                    "USD": {"Value": 95.1234, "Previous": 94.5, "Nominal": 1},
                    "EUR": {"Value": 206.5, "Previous": 204.0, "Nominal": 2},
                },
            }
        )
        self.assertEqual(parsed["date"], "2026-12-30T11:30:00+03:00")
        self.assertAlmostEqual(parsed["usd"]["value"], 95.1234)
        self.assertAlmostEqual(parsed["usd"]["previous"], 94.5)
        self.assertAlmostEqual(parsed["eur"]["value"], 103.25)
        self.assertAlmostEqual(parsed["eur"]["previous"], 102.0)
        self.assertIsNone(morning.parse_currency({}))
        self.assertIsNone(morning.parse_currency({"Valute": {"GBP": {"Value": 1}}}))
        self.assertIsNone(morning.parse_currency({"Valute": {"USD": {"Value": "bad"}}}))

    def test_parse_currency_without_previous(self) -> None:
        parsed = morning.parse_currency({"Valute": {"USD": {"Value": 95}}})
        self.assertEqual(parsed["usd"], {"value": 95.0, "previous": None})


class MorningNetworkTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolve_city_uses_free_geocoding_and_validates_query(self) -> None:
        payload = {
            "results": [
                {"name": "Казань", "country": "Россия", "latitude": 55.79, "longitude": 49.12}
            ]
        }
        with patch.object(morning, "_get_json", AsyncMock(return_value=payload)) as get_mock:
            location = await morning.resolve_city("  Казань  ")

        self.assertEqual(location["label"], "Казань, Россия")
        args, kwargs = get_mock.await_args
        self.assertEqual(args[0], morning.GEOCODING_URL)
        self.assertEqual(args[1]["name"], "Казань")
        self.assertEqual(args[1]["count"], 1)
        get_mock.reset_mock()
        self.assertIsNone(await morning.resolve_city(""))
        self.assertIsNone(await morning.resolve_city("x" * 101))
        get_mock.assert_not_awaited()

    async def test_fetch_weather_and_currency_use_free_endpoints(self) -> None:
        weather_payload = {
            "current": {"temperature_2m": 2, "weather_code": 0},
            "daily": {"temperature_2m_max": [4], "temperature_2m_min": [-1]},
        }
        rates_payload = {"Valute": {"USD": {"Value": 95.0, "Previous": 95.5}}}

        async def fake_get(url, params=None):
            if url == morning.FORECAST_URL:
                return weather_payload
            if url == morning.CURRENCY_URL:
                return rates_payload
            return None

        with patch.object(morning, "_get_json", AsyncMock(side_effect=fake_get)) as get_mock:
            weather = await morning.fetch_weather(55.75, 37.61)
            rates = await morning.fetch_currency_rates()

        self.assertEqual(weather["description"], "Ясно")
        self.assertEqual(rates["usd"]["value"], 95.0)
        weather_call = get_mock.await_args_list[0]
        self.assertEqual(weather_call.args[0], morning.FORECAST_URL)
        self.assertEqual(weather_call.args[1]["latitude"], 55.75)
        self.assertIn("current", weather_call.args[1])
        self.assertEqual(get_mock.await_args_list[1].args[0], morning.CURRENCY_URL)

    async def test_get_json_handles_status_and_exceptions(self) -> None:
        FakeSession.calls = []
        FakeSession.payload = {morning.GEOCODING_URL: {"results": []}}
        with patch.object(morning.aiohttp, "ClientSession", FakeSession):
            result = await morning._get_json(morning.GEOCODING_URL, {"name": "Москва"})
        self.assertEqual(result, {"results": []})
        self.assertEqual(FakeSession.calls[0][0], morning.GEOCODING_URL)

        class FailingSession(FakeSession):
            def get(self, url, params=None, headers=None):
                raise OSError("network down")

        with patch.object(morning.aiohttp, "ClientSession", FailingSession):
            self.assertIsNone(await morning._get_json(morning.CURRENCY_URL))

        class StatusSession(FakeSession):
            def get(self, url, params=None, headers=None):
                return FakeResponse({"error": True}, status=503)

        with patch.object(morning.aiohttp, "ClientSession", StatusSession):
            self.assertIsNone(await morning._get_json(morning.FORECAST_URL))


class MorningScheduleTests(unittest.IsolatedAsyncioTestCase):
    def test_is_morning_digest_due(self) -> None:
        self.assertTrue(parser_module.is_morning_digest_due(_settings(), _msk(8, 0)))
        self.assertTrue(parser_module.is_morning_digest_due(_settings(), _msk(11, 59)))
        self.assertFalse(parser_module.is_morning_digest_due(_settings(), _msk(7, 59)))
        self.assertFalse(parser_module.is_morning_digest_due(_settings(), _msk(12, 0)))
        self.assertFalse(parser_module.is_morning_digest_due(_settings(enabled=False), _msk(8)))
        self.assertFalse(
            parser_module.is_morning_digest_due(
                _settings(last_morning_date="2026-12-30"), _msk(8)
            )
        )
        self.assertTrue(
            parser_module.is_morning_digest_due(
                _settings(last_morning_date="2026-12-29"), _msk(8)
            )
        )
        # Наивное время считается московским.
        naive = datetime(2026, 12, 30, 8, 0)
        self.assertTrue(parser_module.is_morning_digest_due(_settings(), naive))
        self.assertEqual(parser_module.current_morning_date(naive), "2026-12-30")

    async def test_overnight_top_news_filters_old_items(self) -> None:
        now = _msk(8)
        fresh_1 = _news(1, now - timedelta(hours=2))
        fresh_2 = _news(2, now - timedelta(hours=11))
        old = _news(3, now - timedelta(hours=13))
        no_date = _news(4, None)
        future = _news(5, now + timedelta(minutes=30))

        with patch.object(
            parser_module,
            "get_auto_news",
            AsyncMock(return_value=[old, fresh_1, no_date, fresh_2, future]),
        ) as auto_mock:
            result = await parser_module.get_overnight_top_news("42", now=now, limit=5)

        self.assertEqual(
            [item["link"] for item in result],
            [fresh_1["link"], fresh_2["link"], future["link"]],
        )
        auto_mock.assert_awaited_once_with("42", only_top_news=True, limit=20)

    async def test_overnight_top_news_falls_back_when_no_dates_match(self) -> None:
        now = _msk(8)
        old = _news(1, now - timedelta(days=2))
        no_date = _news(2, None)
        with patch.object(
            parser_module, "get_auto_news", AsyncMock(return_value=[old, no_date])
        ):
            result = await parser_module.get_overnight_top_news("42", now=now, limit=1)
        self.assertEqual([item["link"] for item in result], [old["link"]])

        with patch.object(parser_module, "get_auto_news", AsyncMock(return_value=[])):
            self.assertEqual(await parser_module.get_overnight_top_news("42", now=now), [])

    async def test_build_morning_digest_with_optional_blocks(self) -> None:
        news_items = [_news(1, _msk(6), "Lenta.ru")]
        weather = {
            "description": "Снег",
            "temperature": -3,
            "apparent": -6,
            "wind_speed": 4,
            "temp_max": 0,
            "temp_min": -7,
        }
        rates = {
            "date": "2026-12-30",
            "usd": {"value": 95.12, "previous": 94.5},
            "eur": {"value": 103.4, "previous": 103.6},
        }
        settings = _settings(weather_enabled=True, currency_enabled=True)
        with patch.object(
            parser_module, "get_overnight_top_news", AsyncMock(return_value=news_items)
        ), patch.object(
            parser_module, "resolve_city",
            AsyncMock(return_value={"latitude": 55.75, "longitude": 37.61, "label": "Москва"}),
        ) as city_mock, patch.object(
            parser_module, "fetch_weather", AsyncMock(return_value=weather)
        ) as weather_mock, patch.object(
            parser_module, "fetch_currency_rates", AsyncMock(return_value=rates)
        ) as rates_mock:
            text = await parser_module.build_morning_digest("42", settings, now=_msk(8))

        self.assertIn("Доброе утро", text)
        self.assertIn("Главное за ночь", text)
        self.assertIn("Новость 1", text)
        self.assertIn("Погода · Москва", text)
        self.assertIn("Снег", text)
        self.assertIn("-3°C", text)
        self.assertIn("USD", text)
        self.assertIn("95,12 ₽", text)
        city_mock.assert_awaited_once_with("Москва")
        weather_mock.assert_awaited_once_with(55.75, 37.61)
        rates_mock.assert_awaited_once()

    async def test_build_morning_digest_skips_disabled_optional_blocks(self) -> None:
        settings = _settings(weather_enabled=False, currency_enabled=False)
        with patch.object(
            parser_module, "get_overnight_top_news", AsyncMock(return_value=[])
        ), patch.object(parser_module, "resolve_city", AsyncMock()) as city_mock, \
             patch.object(parser_module, "fetch_currency_rates", AsyncMock()) as rates_mock:
            text = await parser_module.build_morning_digest("42", settings, now=_msk(8))

        self.assertIn("Новостей за ночь не нашлось", text)
        self.assertNotIn("Погода", text)
        self.assertNotIn("Курсы валют", text)
        city_mock.assert_not_awaited()
        rates_mock.assert_not_awaited()

    async def test_build_morning_digest_survives_source_errors(self) -> None:
        settings = _settings(weather_enabled=True, currency_enabled=True)
        with patch.object(
            parser_module, "get_overnight_top_news", AsyncMock(side_effect=RuntimeError("rss"))
        ), patch.object(
            parser_module, "resolve_city", AsyncMock(side_effect=RuntimeError("geo"))
        ), patch.object(
            parser_module, "fetch_currency_rates", AsyncMock(side_effect=RuntimeError("cbr"))
        ):
            text = await parser_module.build_morning_digest("42", settings, now=_msk(8))

        self.assertIn("Доброе утро", text)
        self.assertIn("Новостей за ночь не нашлось", text)
        self.assertNotIn("Погода", text)
        self.assertNotIn("Курсы валют", text)

    async def test_weather_error_does_not_break_currency_and_news(self) -> None:
        settings = _settings(weather_enabled=True, currency_enabled=True)
        with patch.object(
            parser_module, "get_overnight_top_news", AsyncMock(return_value=[_news(1, _msk(6))])
        ), patch.object(
            parser_module, "resolve_city", AsyncMock(return_value={"latitude": 1, "longitude": 2})
        ), patch.object(
            parser_module, "fetch_weather", AsyncMock(side_effect=RuntimeError("down"))
        ), patch.object(
            parser_module,
            "fetch_currency_rates",
            AsyncMock(return_value={"usd": {"value": 95, "previous": None}}),
        ):
            text = await parser_module.build_morning_digest("42", settings, now=_msk(8))

        self.assertIn("Новость 1", text)
        self.assertNotIn("Погода", text)
        self.assertIn("USD", text)


class DeliverMorningDigestsTests(unittest.IsolatedAsyncioTestCase):
    async def test_sends_once_and_marks_date(self) -> None:
        bot = AsyncMock()
        due = _settings()
        not_due = _settings(enabled=False)
        mark_mock = AsyncMock()
        with patch.object(
            parser_module, "get_morning_digest_chat_ids", AsyncMock(return_value=["42", "43"])
        ), patch.object(
            parser_module,
            "get_morning_settings",
            AsyncMock(side_effect=lambda uid: due if uid == "42" else not_due),
        ), patch.object(
            parser_module, "build_morning_digest", AsyncMock(return_value="<b>Сводка</b>")
        ) as build_mock, patch.object(
            parser_module, "set_morning_date", mark_mock
        ):
            total = await parser_module.deliver_morning_digests(bot, now=_msk(8, 5))

        self.assertEqual(total, 1)
        build_mock.assert_awaited_once()
        bot.send_message.assert_awaited_once_with(
            chat_id="42",
            text="<b>Сводка</b>",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        mark_mock.assert_awaited_once_with("42", "2026-12-30")

    async def test_send_error_does_not_mark_date(self) -> None:
        bot = AsyncMock()
        bot.send_message.side_effect = RuntimeError("telegram down")
        mark_mock = AsyncMock()
        with patch.object(
            parser_module, "get_morning_digest_chat_ids", AsyncMock(return_value=["42"])
        ), patch.object(
            parser_module, "get_morning_settings", AsyncMock(return_value=_settings())
        ), patch.object(
            parser_module, "build_morning_digest", AsyncMock(return_value="<b>Сводка</b>")
        ), patch.object(parser_module, "set_morning_date", mark_mock):
            total = await parser_module.deliver_morning_digests(bot, now=_msk(8))

        self.assertEqual(total, 0)
        mark_mock.assert_not_awaited()

    async def test_build_error_is_logged_and_skipped(self) -> None:
        bot = AsyncMock()
        mark_mock = AsyncMock()
        with patch.object(
            parser_module, "get_morning_digest_chat_ids", AsyncMock(return_value=["42"])
        ), patch.object(
            parser_module, "get_morning_settings", AsyncMock(return_value=_settings())
        ), patch.object(
            parser_module, "build_morning_digest", AsyncMock(side_effect=RuntimeError("boom"))
        ), patch.object(parser_module, "set_morning_date", mark_mock):
            total = await parser_module.deliver_morning_digests(bot, now=_msk(8))

        self.assertEqual(total, 0)
        bot.send_message.assert_not_awaited()
        mark_mock.assert_not_awaited()

    async def test_no_users_or_list_error_returns_zero(self) -> None:
        bot = AsyncMock()
        with patch.object(
            parser_module, "get_morning_digest_chat_ids", AsyncMock(return_value=[])
        ):
            self.assertEqual(await parser_module.deliver_morning_digests(bot), 0)
        with patch.object(
            parser_module,
            "get_morning_digest_chat_ids",
            AsyncMock(side_effect=RuntimeError("db")),
        ):
            self.assertEqual(await parser_module.deliver_morning_digests(bot), 0)


if __name__ == "__main__":
    unittest.main()

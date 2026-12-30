"""Бесплатные источники для утренней сводки: погода (Open-Meteo) и курсы ЦБ РФ.

Все запросы идут без API-ключей и без платных сервисов. Сетевые ошибки не
пробрасываются наружу: сводка просто останется без соответствующего блока.
"""

from __future__ import annotations

import aiohttp

from logger import logger

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
CURRENCY_URL = "https://www.cbr-xml-daily.ru/daily_json.js"

_WEATHER_DESCRIPTIONS = {
    0: "Ясно",
    1: "Преимущественно ясно",
    2: "Переменная облачность",
    3: "Пасмурно",
    45: "Туман",
    48: "Туман с изморозью",
    51: "Слабая морось",
    53: "Морось",
    55: "Сильная морось",
    56: "Ледяная морось",
    57: "Сильная ледяная морось",
    61: "Небольшой дождь",
    63: "Дождь",
    65: "Сильный дождь",
    66: "Ледяной дождь",
    67: "Сильный ледяной дождь",
    71: "Небольшой снег",
    73: "Снег",
    75: "Сильный снег",
    77: "Снежная крупа",
    80: "Небольшие ливни",
    81: "Ливни",
    82: "Сильные ливни",
    85: "Небольшие снегопады",
    86: "Сильные снегопады",
    95: "Гроза",
    96: "Гроза с градом",
    99: "Сильная гроза с градом",
}


def weather_description(code) -> str:
    try:
        number = int(code)
    except (TypeError, ValueError):
        return "Погода"
    return _WEATHER_DESCRIPTIONS.get(number, "Погода")


def _to_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


async def _get_json(url: str, params: dict | None = None) -> dict | None:
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                url, params=params, headers={"User-Agent": "NewsHiveBot/1.0"}
            ) as response:
                if response.status != 200:
                    logger.warning(
                        "Утренняя сводка: %s вернул статус %s", url, response.status
                    )
                    return None
                data = await response.json(content_type=None)
                return data if isinstance(data, dict) else None
    except Exception as exc:  # сеть/JSON — просто опускаем блок сводки
        logger.warning("Утренняя сводка: не удалось получить %s: %s", url, exc)
        return None


def parse_geocoding(data: dict | None) -> dict | None:
    results = (data or {}).get("results") or []
    if not isinstance(results, list) or not results:
        return None
    first = results[0]
    if not isinstance(first, dict):
        return None
    name = str(first.get("name") or "").strip()
    latitude = _to_float(first.get("latitude"))
    longitude = _to_float(first.get("longitude"))
    if not name or latitude is None or longitude is None:
        return None
    country = str(first.get("country") or "").strip()
    label = (
        f"{name}, {country}"
        if country and country.casefold() != name.casefold()
        else name
    )
    return {
        "name": name,
        "country": country,
        "label": label,
        "latitude": latitude,
        "longitude": longitude,
    }


async def resolve_city(query: str) -> dict | None:
    """Ищет город через бесплатное геокодирование Open-Meteo."""
    text = " ".join(str(query or "").split())
    if not text or len(text) > 100:
        return None
    data = await _get_json(
        GEOCODING_URL,
        {
            "name": text,
            "count": 1,
            "language": "ru",
            "format": "json",
        },
    )
    return parse_geocoding(data)


def parse_weather(data: dict | None) -> dict | None:
    payload = data or {}
    current = payload.get("current") if isinstance(payload.get("current"), dict) else {}
    daily = payload.get("daily") if isinstance(payload.get("daily"), dict) else {}

    def _first(values):
        if isinstance(values, list) and values:
            return _to_float(values[0])
        return None

    temperature = _to_float(current.get("temperature_2m"))
    apparent = _to_float(current.get("apparent_temperature"))
    wind_speed = _to_float(current.get("wind_speed_10m"))
    code = current.get("weather_code")
    temp_max = _first(daily.get("temperature_2m_max"))
    temp_min = _first(daily.get("temperature_2m_min"))

    if all(
        value is None
        for value in (temperature, apparent, wind_speed, temp_max, temp_min)
    ):
        return None
    return {
        "temperature": temperature,
        "apparent": apparent,
        "wind_speed": wind_speed,
        "weather_code": code,
        "description": weather_description(code),
        "temp_max": temp_max,
        "temp_min": temp_min,
    }


async def fetch_weather(latitude: float, longitude: float) -> dict | None:
    data = await _get_json(
        FORECAST_URL,
        {
            "latitude": latitude,
            "longitude": longitude,
            "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m",
            "daily": "temperature_2m_max,temperature_2m_min",
            "timezone": "auto",
            "forecast_days": 1,
        },
    )
    return parse_weather(data)


def parse_currency(data: dict | None) -> dict | None:
    payload = data or {}
    valute = payload.get("Valute")
    if not isinstance(valute, dict):
        return None
    parsed: dict = {"date": str(payload.get("Date") or "")}
    for code in ("USD", "EUR"):
        entry = valute.get(code)
        if not isinstance(entry, dict):
            continue
        value = _to_float(entry.get("Value"))
        if value is None:
            continue
        nominal = _to_float(entry.get("Nominal")) or 1.0
        if nominal <= 0:
            nominal = 1.0
        previous = _to_float(entry.get("Previous"))
        parsed[code.lower()] = {
            "value": value / nominal,
            "previous": (previous / nominal) if previous is not None else None,
        }
    if "usd" not in parsed and "eur" not in parsed:
        return None
    return parsed


async def fetch_currency_rates() -> dict | None:
    """Курсы доллара и евро ЦБ РФ из бесплатного JSON-зеркала."""
    data = await _get_json(CURRENCY_URL)
    return parse_currency(data)

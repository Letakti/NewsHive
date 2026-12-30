from aiogram.types import ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton
from urllib.parse import urlparse

from config import NEWS_SOURCES, NEWS_CATEGORIES
from parser import (
    SCHEDULE_LABELS,
    get_custom_user_sources,
    get_user_sources,
)

def main_menu():
    """Главное меню"""
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="📰 Новости по источнику"), KeyboardButton(text="📂 Новости по категории")],
        [KeyboardButton(text="🎲 Рандомные новости"), KeyboardButton(text="📌 Основные новости")],
        [KeyboardButton(text="⚙️ Управление источниками")],
        [KeyboardButton(text="☀️ Утренняя сводка")],
        [KeyboardButton(text="⚙️ Настройки ленты")]
    ], resize_keyboard=True)


def stream_news_keyboard(link: str, save_token: str | None = None) -> InlineKeyboardMarkup:
    """Кнопки для сообщения в режиме потока: «Читать», «Сохранить» и «Скрыть»."""
    buttons = []
    if link:
        buttons.append(InlineKeyboardButton(text="Читать", url=link))
    if save_token:
        buttons.append(
            InlineKeyboardButton(text="Сохранить", callback_data=f"save:{save_token}")
        )
    buttons.append(InlineKeyboardButton(text="Скрыть", callback_data="hide:auto"))
    return InlineKeyboardMarkup(inline_keyboard=[buttons])


def inline_news_keyboard(link: str) -> InlineKeyboardMarkup | None:
    """Кнопка «Читать» под сообщением, отправленным через инлайн-режим."""
    value = str(link or "").strip()
    parsed = urlparse(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Читать", url=value)]]
    )


def saved_news_keyboard(items: list[dict]) -> InlineKeyboardMarkup | None:
    """По кнопке удаления на каждую сохранённую новость."""
    rows = []
    for item in items or []:
        token = item.get("token")
        if not token:
            continue
        title = " ".join(str(item.get("title") or "Без названия").split())
        label = f"Удалить: {title[:30]}" + ("…" if len(title) > 30 else "")
        rows.append(
            [InlineKeyboardButton(text=label, callback_data=f"saved:del:{token}")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def feed_settings_menu(preferences: dict):
    delivery_mode = "Поток" if preferences["delivery_mode"] == "stream" else "Дайджест"
    top_only = "Да" if preferences["only_top_news"] else "Нет"
    quiet_hours = preferences["quiet_hours"]
    auto_enabled = "Вкл" if preferences.get("auto_delivery_enabled") else "Выкл"
    schedule = preferences.get("auto_schedule", "hourly")
    schedule_label = SCHEDULE_LABELS.get(schedule, SCHEDULE_LABELS["hourly"])

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"Авторассылка в этот чат: {auto_enabled}", callback_data="prefs:toggle_auto")],
            [InlineKeyboardButton(text=f"Расписание: {schedule_label}", callback_data="prefs:cycle_schedule")],
            [InlineKeyboardButton(text=f"Режим доставки: {delivery_mode}", callback_data="prefs:toggle_delivery")],
            [InlineKeyboardButton(text=f"Макс. новостей: {preferences['max_items_per_push']}", callback_data="prefs:cycle_max")],
            [InlineKeyboardButton(text=f"Только топ-новости: {top_only}", callback_data="prefs:toggle_top")],
            [
                InlineKeyboardButton(text=f"Тихий старт: {quiet_hours['start']:02d}:00", callback_data="prefs:quiet_start"),
                InlineKeyboardButton(text=f"Тихий конец: {quiet_hours['end']:02d}:00", callback_data="prefs:quiet_end"),
            ],
        ]
    )

def morning_settings_menu(settings: dict | None) -> InlineKeyboardMarkup:
    data = settings or {}
    enabled = "Вкл" if data.get("enabled") else "Выкл"
    weather = "Вкл" if data.get("weather_enabled") else "Выкл"
    currency = "Вкл" if data.get("currency_enabled") else "Выкл"
    city = " ".join(str(data.get("city") or "не выбран").split())
    if len(city) > 25:
        city = city[:24].rstrip() + "…"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"Утренняя сводка: {enabled}", callback_data="morning:toggle")],
            [
                InlineKeyboardButton(text=f"Погода: {weather}", callback_data="morning:toggle_weather"),
                InlineKeyboardButton(text=f"Курсы валют: {currency}", callback_data="morning:toggle_currency"),
            ],
            [InlineKeyboardButton(text=f"Город: {city}", callback_data="morning:city")],
        ]
    )


async def sources_menu(user_id: str):
    """Кнопки выбора источников"""
    all_sources = await get_user_sources(user_id)  # Получаем ВСЕ источники
    sources = list(all_sources.keys())       # Названия источников
    buttons = []
    
    # Группируем кнопки по две в ряд
    for i in range(0, len(sources), 2):
        row = sources[i:i+2]
        buttons.append([KeyboardButton(text=source) for source in row])
    
    # Добавляем кнопку "Назад" в отдельный ряд
    buttons.append([KeyboardButton(text="🔙 Назад")])
    
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)

def categories_menu():
    """Кнопки выбора категорий (исключая 'Основные новости')"""
    categories = [cat for cat in NEWS_CATEGORIES.keys() if cat != "📌 Основные новости"]  # Исключаем "Основные новости"
    buttons = []
    
    # Группируем кнопки по две в ряд
    for i in range(0, len(categories), 2):
        row = categories[i:i+2]
        buttons.append([KeyboardButton(text=category) for category in row])
    
    # Добавляем кнопку "Назад" в отдельный ряд
    buttons.append([KeyboardButton(text="🔙 Назад")])
    
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)

def manage_sources_menu():
    """Меню управления источниками"""
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="➕ Добавить источник"), KeyboardButton(text="➖ Удалить источник")],
        [KeyboardButton(text="📋 Мои источники")],
        [KeyboardButton(text="🔙 Назад")]
    ], resize_keyboard=True)

async def user_sources_menu(user_id: str):
    """Меню только пользовательских источников для удаления"""
    user_sources = await get_custom_user_sources(user_id)
    sources = list(user_sources.keys())
    
    buttons = []
    for i in range(0, len(sources), 2):
        row = sources[i:i+2]
        buttons.append([KeyboardButton(text=source) for source in row])
    
    buttons.append([KeyboardButton(text="🔙 Назад")])
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)

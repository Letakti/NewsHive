import asyncio
import calendar
import html
import random
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import aiohttp
import feedparser
from aiogram import Bot
from aiogram.types import LinkPreviewOptions

from clustering import cluster_news, collapse_news_clusters
from config import (
    AUTO_CHECK_INTERVAL,
    MORNING_DIGEST_HOUR,
    NEWS_CATEGORIES,
    NEWS_SOURCES,
)
from formatters import (
    MSK_TZ,
    format_digest_messages,
    format_follow_match,
    format_morning_digest,
    format_stream_news,
    now_msk,
    to_msk,
)
from logger import logger
from morning import fetch_currency_rates, fetch_weather, resolve_city
from storage.db import (
    add_saved_news as db_add_saved_news,
    add_user_follow as db_add_user_follow,
    add_user_mute as db_add_user_mute,
    add_user_source as db_add_user_source,
    get_auto_delivery_chat_ids,
    get_cached_news as db_get_cached_news,
    get_morning_digest_chat_ids,
    get_morning_settings as db_get_morning_settings,
    get_preferences as db_get_preferences,
    get_saved_news as db_get_saved_news,
    get_sent_links,
    get_user_follows as db_get_user_follows,
    get_user_mutes as db_get_user_mutes,
    get_user_sources_for_user,
    load_all_follows as db_load_all_follows,
    mark_links_sent,
    remove_saved_news as db_remove_saved_news,
    remove_user_follow as db_remove_user_follow,
    remove_user_mute as db_remove_user_mute,
    remove_user_source as db_remove_user_source,
    remember_news_item as db_remember_news_item,
    set_auto_slot as db_set_auto_slot,
    set_morning_date as db_set_morning_date,
    update_morning_settings as db_update_morning_settings,
    update_preferences as db_update_preferences,
)

SCHEDULE_HOURLY = "hourly"
SCHEDULE_EVERY_3_HOURS = "every_3_hours"
SCHEDULE_MORNING_EVENING = "morning_evening"
AUTO_SCHEDULES = (SCHEDULE_HOURLY, SCHEDULE_EVERY_3_HOURS, SCHEDULE_MORNING_EVENING)
SCHEDULE_LABELS = {
    SCHEDULE_HOURLY: "Каждый час",
    SCHEDULE_EVERY_3_HOURS: "Каждые 3 часа",
    SCHEDULE_MORNING_EVENING: "Утром и вечером",
}
MORNING_START_HOUR = 7
MORNING_END_HOUR = 12
EVENING_START_HOUR = 18
EVENING_END_HOUR = 23
FOLLOW_MAX_MESSAGES_PER_CHECK = 5
KEYWORD_MAX_LEN = 100
MORNING_DIGEST_WINDOW_HOURS = 4
OVERNIGHT_HOURS = 12
MORNING_NEWS_LIMIT = 5
INLINE_CACHE_TTL_SECONDS = 300
INLINE_CACHE_MAX_USERS = 200
INLINE_RESULTS_LIMIT = 10
_INLINE_CACHE: dict[str, tuple[float, list[dict]]] = {}

DEFAULT_PREFERENCES = {
    "delivery_mode": "stream",
    "max_items_per_push": 3,
    "only_top_news": True,
    "quiet_hours": {"start": 23, "end": 7},
    "auto_delivery_enabled": False,
    "auto_schedule": SCHEDULE_HOURLY,
    "last_auto_slot": None,
}

_MAX_FEED_ITEMS = 5
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _strip_html(raw) -> str:
    if not raw:
        return ""
    text = _SCRIPT_STYLE_RE.sub(" ", str(raw))
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def _entry_published(entry) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        parsed = entry.get(key)
        if parsed:
            try:
                return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
            except (ValueError, OverflowError, TypeError):
                pass
    raw = entry.get("published") or entry.get("updated")
    if raw:
        try:
            dt = parsedate_to_datetime(str(raw))
        except (TypeError, ValueError, IndexError):
            dt = None
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
    return None


async def fetch_feed(url: str, source: str = "") -> list[dict]:
    """Асинхронно получает и парсит RSS-ленту. Возвращает список словарей новостей."""
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as response:
                content = await response.text(errors="replace")
        feed = feedparser.parse(content)

        if feed.get("bozo", 0) != 0 and not feed.entries:
            logger.error(f"Ошибка парсинга {url}: {feed.bozo_exception}")
            return []

        items: list[dict] = []
        for entry in feed.entries[:_MAX_FEED_ITEMS]:
            link = (entry.get("link") or "").strip()
            if not link:
                continue
            items.append(
                {
                    "title": _strip_html(entry.get("title")) or "Без названия",
                    "link": link,
                    "source": source or url,
                    "summary": _strip_html(entry.get("summary") or entry.get("description") or ""),
                    "published": _entry_published(entry),
                }
            )
        return items
    except Exception as e:
        logger.error(f"Ошибка при запросе к {url}: {str(e)}")
        return []


def _normalize_preferences(raw: dict | None) -> dict:
    data = raw or {}
    quiet_hours = data.get("quiet_hours") if isinstance(data.get("quiet_hours"), dict) else {}
    start = quiet_hours.get("start", DEFAULT_PREFERENCES["quiet_hours"]["start"])
    end = quiet_hours.get("end", DEFAULT_PREFERENCES["quiet_hours"]["end"])
    try:
        start = int(start) % 24
        end = int(end) % 24
    except (TypeError, ValueError):
        start = DEFAULT_PREFERENCES["quiet_hours"]["start"]
        end = DEFAULT_PREFERENCES["quiet_hours"]["end"]

    delivery_mode = data.get("delivery_mode")
    if delivery_mode not in {"stream", "digest"}:
        delivery_mode = DEFAULT_PREFERENCES["delivery_mode"]

    max_items = data.get("max_items_per_push", DEFAULT_PREFERENCES["max_items_per_push"])
    try:
        max_items = max(1, min(10, int(max_items)))
    except (TypeError, ValueError):
        max_items = DEFAULT_PREFERENCES["max_items_per_push"]

    auto_schedule = data.get("auto_schedule")
    if auto_schedule not in AUTO_SCHEDULES:
        auto_schedule = DEFAULT_PREFERENCES["auto_schedule"]

    return {
        "delivery_mode": delivery_mode,
        "max_items_per_push": max_items,
        "only_top_news": bool(data.get("only_top_news", DEFAULT_PREFERENCES["only_top_news"])),
        "quiet_hours": {"start": start, "end": end},
        "auto_delivery_enabled": bool(
            data.get("auto_delivery_enabled", DEFAULT_PREFERENCES["auto_delivery_enabled"])
        ),
        "auto_schedule": auto_schedule,
        "last_auto_slot": data.get("last_auto_slot") or None,
    }


async def get_preferences(chat_id: str) -> dict:
    return _normalize_preferences(await db_get_preferences(str(chat_id)))


async def update_preferences(chat_id: str, **updates):
    payload = {}
    if "quiet_hours_start" in updates:
        payload["quiet_hours_start"] = int(updates["quiet_hours_start"]) % 24
    if "quiet_hours_end" in updates:
        payload["quiet_hours_end"] = int(updates["quiet_hours_end"]) % 24
    for key in {
        "delivery_mode",
        "max_items_per_push",
        "only_top_news",
        "auto_delivery_enabled",
        "auto_schedule",
    }:
        if key in updates:
            payload[key] = updates[key]

    updated = await db_update_preferences(str(chat_id), **payload)
    return _normalize_preferences(updated)


def _as_msk(now: datetime | None = None) -> datetime:
    if now is None:
        return now_msk()
    if now.tzinfo is None:
        return now.replace(tzinfo=MSK_TZ)
    return now.astimezone(MSK_TZ)


def current_auto_slot(schedule: str, now: datetime | None = None) -> str | None:
    """Идентификатор текущего окна расписания по МСК; None — сейчас окно не активно."""
    current = _as_msk(now)
    date = current.strftime("%Y-%m-%d")
    if schedule == SCHEDULE_HOURLY:
        return f"hourly:{date}T{current.hour:02d}"
    if schedule == SCHEDULE_EVERY_3_HOURS:
        block = (current.hour // 3) * 3
        return f"3h:{date}T{block:02d}"
    if schedule == SCHEDULE_MORNING_EVENING:
        if MORNING_START_HOUR <= current.hour < MORNING_END_HOUR:
            return f"me:{date}:morning"
        if EVENING_START_HOUR <= current.hour < EVENING_END_HOUR:
            return f"me:{date}:evening"
        return None
    return None


async def mark_auto_slot(chat_id: str, slot: str | None) -> None:
    await db_set_auto_slot(str(chat_id), slot)


async def add_user_source(user_id: str, name: str, url: str):
    """Добавляет источник для конкретного пользователя"""
    if not await db_add_user_source(user_id, name, url):
        return "⚠️ У вас уже есть такой источник!"
    return f"✅ Источник {name} добавлен в вашу коллекцию!"


def _dedupe_news(items: list[dict]) -> list[dict]:
    seen: set[str] = set()
    unique: list[dict] = []
    for item in items:
        link = item.get("link")
        if not link or link in seen:
            continue
        seen.add(link)
        unique.append(item)
    return unique


async def get_random_news(user_id: str) -> list[dict]:
    """Возвращает до 5 случайных новостей со всех источников пользователя."""
    all_sources = await get_user_sources(user_id)

    tasks = [fetch_feed(url, name) for name, url in all_sources.items()]
    results = await asyncio.gather(*tasks)

    all_news = collapse_news_clusters(
        _dedupe_news([news for sublist in results for news in sublist if news])
    )
    return random.sample(all_news, min(5, len(all_news)))


async def get_user_sources(user_id: str):
    """Возвращает все источники пользователя (стандартные + свои)"""
    user_sources = await get_user_sources_for_user(str(user_id))
    return {**NEWS_SOURCES, **user_sources}  # Объединяем словари


async def get_custom_user_sources(user_id: str) -> dict:
    """Возвращает только пользовательские источники (без стандартных)."""
    return await get_user_sources_for_user(str(user_id))


async def get_latest_news(user_id: str, source: str, is_category: bool = False) -> list[dict]:
    """Возвращает новости (список словарей) для источника или категории."""
    if is_category:
        source_names = NEWS_CATEGORIES.get(source, [])
        if not source_names:
            return []

        all_sources = await get_user_sources(user_id)
        targets = [(name, all_sources[name]) for name in source_names if name in all_sources]
        if not targets:
            return []

        tasks = [fetch_feed(url, name) for name, url in targets]
        results = await asyncio.gather(*tasks)
        all_news = collapse_news_clusters(
            _dedupe_news([item for sublist in results for item in sublist])
        )
        return all_news[:5]

    all_sources = await get_user_sources(user_id)
    url = all_sources.get(source)
    if not url:
        return []

    return collapse_news_clusters(await fetch_feed(url, source))


async def get_general_news(limit: int = 5) -> list[dict]:
    tasks = [fetch_feed(url, name) for name, url in NEWS_SOURCES.items()]
    results = await asyncio.gather(*tasks)
    all_news = collapse_news_clusters(
        _dedupe_news([item for sublist in results for item in sublist if item])
    )
    random.shuffle(all_news)
    return all_news[:limit]


def _is_private_chat_id(chat_id) -> bool:
    text = str(chat_id)
    return text.isdigit() and int(text) > 0


async def get_auto_news(
    chat_id: str, *, only_top_news: bool = True, limit: int = 30
) -> list[dict]:
    """Кандидаты авторассылки: свои RSS пользователя (для личных чатов) + стандартные источники."""
    custom_sources: dict[str, str] = {}
    if _is_private_chat_id(chat_id):
        custom_sources = await get_user_sources_for_user(str(chat_id))

    if only_top_news:
        main_sources = NEWS_CATEGORIES.get("📌 Основные новости", [])
        standard_sources = {
            name: NEWS_SOURCES[name] for name in main_sources if name in NEWS_SOURCES
        }
    else:
        standard_sources = dict(NEWS_SOURCES)

    tasks: list = []
    custom_names = list(custom_sources.keys())
    for name in custom_names:
        tasks.append(fetch_feed(custom_sources[name], name))
    standard_names = list(standard_sources.keys())
    for name in standard_names:
        tasks.append(fetch_feed(standard_sources[name], name))

    results = await asyncio.gather(*tasks) if tasks else []
    custom_results = results[: len(custom_names)]
    standard_results = results[len(custom_names):]
    # Свои источники пользователя идут первыми, чтобы не потеряться за стандартной лентой.
    all_news = _dedupe_news(
        [item for sublist in (*custom_results, *standard_results) for item in sublist if item]
    )
    return all_news[:limit]


def clear_inline_cache() -> None:
    """Сбрасывает кэш новостей для инлайн-поиска (используется в тестах и при нужде)."""
    _INLINE_CACHE.clear()


async def _get_inline_candidates(user_id: str) -> list[dict]:
    key = str(user_id)
    now = time.monotonic()
    cached = _INLINE_CACHE.get(key)
    if cached is not None and now - cached[0] < INLINE_CACHE_TTL_SECONDS:
        return list(cached[1])

    candidates = await get_auto_news(key, only_top_news=False, limit=200)
    valid = [
        item
        for item in (candidates or [])
        if isinstance(item, dict) and str(item.get("link") or "").strip()
    ]
    if len(_INLINE_CACHE) >= INLINE_CACHE_MAX_USERS:
        _INLINE_CACHE.clear()
    _INLINE_CACHE[key] = (now, valid)
    return list(valid)


async def search_news_for_user(
    user_id: str, query: str, limit: int = INLINE_RESULTS_LIMIT
) -> list[dict]:
    """Поиск новостей по заголовку и описанию среди источников пользователя.

    Пустой запрос возвращает последние доступные новости. Несколько слов ищутся
    по принципу «все слова встречаются» (без учёта регистра и ё/е).
    """
    try:
        limit = max(1, min(50, int(limit)))
    except (TypeError, ValueError):
        limit = INLINE_RESULTS_LIMIT

    candidates = await _get_inline_candidates(str(user_id))
    tokens = [
        token.strip(".,!?;:\"'«»()[]{}")
        for token in normalize_keyword(query).split()
    ]
    tokens = [token for token in tokens if token]
    if not tokens:
        return candidates[:limit]

    scored: list[tuple[int, int, dict]] = []
    for index, item in enumerate(candidates):
        title_text = normalize_keyword(item.get("title") or "")
        summary_text = normalize_keyword(item.get("summary") or "")
        combined = f"{title_text} {summary_text}"
        if not all(token in combined for token in tokens):
            continue
        score = sum(3 if token in title_text else 1 for token in tokens)
        scored.append((score, index, item))

    scored.sort(key=lambda entry: (-entry[0], entry[1]))
    return [item for _, _, item in scored[:limit]]


def normalize_keyword(value: str) -> str:
    """Ключевое слово/фраза для подписки или стоп-листа: регистр и лишние пробелы не важны."""
    text = _WS_RE.sub(" ", str(value or "").strip()).casefold().replace("ё", "е")
    return text


def _news_search_text(item: dict) -> str:
    return normalize_keyword(f"{item.get('title') or ''} {item.get('summary') or ''}")


def is_muted_news(item: dict, muted_words: list[str]) -> bool:
    text = _news_search_text(item)
    if not text:
        return False
    for word in muted_words or []:
        keyword = normalize_keyword(word)
        if keyword and keyword in text:
            return True
    return False


def filter_muted_news(items: list[dict], muted_words: list[str]) -> list[dict]:
    if not muted_words:
        return list(items)
    return [item for item in items if not is_muted_news(item, muted_words)]


def find_follow_word(item: dict, follows: list[str]) -> str | None:
    text = _news_search_text(item)
    if not text:
        return None
    for word in follows or []:
        keyword = normalize_keyword(word)
        if keyword and keyword in text:
            return word
    return None


async def add_follow(chat_id: str, word: str) -> bool:
    return await db_add_user_follow(str(chat_id), normalize_keyword(word))


async def remove_follow(chat_id: str, word: str) -> bool:
    return await db_remove_user_follow(str(chat_id), normalize_keyword(word))


async def get_follows(chat_id: str) -> list[str]:
    return await db_get_user_follows(str(chat_id))


async def add_mute(chat_id: str, word: str) -> bool:
    return await db_add_user_mute(str(chat_id), normalize_keyword(word))


async def remove_mute(chat_id: str, word: str) -> bool:
    return await db_remove_user_mute(str(chat_id), normalize_keyword(word))


async def get_mutes(chat_id: str) -> list[str]:
    return await db_get_user_mutes(str(chat_id))


async def remember_news_item(item: dict) -> str:
    return await db_remember_news_item(item)


async def save_news_from_token(user_id: str, token: str) -> str:
    """Сохраняет новость из кэша кнопки: saved / duplicate / missing."""
    item = await db_get_cached_news(str(token))
    if not item:
        return "missing"
    saved = await db_add_saved_news(str(user_id), item)
    return "saved" if saved else "duplicate"


async def get_saved_news(user_id: str) -> list[dict]:
    return await db_get_saved_news(str(user_id))


async def remove_saved_news(user_id: str, token: str) -> bool:
    return await db_remove_saved_news(str(user_id), str(token))


async def get_morning_settings(user_id: str) -> dict:
    return await db_get_morning_settings(str(user_id))


async def update_morning_settings(user_id: str, **updates) -> dict:
    return await db_update_morning_settings(str(user_id), **updates)


async def set_morning_date(user_id: str, date_str: str | None) -> None:
    await db_set_morning_date(str(user_id), date_str)


def current_morning_date(now: datetime | None = None) -> str:
    return _as_msk(now).strftime("%Y-%m-%d")


def is_morning_digest_due(settings: dict | None, now: datetime | None = None) -> bool:
    """Пора ли отправлять утреннюю сводку: включена, ещё не отправлена сегодня и сейчас утро."""
    data = settings or {}
    if not data.get("enabled"):
        return False
    current = _as_msk(now)
    if data.get("last_morning_date") == current.strftime("%Y-%m-%d"):
        return False
    end_hour = min(24, MORNING_DIGEST_HOUR + MORNING_DIGEST_WINDOW_HOURS)
    return MORNING_DIGEST_HOUR <= current.hour < end_hour


async def get_overnight_top_news(
    user_id: str, now: datetime | None = None, limit: int = MORNING_NEWS_LIMIT
) -> list[dict]:
    """Главные новости за последние OVERNIGHT_HOURS часов; если дат нет — просто топ."""
    candidates = await get_auto_news(str(user_id), only_top_news=True, limit=20)
    if not candidates:
        return []
    current = _as_msk(now)
    cutoff = current - timedelta(hours=OVERNIGHT_HOURS)
    latest_allowed = current + timedelta(hours=1)
    fresh: list[dict] = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        published = to_msk(item.get("published"))
        if published is not None and cutoff <= published <= latest_allowed:
            fresh.append(item)
    selected = fresh if fresh else [item for item in candidates if isinstance(item, dict)]
    return selected[:limit]


async def _safe_overnight_news(user_id: str, now: datetime | None) -> list[dict]:
    try:
        return await get_overnight_top_news(str(user_id), now=now, limit=MORNING_NEWS_LIMIT)
    except Exception as exc:
        logger.error(f"Утренняя сводка: не удалось получить новости для {user_id}: {exc}")
        return []


async def _safe_weather(city: str) -> dict | None:
    try:
        location = await resolve_city(city)
        if not location:
            return None
        return await fetch_weather(location["latitude"], location["longitude"])
    except Exception as exc:
        logger.warning(f"Утренняя сводка: не удалось получить погоду для «{city}»: {exc}")
        return None


async def _safe_rates() -> dict | None:
    try:
        return await fetch_currency_rates()
    except Exception as exc:
        logger.warning(f"Утренняя сводка: не удалось получить курсы валют: {exc}")
        return None


async def build_morning_digest(
    user_id: str, settings: dict, now: datetime | None = None
) -> str:
    """Собирает текст утренней сводки: новости + включённые пользователем блоки."""
    current = _as_msk(now)
    tasks: list = [_safe_overnight_news(str(user_id), current)]
    with_weather = bool(settings.get("weather_enabled") and settings.get("city"))
    with_currency = bool(settings.get("currency_enabled"))
    if with_weather:
        tasks.append(_safe_weather(str(settings.get("city"))))
    if with_currency:
        tasks.append(_safe_rates())

    results = await asyncio.gather(*tasks)
    index = 0
    news_items = results[index] or []
    index += 1
    weather = None
    if with_weather:
        weather = results[index]
        index += 1
    rates = None
    if with_currency:
        rates = results[index]

    return format_morning_digest(
        news_items,
        city=settings.get("city"),
        weather=weather,
        rates=rates,
        now=current,
    )


async def deliver_morning_digests(bot: Bot, now: datetime | None = None) -> int:
    """Рассылает персональные утренние сводки. Возвращает число отправленных."""
    current = _as_msk(now)
    try:
        user_ids = await get_morning_digest_chat_ids()
    except Exception as exc:
        logger.error(f"Утренняя сводка: не удалось получить список пользователей: {exc}")
        return 0

    sent_total = 0
    for user_id in user_ids:
        try:
            settings = await get_morning_settings(user_id)
            if not is_morning_digest_due(settings, current):
                continue
            text = await build_morning_digest(user_id, settings, now=current)
            await bot.send_message(
                chat_id=user_id,
                text=text,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            await set_morning_date(user_id, current_morning_date(current))
            sent_total += 1
        except Exception as exc:
            logger.error(f"Утренняя сводка: ошибка отправки для {user_id}: {exc}")
    return sent_total


def select_fresh_story_clusters(
    candidates: list[dict],
    sent_links: set[str],
    muted_words: list[str] | None = None,
) -> list[list[dict]]:
    """Склеивает дубли и оставляет только новые сюжеты без стоп-слов.

    Если хотя бы одна ссылка сюжета уже отправлялась, весь сюжет считается
    доставленным. Заголовки без пары возвращаются как отдельные группы из одного элемента.
    """
    fresh: list[list[dict]] = []
    muted = muted_words or []
    for cluster in cluster_news(candidates):
        links = [str(item.get("link") or "") for item in cluster if item.get("link")]
        if not links:
            continue
        if any(link in sent_links for link in links):
            continue
        visible = [item for item in cluster if not is_muted_news(item, muted)]
        if not visible:
            continue
        fresh.append(visible)
    return fresh


def representative_item(cluster: list[dict]) -> dict:
    primary = dict(cluster[0])
    if len(cluster) > 1:
        primary["related"] = cluster[1:]
    else:
        primary.pop("related", None)
    return primary


async def deliver_follow_matches(bot: Bot, now: datetime | None = None) -> int:
    """Рассылает свежие новости, совпавшие с подписками на слова. Возвращает число отправленных."""
    from keyboards import stream_news_keyboard

    follows_by_chat = await db_load_all_follows()
    if not follows_by_chat:
        return 0

    sent_total = 0
    for chat_id, words in follows_by_chat.items():
        try:
            muted_words = await get_mutes(chat_id)
            candidates = await get_auto_news(
                chat_id, only_top_news=False, limit=200
            )
            sent_links = await get_sent_links(chat_id)
            delivered_here = 0
            for cluster in cluster_news(candidates):
                if delivered_here >= FOLLOW_MAX_MESSAGES_PER_CHECK:
                    break
                links = [
                    str(item.get("link") or "")
                    for item in cluster
                    if item.get("link")
                ]
                if not links or any(link in sent_links for link in links):
                    continue
                visible = [
                    item for item in cluster if not is_muted_news(item, muted_words)
                ]
                if not visible:
                    continue
                matched_word = None
                for item in visible:
                    matched_word = find_follow_word(item, words)
                    if matched_word:
                        break
                if not matched_word:
                    continue
                primary = visible[0]
                related = visible[1:]
                save_token = await remember_news_item(primary)
                await bot.send_message(
                    chat_id=chat_id,
                    text=format_follow_match(primary, matched_word, related=related),
                    parse_mode="HTML",
                    link_preview_options=LinkPreviewOptions(is_disabled=False),
                    reply_markup=stream_news_keyboard(primary["link"], save_token=save_token),
                )
                await mark_links_sent(chat_id, links)
                sent_links.update(links)
                delivered_here += 1
                sent_total += 1
        except Exception as e:
            logger.error(f"Ошибка рассылки совпадений для чата {chat_id}: {e}")
    return sent_total


def _is_quiet_time(quiet_hours: dict, now: datetime | None = None) -> bool:
    if now is None:
        current = now_msk()
    elif now.tzinfo is None:
        current = now.replace(tzinfo=MSK_TZ)
    else:
        current = now.astimezone(MSK_TZ)

    hour = current.hour
    start = quiet_hours.get("start", 23)
    end = quiet_hours.get("end", 7)
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


async def send_auto_news(bot: Bot):
    from keyboards import stream_news_keyboard

    while True:
        try:
            current = now_msk()
            chat_ids = await get_auto_delivery_chat_ids()

            # Отправляем новости в каждый чат с явно включенной авторассылкой
            for chat_id in chat_ids:
                try:
                    preferences = await get_preferences(chat_id)
                    if not preferences["auto_delivery_enabled"]:
                        continue
                    slot = current_auto_slot(
                        preferences.get("auto_schedule", SCHEDULE_HOURLY), now=current
                    )
                    if slot is None:
                        continue
                    if preferences.get("last_auto_slot") == slot:
                        continue
                    if _is_quiet_time(preferences["quiet_hours"], now=current):
                        logger.info(f"Авторассылка для {chat_id} пропущена: тихие часы")
                        continue

                    limit = preferences["max_items_per_push"]
                    sent_links = await get_sent_links(chat_id)
                    muted_words = await get_mutes(chat_id)

                    if preferences["only_top_news"]:
                        candidates = await get_auto_news(
                            chat_id, only_top_news=True, limit=limit * 2 + 5
                        )
                    else:
                        candidates = await get_auto_news(
                            chat_id, only_top_news=False, limit=30
                        )

                    fresh_clusters = select_fresh_story_clusters(
                        candidates, sent_links, muted_words
                    )[:limit]
                    if not fresh_clusters:
                        logger.info(f"Авторассылка пропущена для {chat_id}: нет новых новостей")
                        await mark_auto_slot(chat_id, slot)
                        continue

                    if preferences["delivery_mode"] == "digest":
                        digest_items = [
                            representative_item(cluster) for cluster in fresh_clusters
                        ]
                        for text in format_digest_messages(digest_items, "🗞 Дайджест новостей"):
                            await bot.send_message(
                                chat_id=chat_id,
                                text=text,
                                parse_mode="HTML",
                                disable_web_page_preview=True,
                            )
                        all_links = [
                            item["link"]
                            for cluster in fresh_clusters
                            for item in cluster
                            if item.get("link")
                        ]
                        await mark_links_sent(chat_id, all_links)
                    else:
                        for cluster in fresh_clusters:
                            primary = cluster[0]
                            save_token = await remember_news_item(primary)
                            await bot.send_message(
                                chat_id=chat_id,
                                text=format_stream_news(primary, related=cluster[1:]),
                                parse_mode="HTML",
                                link_preview_options=LinkPreviewOptions(is_disabled=False),
                                reply_markup=stream_news_keyboard(
                                    primary["link"], save_token=save_token
                                ),
                            )
                            await mark_links_sent(
                                chat_id,
                                [item["link"] for item in cluster if item.get("link")],
                            )
                    await mark_auto_slot(chat_id, slot)
                except Exception as e:
                    logger.error(f"Ошибка отправки в чат {chat_id}: {e}")

            # Подписки на слова проверяются на каждом цикле, независимо от расписания.
            await deliver_follow_matches(bot, now=current)

            # Утренние сводки — персонально, только для тех, кто их включил.
            await deliver_morning_digests(bot, now=current)

        except Exception as e:
            logger.error(f"Ошибка в автоотправке: {e}")

        # Проверяем расписание каждые AUTO_CHECK_INTERVAL секунд
        await asyncio.sleep(AUTO_CHECK_INTERVAL)


async def remove_user_source(user_id: str, source_name: str):
    """Удаляет источник пользователя"""
    if not await db_remove_user_source(user_id, source_name):
        return "❌ Этот источник нельзя удалить (он стандартный или отсутствует)"
    return f"✅ Источник '{source_name}' удален!"


async def get_top_news(user_id: str, limit: int = 5) -> list[dict]:
    """Собирает главные новости только из категории 'Основные'"""
    main_sources = NEWS_CATEGORIES.get("📌 Основные новости", [])
    targets = [(name, NEWS_SOURCES[name]) for name in main_sources if name in NEWS_SOURCES]
    if not targets:
        return []

    tasks = [fetch_feed(url, name) for name, url in targets]
    results = await asyncio.gather(*tasks)

    all_news = collapse_news_clusters(
        _dedupe_news([news for sublist in results for news in sublist if news])
    )
    return all_news[:limit]

import asyncio
import hashlib
import sqlite3
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlparse

import aiosqlite

from config import (
    DATABASE_URL,
    DB_BUSY_TIMEOUT_MS,
    DB_CONNECT_TIMEOUT_SECONDS,
    DB_POOL_SIZE,
    SQLITE_PATH,
)
from logger import logger


# Миграции применяются по порядку и записываются в schema_migrations.
# Базовые таблицы создаются через CREATE TABLE IF NOT EXISTS, затем накатываются ALTER/новые таблицы.
SCHEMA_MIGRATIONS = (
    (
        1,
        "auto_delivery_in_private_chats",
        (
            "ALTER TABLE user_preferences ADD COLUMN auto_delivery_enabled INTEGER NOT NULL DEFAULT 0",
        ),
    ),
    (
        2,
        "auto_delivery_schedule",
        (
            "ALTER TABLE user_preferences ADD COLUMN auto_schedule TEXT NOT NULL DEFAULT 'hourly'",
            "ALTER TABLE user_preferences ADD COLUMN last_auto_slot TEXT",
        ),
    ),
    (
        3,
        "keyword_follows_and_mutes",
        (
            """
            CREATE TABLE IF NOT EXISTS user_follows (
                user_id TEXT NOT NULL,
                word TEXT NOT NULL,
                created_at TIMESTAMP NOT NULL,
                PRIMARY KEY (user_id, word)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS user_mutes (
                user_id TEXT NOT NULL,
                word TEXT NOT NULL,
                created_at TIMESTAMP NOT NULL,
                PRIMARY KEY (user_id, word)
            )
            """,
        ),
    ),
    (
        4,
        "saved_news",
        (
            """
            CREATE TABLE IF NOT EXISTS news_cache (
                token TEXT PRIMARY KEY,
                title TEXT,
                link TEXT,
                source TEXT,
                summary TEXT,
                published TEXT,
                created_at TIMESTAMP NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS saved_news (
                user_id TEXT NOT NULL,
                token TEXT NOT NULL,
                link TEXT NOT NULL,
                title TEXT,
                source TEXT,
                summary TEXT,
                published TEXT,
                saved_at TIMESTAMP NOT NULL,
                PRIMARY KEY (user_id, link)
            )
            """,
        ),
    ),
    (
        5,
        "morning_digest_settings",
        (
            """
            CREATE TABLE IF NOT EXISTS morning_settings (
                user_id TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                city TEXT,
                weather_enabled INTEGER NOT NULL DEFAULT 0,
                currency_enabled INTEGER NOT NULL DEFAULT 0,
                last_morning_date TEXT,
                updated_at TIMESTAMP
            )
            """,
        ),
    ),
)

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS user_sources (
        user_id TEXT,
        source_name TEXT,
        source_url TEXT,
        created_at TIMESTAMP,
        UNIQUE(user_id, source_name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_preferences (
        user_id TEXT PRIMARY KEY,
        delivery_mode TEXT,
        max_items_per_push INTEGER,
        only_top_news BOOLEAN,
        quiet_start INTEGER,
        quiet_end INTEGER,
        updated_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bot_groups (
        chat_id TEXT PRIMARY KEY,
        added_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sent_news (
        chat_id TEXT NOT NULL,
        link TEXT NOT NULL,
        sent_at TIMESTAMP NOT NULL,
        PRIMARY KEY (chat_id, link)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bot_users (
        user_id TEXT PRIMARY KEY,
        username TEXT,
        full_name TEXT,
        first_seen TIMESTAMP NOT NULL,
        last_seen TIMESTAMP NOT NULL
    )
    """,
)


def _resolve_db_path() -> str:
    if DATABASE_URL:
        if not DATABASE_URL.startswith("sqlite://"):
            raise ValueError("Only sqlite DATABASE_URL is supported, for example sqlite:///newshive.db")
        parsed = urlparse(DATABASE_URL)
        if parsed.scheme != "sqlite":
            raise ValueError("Only sqlite DATABASE_URL is supported, for example sqlite:///newshive.db")
        if not parsed.path:
            return SQLITE_PATH

        decoded_path = unquote(parsed.path)
        if decoded_path.startswith("//"):
            return decoded_path[1:]
        if decoded_path.startswith("/"):
            return decoded_path[1:]
        return decoded_path
    return SQLITE_PATH


DB_PATH = _resolve_db_path()
_DB_SEMAPHORE = asyncio.Semaphore(max(1, DB_POOL_SIZE))


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


async def _connect() -> aiosqlite.Connection:
    conn = await aiosqlite.connect(DB_PATH, timeout=DB_CONNECT_TIMEOUT_SECONDS)
    await conn.execute(f"PRAGMA busy_timeout = {DB_BUSY_TIMEOUT_MS}")
    await conn.execute("PRAGMA synchronous = NORMAL")
    await conn.execute("PRAGMA foreign_keys = ON")
    return conn


async def init_db() -> None:
    async with _DB_SEMAPHORE:
        conn = await _connect()
        try:
            await conn.execute("PRAGMA journal_mode = WAL")
            for statement in SCHEMA_STATEMENTS:
                await conn.execute(statement)
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TIMESTAMP NOT NULL
                )
                """
            )
            rows = await (await conn.execute("SELECT version FROM schema_migrations")).fetchall()
            applied = {int(row[0]) for row in rows}
            for version, name, statements in SCHEMA_MIGRATIONS:
                if version in applied:
                    continue
                for statement in statements:
                    await conn.execute(statement)
                await conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                    (version, name, _utc_now()),
                )
            await conn.commit()
        finally:
            await conn.close()


async def _execute_write(query: str, params: tuple = ()) -> int:
    """Выполняет запись и возвращает rowcount (без использования курсора после закрытия соединения)."""
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                await conn.execute("BEGIN")
                cursor = await conn.execute(query, params)
                rowcount = cursor.rowcount
                await conn.commit()
                return rowcount
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        logger.exception("DB write failed: %s | params=%s", query, params)
        raise exc


def _log_db_error(query: str, params: tuple, exc: sqlite3.Error) -> None:
    logger.exception("DB read failed: %s | params=%s | error=%s", query, params, exc)


async def get_user_sources_for_user(user_id: str) -> dict[str, str]:
    query = "SELECT source_name, source_url FROM user_sources WHERE user_id = ? ORDER BY created_at DESC"
    params = (str(user_id),)
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                rows = await (
                    await conn.execute(
                        "SELECT source_name, source_url FROM user_sources WHERE user_id = ? ORDER BY created_at DESC",
                        params,
                    )
                ).fetchall()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, params, exc)
        return {}
    return {name: url for name, url in rows}


async def get_all_user_sources() -> list[dict]:
    query = "SELECT user_id, source_name, source_url, created_at FROM user_sources ORDER BY user_id, created_at"
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                rows = await (await conn.execute(query)).fetchall()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, (), exc)
        return []
    return [
        {"user_id": user_id, "source_name": name, "source_url": url, "created_at": created_at}
        for user_id, name, url, created_at in rows
    ]


async def add_user_source(user_id: str, source_name: str, source_url: str) -> bool:
    try:
        rowcount = await _execute_write(
            """
            INSERT INTO user_sources (user_id, source_name, source_url, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, source_name) DO NOTHING
            """,
            (str(user_id), source_name, source_url, _utc_now()),
        )
        return rowcount > 0
    except sqlite3.IntegrityError:
        return False


async def remove_user_source(user_id: str, source_name: str) -> bool:
    rowcount = await _execute_write(
        "DELETE FROM user_sources WHERE user_id = ? AND source_name = ?",
        (str(user_id), source_name),
    )
    return rowcount > 0


_PREFERENCES_COLUMNS = (
    "delivery_mode, max_items_per_push, only_top_news, quiet_start, quiet_end, "
    "auto_delivery_enabled, auto_schedule, last_auto_slot"
)


def _preferences_from_row(row) -> dict:
    (
        delivery_mode,
        max_items_per_push,
        only_top_news,
        quiet_start,
        quiet_end,
        auto_delivery_enabled,
        auto_schedule,
        last_auto_slot,
    ) = row
    return {
        "delivery_mode": delivery_mode,
        "max_items_per_push": max_items_per_push,
        "only_top_news": bool(only_top_news),
        "quiet_hours": {"start": quiet_start, "end": quiet_end},
        "auto_delivery_enabled": bool(auto_delivery_enabled),
        "auto_schedule": auto_schedule or "hourly",
        "last_auto_slot": last_auto_slot,
    }


async def get_preferences(user_id: str) -> dict | None:
    query = f"SELECT {_PREFERENCES_COLUMNS} FROM user_preferences WHERE user_id = ?"
    params = (str(user_id),)
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                row = await (await conn.execute(query, params)).fetchone()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, params, exc)
        return None

    if not row:
        return None
    return _preferences_from_row(row)


async def load_user_preferences() -> dict[str, dict]:
    query = f"SELECT user_id, {_PREFERENCES_COLUMNS} FROM user_preferences"
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                rows = await (await conn.execute(query)).fetchall()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, (), exc)
        return {}

    return {row[0]: _preferences_from_row(row[1:]) for row in rows}


async def update_preferences(user_id: str, **updates) -> dict | None:
    delivery_mode = updates.get("delivery_mode")
    max_items = updates.get("max_items_per_push")
    only_top = updates.get("only_top_news")
    only_top_value = int(bool(only_top)) if only_top is not None else None
    quiet_start = updates.get("quiet_hours_start")
    quiet_end = updates.get("quiet_hours_end")
    auto_enabled = updates.get("auto_delivery_enabled")
    auto_value = int(bool(auto_enabled)) if auto_enabled is not None else None
    auto_schedule = updates.get("auto_schedule")

    # При INSERT используем значения по умолчанию для незаданных полей,
    # а при ON CONFLICT обновляем только те поля, для которых передано значение.
    await _execute_write(
        """
        INSERT INTO user_preferences (
            user_id, delivery_mode, max_items_per_push, only_top_news, quiet_start, quiet_end,
            auto_delivery_enabled, auto_schedule, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            delivery_mode = COALESCE(?, user_preferences.delivery_mode),
            max_items_per_push = COALESCE(?, user_preferences.max_items_per_push),
            only_top_news = COALESCE(?, user_preferences.only_top_news),
            quiet_start = COALESCE(?, user_preferences.quiet_start),
            quiet_end = COALESCE(?, user_preferences.quiet_end),
            auto_delivery_enabled = COALESCE(?, user_preferences.auto_delivery_enabled),
            auto_schedule = COALESCE(?, user_preferences.auto_schedule),
            updated_at = excluded.updated_at
        """,
        (
            str(user_id),
            delivery_mode if delivery_mode is not None else "stream",
            max_items if max_items is not None else 3,
            only_top_value if only_top_value is not None else 1,
            quiet_start if quiet_start is not None else 23,
            quiet_end if quiet_end is not None else 7,
            auto_value if auto_value is not None else 0,
            auto_schedule if auto_schedule is not None else "hourly",
            _utc_now(),
            delivery_mode,
            max_items,
            only_top_value,
            quiet_start,
            quiet_end,
            auto_value,
            auto_schedule,
        ),
    )
    return await get_preferences(user_id)


async def set_auto_slot(chat_id: str, slot: str | None) -> None:
    await _execute_write(
        "UPDATE user_preferences SET last_auto_slot = ? WHERE user_id = ?",
        (slot, str(chat_id)),
    )


async def _add_keyword(table: str, user_id: str, word: str) -> bool:
    rowcount = await _execute_write(
        f"INSERT INTO {table} (user_id, word, created_at) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, word) DO NOTHING",
        (str(user_id), word, _utc_now()),
    )
    return rowcount > 0


async def _remove_keyword(table: str, user_id: str, word: str) -> bool:
    rowcount = await _execute_write(
        f"DELETE FROM {table} WHERE user_id = ? AND word = ?",
        (str(user_id), word),
    )
    return rowcount > 0


async def _get_keywords(table: str, user_id: str) -> list[str]:
    query = f"SELECT word FROM {table} WHERE user_id = ? ORDER BY created_at, word"
    params = (str(user_id),)
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                rows = await (await conn.execute(query, params)).fetchall()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, params, exc)
        return []
    return [row[0] for row in rows]


async def add_user_follow(user_id: str, word: str) -> bool:
    return await _add_keyword("user_follows", user_id, word)


async def remove_user_follow(user_id: str, word: str) -> bool:
    return await _remove_keyword("user_follows", user_id, word)


async def get_user_follows(user_id: str) -> list[str]:
    return await _get_keywords("user_follows", user_id)


async def load_all_follows() -> dict[str, list[str]]:
    query = "SELECT user_id, word FROM user_follows ORDER BY user_id, created_at, word"
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                rows = await (await conn.execute(query)).fetchall()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, (), exc)
        return {}
    result: dict[str, list[str]] = {}
    for user_id, word in rows:
        result.setdefault(str(user_id), []).append(word)
    return result


async def add_user_mute(user_id: str, word: str) -> bool:
    return await _add_keyword("user_mutes", user_id, word)


async def remove_user_mute(user_id: str, word: str) -> bool:
    return await _remove_keyword("user_mutes", user_id, word)


async def get_user_mutes(user_id: str) -> list[str]:
    return await _get_keywords("user_mutes", user_id)


NEWS_CACHE_TTL_DAYS = 30


def news_token(link: str) -> str:
    return hashlib.sha1(str(link or "").encode("utf-8")).hexdigest()[:16]


def _serialize_published(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


async def remember_news_item(item: dict) -> str:
    """Кладёт новость в кэш для callback-кнопки «Сохранить» и возвращает короткий токен."""
    link = str(item.get("link") or "").strip()
    if not link:
        return ""
    token = news_token(link)
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=NEWS_CACHE_TTL_DAYS)).isoformat(timespec="seconds")
    await _execute_write(
        "DELETE FROM news_cache WHERE created_at < ?",
        (cutoff,),
    )
    await _execute_write(
        """
        INSERT INTO news_cache (token, title, link, source, summary, published, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(token) DO UPDATE SET
            title = excluded.title,
            source = excluded.source,
            summary = excluded.summary,
            published = excluded.published,
            created_at = excluded.created_at
        """,
        (
            token,
            item.get("title"),
            link,
            item.get("source"),
            item.get("summary"),
            _serialize_published(item.get("published")),
            now.isoformat(timespec="seconds"),
        ),
    )
    return token


async def get_cached_news(token: str) -> dict | None:
    query = (
        "SELECT token, title, link, source, summary, published "
        "FROM news_cache WHERE token = ?"
    )
    params = (str(token),)
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                row = await (await conn.execute(query, params)).fetchone()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, params, exc)
        return None
    if not row:
        return None
    token, title, link, source, summary, published = row
    return {
        "token": token,
        "title": title,
        "link": link,
        "source": source,
        "summary": summary,
        "published": published,
    }


async def add_saved_news(user_id: str, item: dict) -> bool:
    link = str(item.get("link") or "").strip()
    if not link:
        return False
    rowcount = await _execute_write(
        """
        INSERT INTO saved_news (
            user_id, token, link, title, source, summary, published, saved_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, link) DO NOTHING
        """,
        (
            str(user_id),
            news_token(link),
            link,
            item.get("title"),
            item.get("source"),
            item.get("summary"),
            _serialize_published(item.get("published")),
            _utc_now(),
        ),
    )
    return rowcount > 0


async def get_saved_news(user_id: str) -> list[dict]:
    query = (
        "SELECT token, title, link, source, summary, published, saved_at "
        "FROM saved_news WHERE user_id = ? ORDER BY saved_at DESC, link"
    )
    params = (str(user_id),)
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                rows = await (await conn.execute(query, params)).fetchall()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, params, exc)
        return []
    return [
        {
            "token": token,
            "title": title,
            "link": link,
            "source": source,
            "summary": summary,
            "published": published,
            "saved_at": saved_at,
        }
        for token, title, link, source, summary, published, saved_at in rows
    ]


async def remove_saved_news(user_id: str, token: str) -> bool:
    rowcount = await _execute_write(
        "DELETE FROM saved_news WHERE user_id = ? AND token = ?",
        (str(user_id), str(token)),
    )
    return rowcount > 0


DEFAULT_MORNING_SETTINGS = {
    "enabled": False,
    "city": None,
    "weather_enabled": False,
    "currency_enabled": False,
    "last_morning_date": None,
}

_MORNING_COLUMNS = (
    "enabled, city, weather_enabled, currency_enabled, last_morning_date"
)


def _morning_from_row(row) -> dict:
    enabled, city, weather_enabled, currency_enabled, last_morning_date = row
    return {
        "enabled": bool(enabled),
        "city": city,
        "weather_enabled": bool(weather_enabled),
        "currency_enabled": bool(currency_enabled),
        "last_morning_date": last_morning_date,
    }


async def get_morning_settings(user_id: str) -> dict:
    query = f"SELECT {_MORNING_COLUMNS} FROM morning_settings WHERE user_id = ?"
    params = (str(user_id),)
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                row = await (await conn.execute(query, params)).fetchone()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, params, exc)
        return dict(DEFAULT_MORNING_SETTINGS)
    if not row:
        return dict(DEFAULT_MORNING_SETTINGS)
    return _morning_from_row(row)


async def update_morning_settings(user_id: str, **updates) -> dict:
    enabled = updates.get("enabled")
    enabled_value = int(bool(enabled)) if enabled is not None else None
    city = updates.get("city")
    weather_enabled = updates.get("weather_enabled")
    weather_value = int(bool(weather_enabled)) if weather_enabled is not None else None
    currency_enabled = updates.get("currency_enabled")
    currency_value = (
        int(bool(currency_enabled)) if currency_enabled is not None else None
    )

    await _execute_write(
        f"""
        INSERT INTO morning_settings (
            user_id, {_MORNING_COLUMNS}, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            enabled = COALESCE(?, morning_settings.enabled),
            city = COALESCE(?, morning_settings.city),
            weather_enabled = COALESCE(?, morning_settings.weather_enabled),
            currency_enabled = COALESCE(?, morning_settings.currency_enabled),
            updated_at = excluded.updated_at
        """,
        (
            str(user_id),
            enabled_value if enabled_value is not None else 0,
            city,
            weather_value if weather_value is not None else 0,
            currency_value if currency_value is not None else 0,
            None,
            _utc_now(),
            enabled_value,
            city,
            weather_value,
            currency_value,
        ),
    )
    return await get_morning_settings(user_id)


async def set_morning_date(user_id: str, date_str: str | None) -> None:
    await _execute_write(
        "UPDATE morning_settings SET last_morning_date = ? WHERE user_id = ?",
        (date_str, str(user_id)),
    )


async def get_morning_digest_chat_ids() -> list[str]:
    query = "SELECT user_id FROM morning_settings WHERE enabled = 1 ORDER BY user_id"
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                rows = await (await conn.execute(query)).fetchall()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, (), exc)
        return []
    return [str(row[0]) for row in rows if row[0] is not None]


async def get_auto_delivery_chat_ids() -> list[str]:
    query = "SELECT user_id FROM user_preferences WHERE auto_delivery_enabled = 1 ORDER BY user_id"
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                rows = await (await conn.execute(query)).fetchall()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, (), exc)
        return []
    return [str(row[0]) for row in rows if row[0] is not None]


async def add_bot_group(chat_id: str) -> None:
    await _execute_write(
        """
        INSERT INTO bot_groups (chat_id, added_at)
        VALUES (?, ?)
        ON CONFLICT(chat_id) DO NOTHING
        """,
        (str(chat_id), _utc_now()),
    )


async def remove_bot_group(chat_id: str) -> None:
    await _execute_write("DELETE FROM bot_groups WHERE chat_id = ?", (str(chat_id),))


async def get_sent_links(chat_id: str) -> set[str]:
    query = "SELECT link FROM sent_news WHERE chat_id = ?"
    params = (str(chat_id),)
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                rows = await (await conn.execute(query, params)).fetchall()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, params, exc)
        return set()
    return {row[0] for row in rows}


async def mark_links_sent(chat_id: str, links) -> None:
    unique_links = list(dict.fromkeys(link for link in links if link))
    if not unique_links:
        return
    now = _utc_now()
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                await conn.execute("BEGIN")
                await conn.executemany(
                    """
                    INSERT INTO sent_news (chat_id, link, sent_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(chat_id, link) DO NOTHING
                    """,
                    [(str(chat_id), link, now) for link in unique_links],
                )
                await conn.commit()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        logger.exception("DB write failed: mark_links_sent | chat_id=%s | error=%s", chat_id, exc)
        raise exc


async def get_sent_news_stats(chat_id: str) -> dict:
    query = "SELECT COUNT(*), MAX(sent_at) FROM sent_news WHERE chat_id = ?"
    params = (str(chat_id),)
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                row = await (await conn.execute(query, params)).fetchone()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, params, exc)
        return {"count": 0, "last_sent_at": None}
    if not row:
        return {"count": 0, "last_sent_at": None}
    return {"count": int(row[0] or 0), "last_sent_at": row[1]}


def _is_positive_user_id(value) -> bool:
    text = str(value)
    return text.isdigit() and int(text) > 0


async def remember_user(user_id: str, username: str = "", full_name: str = "") -> None:
    if not _is_positive_user_id(user_id):
        return
    now = _utc_now()
    await _execute_write(
        """
        INSERT INTO bot_users (user_id, username, full_name, first_seen, last_seen)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username = excluded.username,
            full_name = excluded.full_name,
            last_seen = excluded.last_seen
        """,
        (str(user_id), username or "", full_name or "", now, now),
    )


async def get_all_user_ids() -> list[str]:
    query = """
        SELECT user_id FROM bot_users
        UNION
        SELECT user_id FROM user_preferences
        UNION
        SELECT user_id FROM user_sources
    """
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                rows = await (await conn.execute(query)).fetchall()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, (), exc)
        return []
    user_ids = {
        str(row[0])
        for row in rows
        if row[0] is not None and _is_positive_user_id(row[0])
    }
    return sorted(user_ids, key=int)


async def get_bot_group_ids() -> list[str]:
    query = "SELECT chat_id FROM bot_groups"
    try:
        async with _DB_SEMAPHORE:
            conn = await _connect()
            try:
                rows = await (await conn.execute(query)).fetchall()
            finally:
                await conn.close()
    except sqlite3.Error as exc:
        _log_db_error(query, (), exc)
        return []
    return [row[0] for row in rows]

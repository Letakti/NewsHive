"""Панель отладки NewsHive: локальный веб-интерфейс и данные для Telegram-команды /debug."""

from __future__ import annotations

import asyncio
import html
import os
import platform
import sys
import time
from collections import deque
from datetime import datetime, timezone

import aiohttp
import feedparser
from aiohttp import web

from config import (
    DEBUG_PANEL_ENABLED,
    DEBUG_PANEL_HOST,
    DEBUG_PANEL_PORT,
    DEBUG_PANEL_TOKEN,
    NEWS_SOURCES,
)
from formatters import format_digest_messages, to_msk
import broadcast
from logger import logger
import storage.db as db

LOG_FILE = "bot.log"
_STARTED_AT = time.time()
_RUNTIME: dict[str, object] = {"lock_path": None, "bot_username": None, "bot": None}


def configure_debug_panel(
    *,
    lock_path: str | None = None,
    bot_username: str | None = None,
    bot=None,
) -> None:
    if lock_path is not None:
        _RUNTIME["lock_path"] = lock_path
    if bot_username is not None:
        _RUNTIME["bot_username"] = bot_username
    if bot is not None:
        _RUNTIME["bot"] = bot


# ---------------------------------------------------------------------------
# Сбор данных
# ---------------------------------------------------------------------------


def read_log_tail(lines: int = 200) -> list[str]:
    if not os.path.exists(LOG_FILE):
        return []
    try:
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            return [line.rstrip("\n") for line in deque(f, maxlen=max(1, lines))]
    except OSError as exc:
        return [f"Не удалось прочитать {LOG_FILE}: {exc}"]


def _file_size(path: str) -> int | None:
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def _format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}ч {minutes}м {secs}с"


def _news_sessions_count() -> int:
    try:
        from handlers import news_sessions

        return len(news_sessions)
    except Exception:
        return 0


async def collect_status() -> dict:
    user_sources = await db.get_all_user_sources()
    preferences = await db.load_user_preferences()
    groups = await db.get_bot_group_ids()
    db_path = db.DB_PATH
    return {
        "started_at": datetime.fromtimestamp(_STARTED_AT, tz=timezone.utc).isoformat(timespec="seconds"),
        "uptime_seconds": int(time.time() - _STARTED_AT),
        "uptime_human": _format_uptime(time.time() - _STARTED_AT),
        "bot_username": _RUNTIME.get("bot_username"),
        "lock_path": _RUNTIME.get("lock_path"),
        "db_path": db_path,
        "db_size_bytes": _file_size(db_path),
        "log_file": os.path.abspath(LOG_FILE),
        "log_size_bytes": _file_size(LOG_FILE),
        "user_sources_count": len(user_sources),
        "user_preferences_count": len(preferences),
        "bot_groups_count": len(groups),
        "news_sessions_count": _news_sessions_count(),
        "python_version": platform.python_version(),
        "platform": sys.platform,
    }


async def collect_db_snapshot() -> dict:
    return {
        "user_sources": await db.get_all_user_sources(),
        "user_preferences": await db.load_user_preferences(),
        "bot_groups": await db.get_bot_group_ids(),
    }


async def _probe_feed(
    session: aiohttp.ClientSession,
    name: str,
    url: str,
    group: str,
    owner: str | None = None,
    timeout: float = 10.0,
) -> dict:
    started = time.perf_counter()
    result: dict = {
        "name": name,
        "url": url,
        "group": group,
        "owner": owner,
        "ok": False,
        "http_status": None,
        "items": 0,
        "latency_ms": None,
        "error": None,
        "first_title": None,
    }
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as response:
            result["http_status"] = response.status
            content = await response.text(errors="replace")
        if response.status >= 400:
            result["error"] = f"HTTP {response.status}"
        else:
            feed = feedparser.parse(content)
            entries = feed.get("entries") or []
            if entries:
                result["ok"] = True
                result["items"] = len(entries)
                result["first_title"] = entries[0].get("title")
            elif feed.get("bozo"):
                result["error"] = str(feed.get("bozo_exception") or "ошибка парсинга RSS")
            else:
                result["ok"] = True
                result["items"] = 0
    except Exception as exc:
        result["error"] = str(exc) or type(exc).__name__
    result["latency_ms"] = int((time.perf_counter() - started) * 1000)
    return result


def _current_msk():
    from formatters import now_msk

    return now_msk()


def _format_hour(value, default: int) -> str:
    try:
        return f"{int(value) % 24:02d}:00"
    except (TypeError, ValueError):
        return f"{default:02d}:00"


async def check_auto_deliveries() -> dict:
    """Сухой прогон авторассылки: чаты с включенной рассылкой, настройки, тихие часы и что уйдёт при следующем цикле."""
    from parser import (
        SCHEDULE_HOURLY,
        SCHEDULE_LABELS,
        _is_quiet_time,
        current_auto_slot,
        get_auto_news,
        get_preferences,
        representative_item,
        select_fresh_story_clusters,
    )
    from clustering import cluster_news

    current = _current_msk()
    group_ids = await db.get_auto_delivery_chat_ids()
    groups_report: list[dict] = []

    for chat_id in group_ids:
        preferences = await get_preferences(chat_id)
        quiet = preferences["quiet_hours"]
        limit = preferences["max_items_per_push"]
        quiet_now = _is_quiet_time(quiet, now=current)
        stats = await db.get_sent_news_stats(chat_id)
        last_sent = to_msk(stats["last_sent_at"]) if stats["last_sent_at"] else None
        schedule = preferences.get("auto_schedule", SCHEDULE_HOURLY)
        slot = current_auto_slot(schedule, now=current)
        slot_done = bool(slot and preferences.get("last_auto_slot") == slot)

        entry = {
            "chat_id": chat_id,
            "auto_delivery_enabled": preferences["auto_delivery_enabled"],
            "delivery_mode": preferences["delivery_mode"],
            "max_items_per_push": limit,
            "only_top_news": preferences["only_top_news"],
            "quiet_hours": quiet,
            "quiet_now": quiet_now,
            "auto_schedule": schedule,
            "auto_schedule_label": SCHEDULE_LABELS.get(schedule, schedule),
            "current_slot": slot,
            "last_auto_slot": preferences.get("last_auto_slot"),
            "slot_done": slot_done,
            "sent_links_count": stats["count"],
            "last_sent_at": stats["last_sent_at"],
            "last_sent_msk": last_sent.strftime("%d.%m %H:%M") if last_sent else None,
            "action": "pending",
            "candidates_count": None,
            "already_sent_count": None,
            "fresh_count": None,
            "would_send_messages": 0,
            "sample_titles": [],
            "error": None,
        }

        if slot is None:
            entry["action"] = "off_schedule"
        elif slot_done:
            entry["action"] = "already_done"
        elif quiet_now:
            entry["action"] = "quiet"
        else:
            try:
                if preferences["only_top_news"]:
                    candidates = await get_auto_news(
                        chat_id, only_top_news=True, limit=limit * 2 + 5
                    )
                else:
                    candidates = await get_auto_news(
                        chat_id, only_top_news=False, limit=30
                    )
                candidates = candidates or []
                sent_links = await db.get_sent_links(chat_id)
                muted_words = await db.get_user_mutes(chat_id)
                all_clusters = cluster_news(candidates)
                fresh_clusters = select_fresh_story_clusters(
                    candidates, sent_links, muted_words
                )[:limit]
                fresh_reps = [
                    representative_item(cluster) for cluster in fresh_clusters
                ]

                entry["candidates_count"] = len(candidates)
                entry["already_sent_count"] = sum(
                    len(cluster)
                    for cluster in all_clusters
                    if any(
                        item.get("link") in sent_links for item in cluster
                    )
                )
                entry["fresh_count"] = len(fresh_clusters)
                entry["sample_titles"] = [
                    str(item.get("title") or "Без названия")[:200]
                    for item in fresh_reps[:3]
                ]

                if not candidates:
                    entry["action"] = "empty"
                elif not fresh_clusters:
                    entry["action"] = "no_fresh"
                else:
                    entry["action"] = "ready"
                    if preferences["delivery_mode"] == "digest":
                        entry["would_send_messages"] = len(
                            format_digest_messages(fresh_reps, "🗞 Дайджест новостей")
                        )
                    else:
                        entry["would_send_messages"] = len(fresh_clusters)
            except Exception as exc:
                entry["action"] = "error"
                entry["error"] = (str(exc) or type(exc).__name__)[:300]

        groups_report.append(entry)

    return {
        "checked_at": current.isoformat(timespec="seconds"),
        "now_msk": current.strftime("%H:%M %d.%m.%Y"),
        "groups_count": len(groups_report),
        "groups": groups_report,
    }


async def check_rss_sources() -> list[dict]:
    tasks_meta: list[tuple[str, str, str, str | None]] = [
        (name, url, "standard", None) for name, url in NEWS_SOURCES.items()
    ]
    for row in await db.get_all_user_sources():
        name = f"{row['source_name']} ({row['user_id']})"
        tasks_meta.append((name, row["source_url"], "custom", row["user_id"]))

    headers = {"User-Agent": "Mozilla/5.0 (compatible; NewsHiveDebugPanel/1.0)"}
    async with aiohttp.ClientSession(headers=headers) as session:
        results = await asyncio.gather(
            *(_probe_feed(session, name, url, group, owner) for name, url, group, owner in tasks_meta)
        )
    return list(results)


# ---------------------------------------------------------------------------
# Форматирование для Telegram (HTML)
# ---------------------------------------------------------------------------


def _esc(value: object) -> str:
    return html.escape("" if value is None else str(value))


def format_status_text(status: dict) -> str:
    db_size = status.get("db_size_bytes")
    db_size_text = f"{db_size} Б" if db_size is not None else "файла нет"
    log_size = status.get("log_size_bytes")
    log_size_text = f"{log_size} Б" if log_size is not None else "файла нет"
    username = status.get("bot_username")
    username_text = f"@{_esc(username)}" if username else "—"
    lock_path = _esc(status.get("lock_path") or "—")

    return "\n".join(
        [
            "🛠 <b>Статус NewsHive</b>",
            f"Бот: {username_text}",
            f"Uptime: {_esc(status['uptime_human'])} (с {_esc(status['started_at'])})",
            f"Python: {_esc(status['python_version'])} ({_esc(status['platform'])})",
            f"БД: <code>{_esc(status['db_path'])}</code> ({db_size_text})",
            f"Записей: источники {status['user_sources_count']}, настройки {status['user_preferences_count']}, группы {status['bot_groups_count']}",
            f"Активных сессий новостей: {status['news_sessions_count']}",
            f"Лог: <code>{_esc(status['log_file'])}</code> ({log_size_text})",
            f"Lock: <code>{lock_path}</code>",
        ]
    )


def format_logs_chunks(lines: list[str], limit: int = 3500) -> list[str]:
    """Экранирует строки лога и разбивает их на HTML-блоки <pre> в пределах лимита Telegram."""
    chunks: list[str] = []
    current = ""
    for line in lines:
        safe = html.escape(line)
        if len(safe) > limit - 100:
            safe = safe[: limit - 101] + "…"
        candidate = f"{current}\n{safe}" if current else safe
        if len(candidate) > limit and current:
            chunks.append(current)
            current = safe
        else:
            current = candidate
    if current:
        chunks.append(current)
    return [f"<pre>{chunk}</pre>" for chunk in chunks]


def format_db_text(snapshot: dict) -> str:
    lines = ["🗄 <b>База данных</b>"]

    sources = snapshot.get("user_sources") or []
    lines.append(f"\n<b>Пользовательские источники ({len(sources)}):</b>")
    if sources:
        for row in sources:
            lines.append(
                f"• [{_esc(row['user_id'])}] {_esc(row['source_name'])} — {_esc(row['source_url'])}"
            )
    else:
        lines.append("— пусто")

    prefs = snapshot.get("user_preferences") or {}
    lines.append(f"\n<b>Настройки ленты ({len(prefs)}):</b>")
    if prefs:
        for user_id, item in prefs.items():
            quiet = item.get("quiet_hours") or {}
            lines.append(
                f"• {_esc(user_id)}: режим={_esc(item['delivery_mode'])}, "
                f"макс={_esc(item['max_items_per_push'])}, "
                f"только топ={'да' if item['only_top_news'] else 'нет'}, "
                f"тихие часы={_esc(quiet.get('start'))}:00–{_esc(quiet.get('end'))}:00"
            )
    else:
        lines.append("— пусто")

    groups = snapshot.get("bot_groups") or []
    lines.append(f"\n<b>Группы бота ({len(groups)}):</b>")
    lines.append(", ".join(_esc(g) for g in groups) if groups else "— пусто")

    return "\n".join(lines)


AUTO_ACTION_LABELS = {
    "ready": "✅ готова к отправке",
    "quiet": "⏸ тихие часы — пропуск",
    "no_fresh": "🔁 новых новостей нет",
    "empty": "⚠️ источники не вернули новостей",
    "error": "❌ ошибка проверки",
    "pending": "… проверка не выполнена",
    "already_done": "☑️ слот уже обработан",
    "off_schedule": "🕒 вне окна расписания",
}


def format_auto_text(report: dict) -> str:
    groups = report.get("groups") or []
    lines = [
        "📬 <b>Проверка авторассылок</b>",
        f"Сейчас: {_esc(report.get('now_msk') or '—')} МСК",
        f"Чатов в рассылке: {len(groups)}",
        "Сухой прогон: сообщения не отправляются.",
    ]
    if not groups:
        lines.append(
            "\nЧатов с включенной авторассылкой нет. Включите её в «Настройках ленты»."
        )
        return "\n".join(lines)

    for group in groups:
        quiet = group.get("quiet_hours") or {}
        quiet_range = (
            f"{_format_hour(quiet.get('start'), 23)}–{_format_hour(quiet.get('end'), 7)}"
        )
        mode = "дайджест" if group.get("delivery_mode") == "digest" else "поток"
        top = "да" if group.get("only_top_news") else "нет"
        action = group.get("action")
        label = AUTO_ACTION_LABELS.get(action, str(action))

        lines.append("")
        lines.append(f"<b>Чат {_esc(group.get('chat_id'))}</b> — {_esc(label)}")
        lines.append(
            f"Режим: {mode}, макс. {_esc(group.get('max_items_per_push'))}, только топ: {top}"
        )
        schedule_label = group.get("auto_schedule_label") or group.get("auto_schedule") or "—"
        lines.append(f"Расписание: {_esc(schedule_label)} (МСК)")
        quiet_state = "сейчас действуют" if group.get("quiet_now") else "сейчас не действуют"
        lines.append(f"Тихие часы: {quiet_range} МСК ({quiet_state})")
        sent_line = f"Отправлено ссылок: {group.get('sent_links_count', 0)}"
        if group.get("last_sent_msk"):
            sent_line += f", последняя: {_esc(group['last_sent_msk'])} МСК"
        lines.append(sent_line)

        if action == "error":
            lines.append(f"Ошибка: {_esc(group.get('error') or 'неизвестная ошибка')}")
        elif action in {"ready", "no_fresh", "empty"}:
            lines.append(
                f"Кандидатов: {group.get('candidates_count', 0)}, "
                f"уже отправлено: {group.get('already_sent_count', 0)}, "
                f"новых: {group.get('fresh_count', 0)}"
            )
            if action == "ready":
                lines.append(
                    f"Будет отправлено: {group.get('would_send_messages', 0)} сообщ. ({mode})"
                )
                for title in group.get("sample_titles") or []:
                    lines.append(f"• {_esc(title)}")

    return "\n".join(lines)


def format_rss_text(results: list[dict]) -> str:
    if not results:
        return "📡 Источников для проверки нет."
    lines = [f"📡 <b>Проверка RSS ({len(results)}):</b>"]
    for item in results:
        icon = "✅" if item["ok"] else "❌"
        group = "свой" if item["group"] == "custom" else "станд."
        details = f"{item['items']} нов., {item['latency_ms']} мс"
        if not item["ok"] and item.get("error"):
            details += f", ошибка: {item['error']}"
        lines.append(f"{icon} {_esc(item['name'])} [{group}] — {_esc(details)}")
        lines.append(f"   {_esc(item['url'])}")
    return "\n".join(lines)


def split_message(text: str, limit: int = 3800) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines():
        if len(line) > limit:
            line = line[: limit - 1] + "…"
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or [text[:limit]]


# ---------------------------------------------------------------------------
# Веб-панель (aiohttp)
# ---------------------------------------------------------------------------


@web.middleware
async def _auth_middleware(request: web.Request, handler):
    if DEBUG_PANEL_TOKEN:
        supplied = request.query.get("token") or request.headers.get("X-Debug-Token")
        if supplied != DEBUG_PANEL_TOKEN:
            return web.json_response({"error": "unauthorized"}, status=401)
    return await handler(request)


async def _handle_index(request: web.Request) -> web.Response:
    return web.Response(text=DEBUG_PAGE_HTML, content_type="text/html", charset="utf-8")


async def _handle_api_status(request: web.Request) -> web.Response:
    return web.json_response(await collect_status())


async def _handle_api_logs(request: web.Request) -> web.Response:
    try:
        lines = int(request.query.get("lines", "200"))
    except ValueError:
        lines = 200
    lines = max(1, min(lines, 2000))
    return web.json_response({"lines": read_log_tail(lines)})


async def _handle_api_db(request: web.Request) -> web.Response:
    return web.json_response(await collect_db_snapshot())


async def _handle_api_rss(request: web.Request) -> web.Response:
    return web.json_response({"results": await check_rss_sources()})


async def _handle_api_auto(request: web.Request) -> web.Response:
    return web.json_response(await check_auto_deliveries())


async def _read_json_object(request: web.Request) -> dict:
    try:
        payload = await request.json()
    except Exception:
        raise broadcast.BroadcastValidationError("Некорректный JSON в запросе.")
    if not isinstance(payload, dict):
        raise broadcast.BroadcastValidationError("Ожидался JSON-объект.")
    return payload


async def _handle_api_broadcast_recipients(request: web.Request) -> web.Response:
    return web.json_response(await broadcast.get_recipient_stats())


async def _handle_api_broadcast_preview(request: web.Request) -> web.Response:
    try:
        payload = await _read_json_object(request)
        _, html_text = broadcast.validate_broadcast_text(payload.get("text"))
    except broadcast.BroadcastValidationError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"html": html_text})


async def _handle_api_broadcast_send(request: web.Request) -> web.Response:
    bot = _RUNTIME.get("bot")
    if bot is None:
        return web.json_response(
            {"error": "Бот ещё не запущен — отправка недоступна."}, status=503
        )
    try:
        payload = await _read_json_object(request)
        audience = payload.get("audience")
        text, _ = broadcast.validate_broadcast_text(payload.get("text"))
        recipients = await broadcast.resolve_recipients(audience)
    except broadcast.BroadcastValidationError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    if not recipients:
        label = "администраторов" if audience == "admins" else "известных пользователей"
        return web.json_response({"error": f"Нет получателей ({label})."}, status=400)
    result = await broadcast.send_broadcast(bot, text, audience)
    return web.json_response(result)


def create_debug_app() -> web.Application:
    app = web.Application(middlewares=[_auth_middleware])
    app.router.add_get("/", _handle_index)
    app.router.add_get("/api/status", _handle_api_status)
    app.router.add_get("/api/logs", _handle_api_logs)
    app.router.add_get("/api/db", _handle_api_db)
    app.router.add_get("/api/rss", _handle_api_rss)
    app.router.add_get("/api/auto", _handle_api_auto)
    app.router.add_get("/api/broadcast/recipients", _handle_api_broadcast_recipients)
    app.router.add_post("/api/broadcast/preview", _handle_api_broadcast_preview)
    app.router.add_post("/api/broadcast/send", _handle_api_broadcast_send)
    return app


async def start_debug_web_panel(
    *,
    lock_path: str | None = None,
    bot_username: str | None = None,
    bot=None,
):
    configure_debug_panel(lock_path=lock_path, bot_username=bot_username, bot=bot)
    if not DEBUG_PANEL_ENABLED:
        logger.info("Панель отладки отключена (DEBUG_PANEL_ENABLED=0).")
        return None

    runner = web.AppRunner(create_debug_app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, DEBUG_PANEL_HOST, DEBUG_PANEL_PORT)
    try:
        await site.start()
    except OSError as exc:
        logger.error(
            "Не удалось запустить панель отладки на %s:%s: %s",
            DEBUG_PANEL_HOST,
            DEBUG_PANEL_PORT,
            exc,
        )
        await runner.cleanup()
        return None

    logger.info("Панель отладки: http://%s:%s", DEBUG_PANEL_HOST, DEBUG_PANEL_PORT)
    if DEBUG_PANEL_TOKEN:
        logger.info("Панель отладки защищена токеном (параметр ?token=...).")
    return runner


DEBUG_PAGE_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NewsHive — панель отладки</title>
<style>
  :root { color-scheme: dark; }
  body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, sans-serif; background: #11161c; color: #dbe4ee; }
  header { padding: 16px 24px; background: #0b1015; border-bottom: 1px solid #22303d; display: flex; align-items: center; gap: 16px; flex-wrap: wrap; }
  h1 { font-size: 20px; margin: 0; }
  .wrap { max-width: 1100px; margin: 0 auto; padding: 20px 24px 60px; display: grid; gap: 18px; }
  .card { background: #172029; border: 1px solid #253545; border-radius: 10px; padding: 16px 18px; }
  .card h2 { margin: 0 0 12px; font-size: 16px; color: #9fc4e6; }
  button { background: #245a8d; color: #fff; border: 0; border-radius: 7px; padding: 8px 14px; font-size: 14px; cursor: pointer; }
  button:hover { background: #2f6ea8; }
  button.secondary { background: #2b3a48; }
  button:disabled { opacity: .6; cursor: wait; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); gap: 10px; }
  .stat { background: #101820; border-radius: 7px; padding: 10px 12px; }
  .stat .label { font-size: 12px; color: #8ba3b8; }
  .stat .value { font-size: 15px; margin-top: 3px; word-break: break-all; }
  pre { margin: 0; white-space: pre-wrap; word-break: break-word; font-size: 12px; line-height: 1.45; background: #0c1218; border-radius: 7px; padding: 12px; max-height: 380px; overflow: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 7px 8px; border-bottom: 1px solid #22303d; word-break: break-word; }
  th { color: #8ba3b8; font-weight: 600; }
  .ok { color: #5fd38d; } .bad { color: #f08a8a; }
  .muted { color: #7f95a8; font-size: 12px; }
  .row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; margin-bottom: 12px; }
  .error-box { color: #f08a8a; font-size: 13px; }
  textarea { width: 100%; box-sizing: border-box; background: #0c1218; color: #dbe4ee; border: 1px solid #2b3a48; border-radius: 7px; padding: 10px 12px; font: inherit; font-size: 14px; line-height: 1.45; resize: vertical; min-height: 150px; }
  .toolbar { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; margin-bottom: 8px; }
  .toolbar button { background: #2b3a48; padding: 5px 10px; font-size: 13px; }
  .preview { background: #0c1218; border: 1px dashed #2b3a48; border-radius: 7px; padding: 12px 14px; min-height: 44px; white-space: pre-wrap; word-break: break-word; font-size: 14px; line-height: 1.45; }
  .preview a { color: #6cb6ff; }
  .preview blockquote { margin: 0; padding-left: 10px; border-left: 3px solid #3d5a73; color: #b9c9d8; }
  .preview code { background: #1b2733; border-radius: 4px; padding: 1px 4px; font-family: ui-monospace, Consolas, monospace; font-size: 13px; }
  .preview .empty { color: #7f95a8; }
</style>
</head>
<body>
<header>
  <h1>🛠 NewsHive — панель отладки</h1>
  <span id="updated" class="muted"></span>
</header>
<div class="wrap">
  <div class="card">
    <h2>Статус</h2>
    <div class="row"><button onclick="loadStatus()">Обновить статус</button></div>
    <div id="status" class="grid"></div>
  </div>

  <div class="card">
    <h2>Рассылка сообщений</h2>
    <div class="row">
      <label><input type="radio" name="audience" value="all" checked> Всем пользователям (<span id="allCount">…</span>)</label>
      <label><input type="radio" name="audience" value="admins"> Только админам (<span id="adminsCount">…</span>)</label>
    </div>
    <p class="muted" style="margin-top:0">Получатели — известные боту пользователи (кто запускал бота в личке, добавлял источники или сохранял настройки). Группы в рассылку не входят.</p>
    <div class="toolbar">
      <button type="button" class="secondary" onclick="applyFormat('bold')" title="Жирный"><b>Ж</b></button>
      <button type="button" class="secondary" onclick="applyFormat('italic')" title="Курсив"><i>К</i></button>
      <button type="button" class="secondary" onclick="applyFormat('code')" title="Моноширинный">&lt;/&gt;</button>
      <button type="button" class="secondary" onclick="applyFormat('link')" title="Ссылка">🔗 Ссылка</button>
      <button type="button" class="secondary" onclick="applyFormat('quote')" title="Цитата">❝ Цитата</button>
      <span class="muted">**жирный** · *курсив* · `код` · [текст](https://...) · &gt; цитата</span>
    </div>
    <textarea id="broadcastText" maxlength="4096" placeholder="Текст сообщения…" oninput="onBroadcastInput()"></textarea>
    <div class="row" style="margin-top:10px; margin-bottom:0">
      <button id="sendBroadcastBtn" onclick="sendBroadcast()">📨 Отправить</button>
      <span id="broadcastCounter" class="muted">0 / 4096</span>
    </div>
    <h3 style="font-size:14px; margin:16px 0 8px; color:#9fc4e6">Предпросмотр</h3>
    <div id="broadcastPreview" class="preview"><span class="empty">Введите текст…</span></div>
    <div id="broadcastResult"></div>
  </div>

  <div class="card">
    <h2>Проверка авторассылок</h2>
    <div class="row">
      <button id="autoBtn" onclick="checkAuto()">📬 Проверить авторассылки</button>
      <span class="muted">Чаты с включенной авторассылкой, настройки, тихие часы и что уйдёт при следующем цикле — без реальной отправки</span>
    </div>
    <div id="autoResult"><p class="muted">Нажмите кнопку для проверки.</p></div>
  </div>

  <div class="card">
    <h2>Проверка RSS-источников</h2>
    <div class="row">
      <button id="rssBtn" onclick="checkRss()">📡 Проверить RSS</button>
      <span class="muted">Стандартные и пользовательские источники, время ответа</span>
    </div>
    <div id="rssResult"></div>
  </div>

  <div class="card">
    <h2>База данных</h2>
    <div class="row"><button class="secondary" onclick="loadDb()">Показать таблицы</button></div>
    <div id="dbResult"></div>
  </div>

  <div class="card">
    <h2>Лог бота</h2>
    <div class="row">
      <button class="secondary" onclick="loadLogs()">Обновить лог</button>
      <label class="muted">Строк:
        <select id="logLines" onchange="loadLogs()">
          <option>100</option><option selected>200</option><option>500</option>
        </select>
      </label>
    </div>
    <pre id="logs">Загрузка…</pre>
  </div>
</div>

<script>
const TOKEN = new URLSearchParams(location.search).get('token') || '';
function apiUrl(path) {
  if (!TOKEN) return path;
  return path + (path.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(TOKEN);
}
function esc(v) {
  return String(v == null ? '' : v).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function bytes(n) {
  if (n == null) return '—';
  if (n < 1024) return n + ' Б';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' КБ';
  return (n / 1024 / 1024).toFixed(2) + ' МБ';
}
async function getJson(path) {
  const res = await fetch(apiUrl(path), {cache: 'no-store'});
  if (!res.ok) throw new Error('HTTP ' + res.status);
  return res.json();
}
async function postJson(path, body) {
  const res = await fetch(apiUrl(path), {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body)
  });
  let data = null;
  try { data = await res.json(); } catch (e) {}
  if (!res.ok) throw new Error((data && data.error) || ('HTTP ' + res.status));
  return data;
}
function showError(id, err) {
  document.getElementById(id).innerHTML = '<div class="error-box">Ошибка: ' + esc(err.message || err) + '</div>';
}
async function loadStatus() {
  try {
    const s = await getJson('/api/status');
    const items = [
      ['Бот', s.bot_username ? '@' + s.bot_username : '—'],
      ['Uptime', s.uptime_human],
      ['Python', s.python_version + ' (' + s.platform + ')'],
      ['БД', s.db_path + ' (' + bytes(s.db_size_bytes) + ')'],
      ['Источники (свои)', s.user_sources_count],
      ['Настройки ленты', s.user_preferences_count],
      ['Группы бота', s.bot_groups_count],
      ['Сессии новостей', s.news_sessions_count],
      ['Лог', s.log_file + ' (' + bytes(s.log_size_bytes) + ')'],
      ['Lock', s.lock_path || '—'],
    ];
    document.getElementById('status').innerHTML = items.map(([k, v]) =>
      '<div class="stat"><div class="label">' + esc(k) + '</div><div class="value">' + esc(v) + '</div></div>'
    ).join('');
    document.getElementById('updated').textContent = 'обновлено ' + new Date().toLocaleTimeString();
  } catch (e) { showError('status', e); }
}
let broadcastPreviewTimer = null;
let broadcastRecipients = {all: {count: 0}, admins: {count: 0}};
async function loadRecipients() {
  try {
    const data = await getJson('/api/broadcast/recipients');
    broadcastRecipients = data;
    document.getElementById('allCount').textContent = data.all.count;
    document.getElementById('adminsCount').textContent = data.admins.count;
  } catch (e) {
    document.getElementById('allCount').textContent = '?';
    document.getElementById('adminsCount').textContent = '?';
  }
}
function selectedAudience() {
  const el = document.querySelector('input[name="audience"]:checked');
  return el ? el.value : 'all';
}
function applyFormat(kind) {
  const ta = document.getElementById('broadcastText');
  const start = ta.selectionStart;
  const end = ta.selectionEnd;
  const value = ta.value;
  const selected = value.slice(start, end);
  let insert;
  let selStart;
  let selEnd;
  if (kind === 'quote') {
    const lineStart = start === 0 ? 0 : value.lastIndexOf('\\n', start - 1) + 1;
    let lineEnd = value.indexOf('\\n', end);
    if (lineEnd === -1) lineEnd = value.length;
    const block = value.slice(lineStart, lineEnd) || 'Текст цитаты';
    const quoted = block.split('\\n').map(line => '> ' + line).join('\\n');
    ta.value = value.slice(0, lineStart) + quoted + value.slice(lineEnd);
    ta.focus();
    ta.setSelectionRange(lineStart, lineStart + quoted.length);
    onBroadcastInput();
    return;
  }
  if (kind === 'bold') {
    const inner = selected || 'жирный текст';
    insert = '**' + inner + '**';
    selStart = start + 2;
    selEnd = selStart + inner.length;
  } else if (kind === 'italic') {
    const inner = selected || 'курсив';
    insert = '*' + inner + '*';
    selStart = start + 1;
    selEnd = selStart + inner.length;
  } else if (kind === 'code') {
    const inner = selected || 'код';
    insert = '`' + inner + '`';
    selStart = start + 1;
    selEnd = selStart + inner.length;
  } else {
    const label = selected || 'текст ссылки';
    const url = 'https://example.com';
    insert = '[' + label + '](' + url + ')';
    selStart = start + label.length + 2;
    selEnd = selStart + url.length;
  }
  ta.value = value.slice(0, start) + insert + value.slice(end);
  ta.focus();
  ta.setSelectionRange(selStart, selEnd);
  onBroadcastInput();
}
function onBroadcastInput() {
  const ta = document.getElementById('broadcastText');
  document.getElementById('broadcastCounter').textContent = ta.value.length + ' / 4096';
  clearTimeout(broadcastPreviewTimer);
  broadcastPreviewTimer = setTimeout(updateBroadcastPreview, 250);
}
async function updateBroadcastPreview() {
  const ta = document.getElementById('broadcastText');
  const preview = document.getElementById('broadcastPreview');
  const text = ta.value;
  if (!text.trim()) {
    preview.innerHTML = '<span class="empty">Введите текст…</span>';
    return;
  }
  try {
    const data = await postJson('/api/broadcast/preview', {text: text});
    preview.innerHTML = data.html || '<span class="empty">Пустое сообщение</span>';
  } catch (e) {
    preview.innerHTML = '<span class="bad">' + esc(e.message || e) + '</span>';
  }
}
async function sendBroadcast() {
  const ta = document.getElementById('broadcastText');
  const text = ta.value;
  const audience = selectedAudience();
  const label = audience === 'admins' ? 'только админам' : 'всем известным пользователям';
  const count = broadcastRecipients[audience] ? broadcastRecipients[audience].count : 0;
  if (!text.trim()) { alert('Введите текст сообщения.'); return; }
  if (!count) { alert('Нет получателей для выбранной аудитории.'); return; }
  if (!confirm('Отправить сообщение ' + label + ' (' + count + ')?')) return;
  const btn = document.getElementById('sendBroadcastBtn');
  btn.disabled = true;
  const resultEl = document.getElementById('broadcastResult');
  resultEl.innerHTML = '<p class="muted">Отправляю…</p>';
  try {
    const data = await postJson('/api/broadcast/send', {text: text, audience: audience});
    let out = '<p class="' + (data.failed ? 'bad' : 'ok') + '">Отправлено: ' + esc(data.sent) +
      ' из ' + esc(data.total) + ', ошибок: ' + esc(data.failed) + '.</p>';
    if (data.results && data.results.length) {
      const failed = data.results.filter(r => !r.ok);
      if (failed.length) {
        out += '<table><thead><tr><th>Кому</th><th>Ошибка</th></tr></thead><tbody>' +
          failed.map(r => '<tr><td>' + esc(r.chat_id) + '</td><td>' + esc(r.error || 'ошибка') + '</td></tr>').join('') +
          '</tbody></table>';
      }
    }
    resultEl.innerHTML = out;
  } catch (e) {
    resultEl.innerHTML = '<div class="error-box">Ошибка: ' + esc(e.message || e) + '</div>';
  }
  btn.disabled = false;
}
async function checkAuto() {
  const btn = document.getElementById('autoBtn');
  btn.disabled = true;
  document.getElementById('autoResult').innerHTML = '<p class="muted">Проверяю авторассылки…</p>';
  try {
    const data = await getJson('/api/auto');
    const labels = {
      ready: '✅ готова к отправке',
      quiet: '⏸ тихие часы — пропуск',
      no_fresh: '🔁 новых новостей нет',
      empty: '⚠️ источники не вернули новостей',
      error: '❌ ошибка проверки',
      pending: '… проверка не выполнена',
      already_done: '☑️ слот уже обработан',
      off_schedule: '🕒 вне окна расписания'
    };
    let out = '<p class="muted">Проверено: ' + esc(data.now_msk) +
      ' МСК. Это сухой прогон — сообщения не отправляются.</p>';
    if (!data.groups.length) {
      out += '<p class="muted">Чатов с включенной авторассылкой нет. Включите её в настройках ленты.</p>';
    } else {
      const rows = data.groups.map(g => {
        const cls = g.action === 'ready' ? 'ok' : ((g.action === 'error' || g.action === 'empty') ? 'bad' : 'muted');
        const status = '<span class="' + cls + '">' + esc(labels[g.action] || g.action) + '</span>';
        const quiet = g.quiet_hours || {};
        const quietRange = esc(String(quiet.start).padStart(2, '0')) + ':00–' +
          esc(String(quiet.end).padStart(2, '0')) + ':00' + (g.quiet_now ? ' (сейчас)' : '');
        const mode = g.delivery_mode === 'digest' ? 'дайджест' : 'поток';
        let detail = '';
        if (g.action === 'error') {
          detail = '<div class="bad">' + esc(g.error || 'неизвестная ошибка') + '</div>';
        } else if (g.action === 'ready') {
          detail = 'новых: ' + esc(g.fresh_count) + ' из ' + esc(g.candidates_count) +
            ', к отправке: ' + esc(g.would_send_messages) + ' сообщ.';
          if (g.sample_titles && g.sample_titles.length) {
            detail += '<div class="muted">' + g.sample_titles.map(t => esc(t)).join('<br>') + '</div>';
          }
        } else if (g.action === 'no_fresh') {
          detail = 'кандидатов: ' + esc(g.candidates_count) + ', все уже отправлены (' + esc(g.already_sent_count) + ')';
        } else if (g.action === 'empty') {
          detail = 'источники не вернули новостей';
        } else if (g.action === 'quiet') {
          detail = 'рассылка пропускается до окончания тихих часов';
        } else if (g.action === 'off_schedule') {
          detail = 'сейчас не окно выбранного расписания';
        } else if (g.action === 'already_done') {
          detail = 'в текущем окне уже отработано — повтора не будет';
        }
        const sent = esc(g.sent_links_count) + (g.last_sent_msk ? ', последняя ' + esc(g.last_sent_msk) : '');
        return '<tr><td><b>' + esc(g.chat_id) + '</b></td><td>' + status +
          '<div class="muted">' + detail + '</div></td><td>' + esc(mode) +
          ' · макс. ' + esc(g.max_items_per_push) + ' · топ: ' + (g.only_top_news ? 'да' : 'нет') +
          ' · ' + esc(g.auto_schedule_label || g.auto_schedule || '—') +
          '</td><td>' + quietRange + '</td><td>' + sent + '</td></tr>';
      }).join('');
      out += '<table><thead><tr><th>Чат</th><th>Статус и детали</th><th>Режим</th><th>Тихие часы (МСК)</th><th>Отправлено ссылок</th></tr></thead><tbody>' +
        rows + '</tbody></table>';
    }
    document.getElementById('autoResult').innerHTML = out;
  } catch (e) { showError('autoResult', e); }
  btn.disabled = false;
}
async function checkRss() {
  const btn = document.getElementById('rssBtn');
  btn.disabled = true;
  document.getElementById('rssResult').innerHTML = '<p class="muted">Проверяю источники…</p>';
  try {
    const data = await getJson('/api/rss');
    if (!data.results.length) {
      document.getElementById('rssResult').innerHTML = '<p class="muted">Источников нет.</p>';
    } else {
      const rows = data.results.map(r => {
        const status = r.ok ? '<span class="ok">✅ OK</span>' : '<span class="bad">❌ Ошибка</span>';
        const detail = r.ok
          ? r.items + ' нов.'
          : esc(r.error || 'неизвестная ошибка');
        const title = r.first_title ? '<div class="muted">' + esc(r.first_title) + '</div>' : '';
        return '<tr><td>' + status + '</td><td>' + esc(r.name) +
          '<div class="muted">' + esc(r.url) + '</div>' + title + '</td><td>' + esc(r.group === 'custom' ? 'свой' : 'станд.') +
          '</td><td>' + esc(r.http_status == null ? '—' : r.http_status) +
          '</td><td>' + detail + '</td><td>' + esc(r.latency_ms) + ' мс</td></tr>';
      }).join('');
      document.getElementById('rssResult').innerHTML =
        '<table><thead><tr><th>Статус</th><th>Источник</th><th>Тип</th><th>HTTP</th><th>Новости / ошибка</th><th>Время</th></tr></thead><tbody>' +
        rows + '</tbody></table>';
    }
  } catch (e) { showError('rssResult', e); }
  btn.disabled = false;
}
async function loadDb() {
  try {
    const d = await getJson('/api/db');
    let htmlOut = '<h3>Пользовательские источники (' + d.user_sources.length + ')</h3>';
    if (d.user_sources.length) {
      htmlOut += '<table><thead><tr><th>user_id</th><th>Название</th><th>URL</th><th>Создан</th></tr></thead><tbody>' +
        d.user_sources.map(r => '<tr><td>' + esc(r.user_id) + '</td><td>' + esc(r.source_name) +
          '</td><td>' + esc(r.source_url) + '</td><td>' + esc(r.created_at) + '</td></tr>').join('') +
        '</tbody></table>';
    } else { htmlOut += '<p class="muted">пусто</p>'; }

    const prefIds = Object.keys(d.user_preferences);
    htmlOut += '<h3>Настройки ленты (' + prefIds.length + ')</h3>';
    if (prefIds.length) {
      htmlOut += '<table><thead><tr><th>user_id</th><th>Режим</th><th>Макс.</th><th>Только топ</th><th>Тихие часы</th></tr></thead><tbody>' +
        prefIds.map(id => {
          const p = d.user_preferences[id];
          return '<tr><td>' + esc(id) + '</td><td>' + esc(p.delivery_mode) + '</td><td>' + esc(p.max_items_per_push) +
            '</td><td>' + (p.only_top_news ? 'да' : 'нет') + '</td><td>' +
            esc(String(p.quiet_hours.start).padStart(2, '0')) + ':00–' + esc(String(p.quiet_hours.end).padStart(2, '0')) + ':00</td></tr>';
        }).join('') + '</tbody></table>';
    } else { htmlOut += '<p class="muted">пусто</p>'; }

    htmlOut += '<h3>Группы бота (' + d.bot_groups.length + ')</h3>';
    htmlOut += d.bot_groups.length
      ? '<table><thead><tr><th>chat_id</th></tr></thead><tbody>' +
        d.bot_groups.map(g => '<tr><td>' + esc(g) + '</td></tr>').join('') + '</tbody></table>'
      : '<p class="muted">пусто</p>';
    document.getElementById('dbResult').innerHTML = htmlOut;
  } catch (e) { showError('dbResult', e); }
}
async function loadLogs() {
  try {
    const lines = document.getElementById('logLines').value;
    const data = await getJson('/api/logs?lines=' + encodeURIComponent(lines));
    const el = document.getElementById('logs');
    el.textContent = data.lines.length ? data.lines.join('\\n') : 'Лог пуст или файл не найден.';
    el.scrollTop = el.scrollHeight;
  } catch (e) {
    document.getElementById('logs').textContent = 'Ошибка: ' + (e.message || e);
  }
}
loadStatus();
loadLogs();
loadRecipients();
setInterval(loadStatus, 5000);
</script>
</body>
</html>
"""

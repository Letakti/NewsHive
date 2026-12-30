"""Формирование HTML-сообщений для Telegram. HTML собирается только здесь."""

from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone
from typing import Iterable
from urllib.parse import urlparse

try:
    from zoneinfo import ZoneInfo

    MSK_TZ = ZoneInfo("Europe/Moscow")
except Exception:  # pragma: no cover - fallback, если в системе нет tzdata
    MSK_TZ = timezone(timedelta(hours=3), name="MSK")

MAX_MESSAGE_LEN = 4096
SUMMARY_LIMIT = 200
BULLET_PREFIX = "▪️ "

_BATCH_HEADER_LIMIT = 80
_BATCH_SOURCE_LIMIT = 40
_BATCH_LINE_LIMIT = 650
_DIGEST_HEADER_LIMIT = 100
_DIGEST_SOURCE_LIMIT = 40
_STREAM_TITLE_LIMIT = 300
_STREAM_SOURCE_LIMIT = 100
_STREAM_LINK_LIMIT = 1500


def now_msk() -> datetime:
    return datetime.now(timezone.utc).astimezone(MSK_TZ)


def to_msk(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(MSK_TZ)


def format_msk_time(value) -> str:
    dt = to_msk(value)
    return dt.strftime("%H:%M") if dt else ""


def _one_line(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _escape(text, *, quote: bool = False) -> str:
    return html.escape("" if text is None else str(text), quote=quote)


def _escape_truncated(text, max_len: int) -> str:
    """Экранирует текст, укладывая результат (включая сущности) в max_len символов."""
    value = "" if text is None else str(text)
    if max_len <= 0:
        return ""
    out: list[str] = []
    used = 0
    truncated = False
    for ch in value:
        piece = html.escape(ch, quote=False)
        if used + len(piece) > max_len:
            truncated = True
            break
        out.append(piece)
        used += len(piece)
    if truncated:
        while out and used >= max_len:
            used -= len(out.pop())
        if used < max_len:
            out.append("…")
    return "".join(out)


def _truncate_text(text: str, limit: int) -> str:
    text = _one_line(text)
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return text[: limit - 1].rstrip() + "…"


def _safe_url(link) -> str:
    """Возвращает ссылку, если её безопасно вставить в href Telegram-разметки."""
    value = _one_line(link)
    if not value:
        return ""
    parsed = urlparse(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    return value


def _related_link_parts(related, *, limit: int = 4, max_piece_len: int = 400) -> list[str]:
    """HTML-ссылки на другие источники того же сюжета (безопасные и короткие)."""
    parts: list[str] = []
    for item in related or []:
        if not isinstance(item, dict):
            continue
        link = _safe_url(item.get("link"))
        if not link:
            continue
        safe_link = html.escape(link, quote=True)
        if len(safe_link) > 300:
            continue
        label_source = item.get("source") or item.get("title") or "Ещё"
        label = _escape_truncated(_one_line(label_source), 40)
        piece = f'<a href="{safe_link}">{label}</a>'
        if len(piece) > max_piece_len:
            continue
        parts.append(piece)
        if len(parts) >= limit:
            break
    return parts


def format_stream_news(item: dict, related=None) -> str:
    """Формат потока: жирный заголовок-ссылка, описание до 200 символов, «Источник · ЧЧ:ММ» (МСК).

    Если передан related (другие источники того же сюжета), в конец добавляется
    строка со ссылками на них — по-прежнему одно сообщение.
    """
    title = _escape_truncated(_one_line(item.get("title")) or "Без названия", _STREAM_TITLE_LIMIT)
    link = _safe_url(item.get("link"))
    safe_link = html.escape(link, quote=True) if link else ""
    if safe_link and len(safe_link) <= _STREAM_LINK_LIMIT:
        blocks = [f'<b><a href="{safe_link}">{title}</a></b>']
    else:
        blocks = [f"<b>{title}</b>"]

    summary = _truncate_text(str(item.get("summary") or ""), SUMMARY_LIMIT)
    if summary:
        blocks.append(html.escape(summary, quote=False))

    meta_parts: list[str] = []
    source = _one_line(item.get("source") or "")
    if source:
        meta_parts.append(_escape_truncated(source, _STREAM_SOURCE_LIMIT))
    time_str = format_msk_time(item.get("published"))
    if time_str:
        meta_parts.append(time_str)
    if meta_parts:
        blocks.append(" · ".join(meta_parts))

    base = "\n\n".join(blocks)
    if len(base) > MAX_MESSAGE_LEN:
        return base[:MAX_MESSAGE_LEN]

    parts = _related_link_parts(related)
    if parts:
        candidate = base + "\n\n🔗 Ещё по теме: " + " · ".join(parts)
        if len(candidate) <= MAX_MESSAGE_LEN:
            return candidate
    return base


def format_follow_match(item: dict, word: str, related=None) -> str:
    """Сообщение о совпадении по подписке на слово: шапка + обычная карточка новости."""
    safe_word = _escape_truncated(_one_line(word), 100)
    header = f"🔔 <b>Совпадение по слову «{safe_word}»</b>"
    body = format_stream_news(item)
    if related:
        with_related = format_stream_news(item, related=related)
        if len(header) + 2 + len(with_related) <= MAX_MESSAGE_LEN:
            body = with_related
    return f"{header}\n\n{body}"[:MAX_MESSAGE_LEN]


def _format_msk_datetime(value) -> str:
    dt = to_msk(value)
    return dt.strftime("%d.%m %H:%M") if dt else ""


def format_saved_news_messages(
    items: Iterable[dict], max_len: int = MAX_MESSAGE_LEN
) -> list[tuple[str, list[dict]]]:
    """Список сохранённых новостей: [(текст сообщения, элементы этого сообщения)].

    Возвращает куски, чтобы обработчик мог прикрепить к каждому сообщению кнопки удаления.
    """
    valid_items = [
        item
        for item in (items or [])
        if isinstance(item, dict) and (item.get("title") or item.get("link"))
    ]
    if not valid_items:
        return []

    header = "<b>💾 Сохранённые новости</b>"
    continuation_header = "<b>💾 Сохранённые новости</b> (продолжение)"
    chunks: list[tuple[str, list[dict]]] = []
    current_items: list[dict] = []
    current_text = header

    for item in valid_items:
        title_text = _one_line(item.get("title")) or "Без названия"
        title_html = _escape_truncated(title_text, 250)
        link = _safe_url(item.get("link"))
        safe_link = html.escape(link, quote=True) if link else ""
        if safe_link and len(safe_link) <= 800:
            line = f'▪️ <a href="{safe_link}">{title_html}</a>'
        else:
            line = f"▪️ {title_html}"

        meta_parts: list[str] = []
        source = _one_line(item.get("source") or "")
        if source:
            meta_parts.append(_escape_truncated(source, 60))
        saved_time = _format_msk_datetime(item.get("saved_at"))
        if saved_time:
            meta_parts.append(f"сохранено {saved_time}")
        if meta_parts:
            line += "\n   " + " · ".join(meta_parts)

        if current_items:
            candidate = current_text + "\n\n" + line
            if len(candidate) > max_len:
                chunks.append((current_text, current_items))
                current_items = [item]
                current_text = continuation_header + "\n\n" + line
            else:
                current_items.append(item)
                current_text = candidate
        else:
            current_items = [item]
            current_text = header + "\n\n" + line

    if current_items:
        chunks.append((current_text, current_items))
    return chunks


def _as_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _format_temperature(value) -> str:
    number = _as_float(value)
    if number is None:
        return ""
    rounded = round(number)
    return f"{rounded}°C"


def _format_rate_value(value) -> str:
    number = _as_float(value)
    if number is None:
        return ""
    return f"{number:.2f}".replace(".", ",") + " ₽"


def _format_rate_delta(value, previous) -> str:
    current = _as_float(value)
    old = _as_float(previous)
    if current is None or old is None:
        return ""
    diff = current - old
    if abs(diff) < 0.005:
        return " (без изменений)"
    sign = "+" if diff > 0 else "−"
    return f" ({sign}{abs(diff):.2f})".replace(".", ",")


def _morning_news_line(item: dict, max_len: int = 320) -> str:
    source = _one_line(item.get("source") or "")
    suffix = ""
    if source:
        suffix = f" · <i>{_escape_truncated(source, 30)}</i>"
    line = _fit_bullet_line(
        item.get("title"), item.get("link"), max(60, max_len - len(suffix)), None
    )
    return line + suffix


def format_morning_digest(
    news_items: Iterable[dict],
    *,
    city: str | None = None,
    weather: dict | None = None,
    rates: dict | None = None,
    now=None,
    title: str = "☀️ Доброе утро!",
) -> str:
    """Утренняя сводка: главное за ночь, погода (если есть) и курсы валют (если есть)."""
    current = to_msk(now) or now_msk()
    date_text = current.strftime("%d.%m")
    header = (
        f"<b>{_escape_truncated(_one_line(title), 80)}</b> · "
        f"<i>{date_text}</i>"
    )

    news_lines: list[str] = []
    for item in news_items or []:
        if not isinstance(item, dict):
            continue
        if not (item.get("title") or item.get("link")):
            continue
        news_lines.append(_morning_news_line(item, 320))
    if news_lines:
        news_section = "📰 <b>Главное за ночь</b>\n" + "\n".join(news_lines)
    else:
        news_section = "📰 <b>Главное за ночь</b>\nНовостей за ночь не нашлось."

    extra_sections: list[str] = []

    if isinstance(weather, dict):
        weather_parts: list[str] = []
        description = _escape_truncated(
            _one_line(weather.get("description") or "Погода"), 60
        )
        temperature = _format_temperature(weather.get("temperature"))
        apparent = _format_temperature(weather.get("apparent"))
        if temperature:
            main_line = f"{description}, <b>{temperature}</b>"
            if apparent:
                main_line += f" (ощущается как {apparent})"
        else:
            main_line = description
        weather_parts.append(main_line)

        details: list[str] = []
        wind = _as_float(weather.get("wind_speed"))
        if wind is not None:
            details.append(f"ветер {round(wind)} м/с")
        temp_max = _format_temperature(weather.get("temp_max"))
        temp_min = _format_temperature(weather.get("temp_min"))
        if temp_max and temp_min:
            details.append(f"днём {temp_max}, ночью {temp_min}")
        elif temp_max:
            details.append(f"днём до {temp_max}")
        if details:
            weather_parts.append(", ".join(details))

        city_text = _escape_truncated(_one_line(city or ""), 60)
        weather_header = "🌤 <b>Погода"
        if city_text:
            weather_header += f" · {city_text}"
        weather_header += "</b>"
        extra_sections.append(weather_header + "\n" + "\n".join(weather_parts))

    if isinstance(rates, dict):
        rate_lines: list[str] = []
        for code, label in (("usd", "USD"), ("eur", "EUR")):
            entry = rates.get(code)
            if not isinstance(entry, dict):
                continue
            value = _as_float(entry.get("value"))
            if value is None:
                continue
            line = f"<b>{label}</b>: {_format_rate_value(value)}"
            line += _format_rate_delta(value, entry.get("previous"))
            rate_lines.append(line)
        if rate_lines:
            extra_sections.append(
                "💱 <b>Курсы валют ЦБ РФ</b>\n" + "\n".join(rate_lines)
            )

    footer = "<i>Настроить сводку: /morning</i>"
    while news_lines:
        blocks = [header, news_section, *extra_sections, footer]
        text = "\n\n".join(blocks)
        if len(text) <= MAX_MESSAGE_LEN:
            return text
        news_lines.pop()
        if news_lines:
            news_section = "📰 <b>Главное за ночь</b>\n" + "\n".join(news_lines)
        else:
            news_section = "📰 <b>Главное за ночь</b>\nНовостей за ночь не нашлось."
    return "\n\n".join([header, news_section, *extra_sections, footer])[:MAX_MESSAGE_LEN]


def format_help_text() -> str:
    """Текст /help со всеми пользовательскими командами."""
    return (
        "📜 <b>Доступные команды</b>\n\n"
        "📰 <b>Новости</b>\n"
        "/news — случайные новости\n"
        "/top — основные новости\n"
        "/sources — управление источниками: бот сам найдёт RSS по адресу сайта\n"
        "/saved — сохранённые новости\n\n"
        "🔔 <b>Слежение за словами</b>\n"
        "/follow слово — следить за словом в новостях\n"
        "/unfollow слово — убрать подписку\n"
        "/mute слово — скрыть слово из рассылки\n"
        "/unmute слово — вернуть слово\n"
        "/follows — показать подписки и стоп-слова\n\n"
        "☀️ <b>Утренняя сводка</b>\n"
        "/morning — включить и настроить: главное за ночь, погода, курсы валют\n\n"
        "🔎 <b>Поиск в любом чате</b>\n"
        "Напишите @newshiverubot и запрос — выберите новость, чтобы отправить её в чат.\n\n"
        "⚙️ Авторассылка, расписание и тихие часы — кнопка «⚙️ Настройки ленты».\n"
        "💾 Сохранить новость — кнопка «Сохранить» под новостью в ленте."
    )


def format_morning_settings_text(settings: dict | None) -> str:
    data = settings or {}
    enabled = "включена" if data.get("enabled") else "выключена"
    weather = "включена" if data.get("weather_enabled") else "выключена"
    currency = "включена" if data.get("currency_enabled") else "выключена"
    city = _escape_truncated(_one_line(data.get("city") or "не выбран"), 80)
    return (
        "☀️ <b>Утренняя сводка</b>\n\n"
        f"Сводка: <b>{enabled}</b>\n"
        f"Город: <b>{city}</b>\n"
        f"Погода: <b>{weather}</b>\n"
        f"Курсы валют: <b>{currency}</b>\n\n"
        "Раз в день утром по Москве бот присылает главное за ночь. "
        "Погоду и курсы валют можно включить по желанию — они берутся "
        "из бесплатных источников (Open-Meteo и ЦБ РФ).\n"
        "Выберите, что изменить:"
    )


def format_inline_news(item: dict) -> dict:
    """Данные для инлайн-результата: простой текст заголовка/описания и HTML-карточка."""
    title = _truncate_text(_one_line(item.get("title")) or "Без названия", 100)
    source = _truncate_text(_one_line(item.get("source") or ""), 40)
    summary = _truncate_text(str(item.get("summary") or ""), 100)
    if source and summary:
        description = f"{source} — {summary}"
    elif source:
        description = source
    elif summary:
        description = summary
    else:
        description = "Без описания"
    related = item.get("related")
    return {
        "title": title,
        "description": _truncate_text(_one_line(description), 128),
        "message_text": format_stream_news(item, related=related),
    }


def format_morning_city_saved_text(settings: dict | None) -> str:
    data = settings or {}
    city = _escape_truncated(_one_line(data.get("city") or ""), 80)
    return f"✅ Город сохранён: <b>{city}</b>.\n\n" + format_morning_settings_text(data)


def _related_suffix(related, budget: int) -> str:
    if not related or budget <= 0:
        return ""
    parts: list[str] = []
    for piece in _related_link_parts(related, limit=3, max_piece_len=max(60, budget)):
        candidate_parts = parts + [piece]
        candidate = " (" + ", ".join(candidate_parts) + ")"
        if len(candidate) <= budget:
            parts = candidate_parts
    if not parts:
        return ""
    return " (" + ", ".join(parts) + ")"


def _fit_bullet_line(title, link, max_len: int, related=None) -> str:
    title_text = _one_line(title) or "Без названия"
    link_text = _safe_url(link)
    max_len = max(40, max_len)

    if link_text:
        safe_link = html.escape(link_text, quote=True)
        open_tag = f'<a href="{safe_link}">'
        close_tag = "</a>"
        available = max_len - len(BULLET_PREFIX) - len(open_tag) - len(close_tag)
        suffix = _related_suffix(related, available - 10)
        available -= len(suffix)
        if available >= 10:
            return (
                f"{BULLET_PREFIX}{open_tag}"
                f"{_escape_truncated(title_text, available)}{close_tag}{suffix}"
            )

    available = max_len - len(BULLET_PREFIX)
    return BULLET_PREFIX + _escape_truncated(title_text, available)


def _group_by_source(items: Iterable[dict]) -> list[tuple[str, list[dict]]]:
    order: list[str] = []
    groups: dict[str, list[dict]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        source = _one_line(item.get("source") or "") or "Без источника"
        if source not in groups:
            groups[source] = []
            order.append(source)
        groups[source].append(item)
    return [(source, groups[source]) for source in order]


def format_news_batch(items: Iterable[dict], title: str = "🗞 Новости") -> str:
    """Ручные выдачи и пагинация: группировка по источникам, «▪️ заголовок-ссылка», без нумерации."""
    valid_items = [item for item in items if isinstance(item, dict)]
    header = f"<b>{_escape_truncated(_one_line(title), _BATCH_HEADER_LIMIT)}</b>"
    if not valid_items:
        return header

    groups = [[source, list(group_items)] for source, group_items in _group_by_source(valid_items)]
    count = len(valid_items)
    line_limit = min(
        _BATCH_LINE_LIMIT,
        max(120, (MAX_MESSAGE_LEN - len(header) - 20) // max(1, count) - 55),
    )

    while True:
        sections: list[str] = []
        for source, group_items in groups:
            lines = [f"<b>{_escape_truncated(source, _BATCH_SOURCE_LIMIT)}</b>"]
            for item in group_items:
                lines.append(
                    _fit_bullet_line(
                        item.get("title"), item.get("link"), line_limit, item.get("related")
                    )
                )
            sections.append("\n".join(lines))
        text = header + ("\n\n" + "\n\n".join(sections) if sections else "")
        if len(text) <= MAX_MESSAGE_LEN:
            return text
        if line_limit > 60:
            line_limit = max(
                60,
                line_limit - max(20, (len(text) - MAX_MESSAGE_LEN) // max(1, count) + 10),
            )
            continue
        # Даже минимальные строки не помещаются — убираем последнюю новость целиком,
        # чтобы не обрезать HTML-теги посередине.
        groups[-1][1].pop()
        if not groups[-1][1]:
            groups.pop()


def format_digest_messages(
    items: Iterable[dict],
    title: str = "🗞 Дайджест новостей",
    max_len: int = MAX_MESSAGE_LEN,
) -> list[str]:
    """Дайджест/топ: группировка по источникам, «▪️ заголовок-ссылка», без нумерации; режет по лимиту."""
    valid_items = [item for item in items if isinstance(item, dict)]
    if not valid_items:
        return []

    header = f"<b>{_escape_truncated(_one_line(title), _DIGEST_HEADER_LIMIT)}</b>"
    continuation_header = f"<b>{_escape_truncated(_one_line(title), _DIGEST_HEADER_LIMIT)}</b> (продолжение)"
    source_header_max = _DIGEST_SOURCE_LIMIT + len("<b></b>")
    # Каждая строка гарантированно помещается в пустое сообщение вместе с заголовками.
    max_line_len = max(80, max_len - len(continuation_header) - source_header_max - 10)

    messages: list[str] = []
    current_text = header
    current_sources: set[str] = set()

    for source, group_items in _group_by_source(valid_items):
        source_line = f"<b>{_escape_truncated(source, _DIGEST_SOURCE_LIMIT)}</b>"
        for item in group_items:
            line = _fit_bullet_line(
                item.get("title"), item.get("link"), max_line_len, item.get("related")
            )
            if source in current_sources:
                candidate = current_text + "\n" + line
            else:
                candidate = current_text + "\n\n" + source_line + "\n" + line

            if len(candidate) > max_len:
                messages.append(current_text)
                current_text = continuation_header + "\n\n" + source_line + "\n" + line
                current_sources = {source}
            else:
                current_text = candidate
                current_sources.add(source)

    if current_text:
        messages.append(current_text)
    return messages

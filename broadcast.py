"""Рассылка сообщений из веб-панели: редактор текста, получатели и отправка через бота."""

from __future__ import annotations

import asyncio
import html
import re
from urllib.parse import urlparse

from aiogram import Bot

from config import ADMIN_IDS
from logger import logger
import storage.db as db

MAX_TEXT_LEN = 4096

_INLINE_RE = re.compile(
    r"`(?P<code>[^`\n]+)`"
    r"|\[(?P<link_text>[^\]\n]+)\]\((?P<link_url>https?://[^\s)]+)\)"
    r"|\*\*(?P<bold>[^\n]+?)\*\*"
    r"|\*(?P<italic>[^*\n]+?)\*"
)


class BroadcastValidationError(ValueError):
    """Ошибка валидации текста или аудитории рассылки."""


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def _esc_attr(text: str) -> str:
    return html.escape(text, quote=True)


def _format_inline(text: str) -> str:
    parts: list[str] = []
    pos = 0
    for match in _INLINE_RE.finditer(text):
        parts.append(_esc(text[pos:match.start()]))
        if match.group("code") is not None:
            parts.append(f"<code>{_esc(match.group('code'))}</code>")
        elif match.group("link_text") is not None:
            url = match.group("link_url")
            parsed = urlparse(url)
            if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
                parts.append(
                    f'<a href="{_esc_attr(url)}">{_esc(match.group("link_text"))}</a>'
                )
            else:
                parts.append(_esc(match.group(0)))
        elif match.group("bold") is not None:
            parts.append(f"<b>{_esc(match.group('bold'))}</b>")
        else:
            parts.append(f"<i>{_esc(match.group('italic'))}</i>")
        pos = match.end()
    parts.append(_esc(text[pos:]))
    return "".join(parts)


def editor_to_telegram_html(text: str) -> str:
    """Преобразует простую Markdown-разметку редактора в безопасный Telegram HTML."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    out: list[str] = []
    quote_lines: list[str] = []

    def flush_quote() -> None:
        if quote_lines:
            inner = "\n".join(_format_inline(line) for line in quote_lines)
            out.append(f"<blockquote>{inner}</blockquote>")
            quote_lines.clear()

    for line in lines:
        if line.startswith(">"):
            content = line[1:]
            if content.startswith(" "):
                content = content[1:]
            quote_lines.append(content)
        else:
            flush_quote()
            out.append(_format_inline(line))
    flush_quote()
    return "\n".join(out)


def validate_broadcast_text(text) -> tuple[str, str]:
    if not isinstance(text, str):
        raise BroadcastValidationError("Текст сообщения должен быть строкой.")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise BroadcastValidationError("Введите текст сообщения.")
    if len(normalized) > MAX_TEXT_LEN:
        raise BroadcastValidationError(
            f"Текст длиннее {MAX_TEXT_LEN} символов ({len(normalized)})."
        )
    return normalized, editor_to_telegram_html(normalized)


def _id_sort_key(value: str):
    return (0, int(value)) if value.lstrip("-").isdigit() else (1, str(value))


def _admin_ids() -> list[str]:
    return sorted(
        {str(item).strip() for item in ADMIN_IDS if str(item).strip()},
        key=_id_sort_key,
    )


async def resolve_recipients(audience: str) -> list[str]:
    if audience == "all":
        return sorted(await db.get_all_user_ids(), key=_id_sort_key)
    if audience == "admins":
        return _admin_ids()
    raise BroadcastValidationError("Неизвестная аудитория рассылки.")


async def get_recipient_stats() -> dict:
    all_ids = sorted(await db.get_all_user_ids(), key=_id_sort_key)
    admin_ids = _admin_ids()
    return {
        "all": {"count": len(all_ids), "ids": all_ids},
        "admins": {"count": len(admin_ids), "ids": admin_ids},
    }


async def send_broadcast(
    bot: Bot,
    text: str,
    audience: str,
    *,
    delay: float = 0.05,
) -> dict:
    """Отправляет текст получателям выбранной аудитории и возвращает отчёт по каждому."""
    _, html_text = validate_broadcast_text(text)
    recipients = await resolve_recipients(audience)
    results: list[dict] = []
    sent = 0
    failed = 0

    for index, chat_id in enumerate(recipients):
        try:
            await bot.send_message(chat_id=chat_id, text=html_text, parse_mode="HTML")
            results.append({"chat_id": chat_id, "ok": True, "error": None})
            sent += 1
        except Exception as exc:
            error = (str(exc) or type(exc).__name__)[:300]
            results.append({"chat_id": chat_id, "ok": False, "error": error})
            failed += 1
            logger.error(f"Рассылка: не удалось отправить {chat_id}: {error}")
        if delay and index < len(recipients) - 1:
            await asyncio.sleep(delay)

    logger.info(
        f"Рассылка ({audience}): отправлено {sent} из {len(recipients)}, ошибок {failed}"
    )
    return {
        "ok": True,
        "audience": audience,
        "total": len(recipients),
        "sent": sent,
        "failed": failed,
        "results": results,
    }

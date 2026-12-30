"""Безопасные HTTP-запросы для пользовательских ссылок: защита от SSRF.

Перед каждым запросом (включая каждый редирект) проверяем схему, хост и все
DNS-адреса. Локальные, приватные, служебные и зарезервированные адреса
запрещены. Соединение идёт через resolver, прибитый к уже проверенным IP,
чтобы адрес не мог подмениться между проверкой и подключением.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlparse

import aiohttp

MAX_REDIRECTS = 5
MAX_RESPONSE_BYTES = 1024 * 1024
FETCH_TIMEOUT_SECONDS = 10.0
USER_AGENT = "NewsHiveBot/1.0"
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}


class UnsafeUrlError(ValueError):
    """Ссылка ведёт на недопустимый (локальный/внутренний) адрес или имеет опасную схему."""


class SafeFetchError(Exception):
    """Не удалось безопасно загрузить страницу."""


def _parse_ip(value) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    text = str(value or "").strip()
    if "%" in text:  # IPv6 zone id
        text = text.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip


def is_forbidden_ip(value) -> bool:
    """True, если адрес не публичный (или не удалось распознать IP)."""
    ip = _parse_ip(value)
    if ip is None:
        return True
    return not ip.is_global or bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def ensure_public_addresses(addresses) -> list[str]:
    values = [str(address).strip() for address in (addresses or []) if str(address).strip()]
    if not values:
        raise UnsafeUrlError("Не удалось определить адрес сайта")
    unique: list[str] = []
    for value in values:
        if value in unique:
            continue
        if is_forbidden_ip(value):
            raise UnsafeUrlError("Локальные и внутренние адреса запрещены")
        unique.append(value)
    return unique


def _parse_url(url: str):
    raw = str(url or "").strip()
    if not raw:
        raise UnsafeUrlError("Пустая ссылка")
    try:
        parsed = urlparse(raw)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"}:
            raise UnsafeUrlError("Можно использовать только ссылки http:// или https://")
        if parsed.username or parsed.password:
            raise UnsafeUrlError("Ссылки с логином и паролем не поддерживаются")
        host = (parsed.hostname or "").rstrip(".").lower()
        if not host:
            raise UnsafeUrlError("В ссылке не указан адрес сайта")
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise UnsafeUrlError("Некорректная ссылка") from exc

    if (
        host == "localhost"
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        raise UnsafeUrlError("Локальные и внутренние адреса запрещены")
    if not (1 <= port <= 65535):
        raise UnsafeUrlError("Некорректный порт в ссылке")
    return parsed, host, port, raw


async def _lookup_host(host: str, port: int):
    loop = asyncio.get_running_loop()
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except Exception:
        ascii_host = host
    return await loop.getaddrinfo(ascii_host, port, type=socket.SOCK_STREAM)


async def resolve_public_addresses(host: str, port: int = 80) -> list[str]:
    """Резолвит хост и убеждается, что все его адреса публичные."""
    text = str(host or "").rstrip(".").lower()
    literal = _parse_ip(text)
    if literal is not None:
        return ensure_public_addresses([str(literal)])
    try:
        infos = await _lookup_host(text, port)
    except (socket.gaierror, OSError, UnicodeError) as exc:
        raise UnsafeUrlError("Не удалось проверить адрес сайта") from exc
    addresses = []
    for info in infos or []:
        try:
            sockaddr = info[4]
            addresses.append(str(sockaddr[0]))
        except (IndexError, TypeError):
            continue
    return ensure_public_addresses(addresses)


async def validate_public_url(url: str) -> str:
    """Проверяет ссылку и возвращает её в исходном виде, если она безопасна."""
    parsed, host, port, raw = _parse_url(url)
    await resolve_public_addresses(host, port)
    return raw


class _PinnedResolver(aiohttp.abc.AbstractResolver):
    """Отдаёт aiohttp только заранее проверенные IP-адреса для одного хоста."""

    def __init__(self, host: str, addresses: list[str]) -> None:
        self._host = str(host).rstrip(".").lower()
        self._addresses = list(addresses)

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ):
        normalized = str(host).rstrip(".").lower()
        if normalized != self._host:
            try:
                ascii_host = self._host.encode("idna").decode("ascii")
            except Exception:
                ascii_host = self._host
            if normalized != ascii_host:
                raise OSError("Resolver is pinned to another host")
        results = []
        for address in self._addresses:
            ip = ipaddress.ip_address(address)
            results.append(
                {
                    "hostname": host,
                    "host": str(ip),
                    "port": port,
                    "family": socket.AF_INET6 if ip.version == 6 else socket.AF_INET,
                    "proto": socket.IPPROTO_TCP,
                    "flags": 0,
                }
            )
        return results

    async def close(self) -> None:
        return None


def _make_connector(host: str, addresses: list[str]):
    resolver = _PinnedResolver(host, addresses)
    return aiohttp.TCPConnector(
        resolver=resolver,
        use_dns_cache=False,
        ttl_dns_cache=0,
        force_close=True,
    )


async def fetch_public_url(
    url: str,
    *,
    max_bytes: int = MAX_RESPONSE_BYTES,
    timeout: float = FETCH_TIMEOUT_SECONDS,
    max_redirects: int = MAX_REDIRECTS,
) -> tuple[str, str, str]:
    """Загружает страницу, проверяя безопасность каждого URL и каждого редиректа.

    Возвращает (итоговый_url, текст, content_type). Бросает UnsafeUrlError для
    недопустимых адресов и SafeFetchError для сетевых/HTTP-ошибок.
    """
    current_url = str(url or "").strip()
    client_timeout = aiohttp.ClientTimeout(total=timeout)

    for redirect_index in range(max_redirects + 1):
        parsed, host, port, current_url = _parse_url(current_url)
        addresses = ensure_public_addresses(await resolve_public_addresses(host, port))
        connector = _make_connector(host, addresses)
        try:
            async with aiohttp.ClientSession(
                timeout=client_timeout, connector=connector
            ) as session:
                async with session.get(
                    current_url,
                    allow_redirects=False,
                    headers={"User-Agent": USER_AGENT},
                ) as response:
                    status = int(response.status)
                    if status in _REDIRECT_STATUSES:
                        location = str(response.headers.get("Location") or "").strip()
                        if not location:
                            raise SafeFetchError("Сервер вернул редирект без адреса")
                        if redirect_index >= max_redirects:
                            raise SafeFetchError("Слишком много редиректов")
                        current_url = urljoin(current_url, location)
                        continue
                    if status != 200:
                        raise SafeFetchError(f"Сайт ответил кодом {status}")
                    content_type = str(response.headers.get("Content-Type") or "")
                    text = await response.text(errors="replace")
        except (UnsafeUrlError, SafeFetchError):
            raise
        except Exception as exc:
            raise SafeFetchError(f"Не удалось загрузить сайт: {exc}") from exc

        if len(text.encode("utf-8", errors="ignore")) > max_bytes:
            raise SafeFetchError("Ответ сайта слишком большой")
        return current_url, text, content_type

    raise SafeFetchError("Слишком много редиректов")

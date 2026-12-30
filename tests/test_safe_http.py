import socket
import unittest
from unittest.mock import AsyncMock, patch

import safe_http


class FakeResponse:
    def __init__(self, status: int = 200, text: str = "", headers=None) -> None:
        self.status = status
        self._text = text
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def text(self, errors="replace"):
        return self._text


class FakeSession:
    responses: list = []
    calls: list = []

    def __init__(self, timeout=None, connector=None) -> None:
        self.timeout = timeout
        self.connector = connector

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, **kwargs):
        FakeSession.calls.append((url, kwargs))
        if not FakeSession.responses:
            raise AssertionError("unexpected HTTP request")
        response = FakeSession.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class ForbiddenIpTests(unittest.TestCase):
    def test_local_private_and_service_addresses_are_forbidden(self) -> None:
        forbidden = [
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "0.0.0.0",
            "100.64.0.1",
            "224.0.0.1",
            "::1",
            "fc00::1",
            "fe80::1",
            "::",
            "::ffff:127.0.0.1",
            "not-an-ip",
            "",
        ]
        for address in forbidden:
            with self.subTest(address=address):
                self.assertTrue(safe_http.is_forbidden_ip(address))

    def test_public_addresses_are_allowed(self) -> None:
        for address in [
            "8.8.8.8",
            "93.184.216.34",
            "2606:4700:4700::1111",
            "::ffff:8.8.8.8",
        ]:
            with self.subTest(address=address):
                self.assertFalse(safe_http.is_forbidden_ip(address))

    def test_ensure_public_addresses_rejects_mixed_and_empty(self) -> None:
        self.assertEqual(
            safe_http.ensure_public_addresses(["8.8.8.8", "8.8.8.8", "1.1.1.1"]),
            ["8.8.8.8", "1.1.1.1"],
        )
        with self.assertRaises(safe_http.UnsafeUrlError):
            safe_http.ensure_public_addresses([])
        with self.assertRaises(safe_http.UnsafeUrlError):
            safe_http.ensure_public_addresses(["8.8.8.8", "192.168.0.1"])


class UrlValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_url_is_validated_and_returned(self) -> None:
        with patch.object(
            safe_http, "resolve_public_addresses", AsyncMock(return_value=["93.184.216.34"])
        ) as resolve_mock:
            result = await safe_http.validate_public_url("https://example.com/page")
        self.assertEqual(result, "https://example.com/page")
        resolve_mock.assert_awaited_once_with("example.com", 443)

    async def test_dangerous_schemes_hosts_and_userinfo_are_rejected(self) -> None:
        bad_urls = [
            "",
            "ftp://example.com/rss",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "http://localhost/",
            "http://localhost./",
            "http://api.localhost/",
            "http://printer.local/",
            "http://service.internal/",
            "https://user:pass@example.com/",
            "https://example.com:99999/",
            "http:///nohost",
        ]
        with patch.object(safe_http, "resolve_public_addresses", AsyncMock()) as resolve_mock:
            for url in bad_urls:
                with self.subTest(url=url):
                    with self.assertRaises(safe_http.UnsafeUrlError):
                        await safe_http.validate_public_url(url)
        resolve_mock.assert_not_awaited()

    async def test_ip_literals_are_checked_without_dns(self) -> None:
        with patch.object(safe_http, "_lookup_host", AsyncMock()) as lookup_mock:
            with self.assertRaises(safe_http.UnsafeUrlError):
                await safe_http.validate_public_url("http://127.0.0.1/rss")
            with self.assertRaises(safe_http.UnsafeUrlError):
                await safe_http.validate_public_url("http://[::1]/rss")
            with self.assertRaises(safe_http.UnsafeUrlError):
                await safe_http.validate_public_url("http://169.254.169.254/latest")
            self.assertEqual(
                await safe_http.validate_public_url("https://8.8.8.8/feed"), "https://8.8.8.8/feed"
            )
        lookup_mock.assert_not_awaited()

    async def test_resolve_checks_all_dns_addresses(self) -> None:
        infos = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ]
        with patch.object(safe_http, "_lookup_host", AsyncMock(return_value=infos)):
            self.assertEqual(
                await safe_http.resolve_public_addresses("Example.COM.", 443),
                ["93.184.216.34"],
            )

        mixed = infos + [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ]
        with patch.object(safe_http, "_lookup_host", AsyncMock(return_value=mixed)):
            with self.assertRaises(safe_http.UnsafeUrlError):
                await safe_http.resolve_public_addresses("example.com", 443)

        mapped = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:10.0.0.1", 443, 0, 0))]
        with patch.object(safe_http, "_lookup_host", AsyncMock(return_value=mapped)):
            with self.assertRaises(safe_http.UnsafeUrlError):
                await safe_http.resolve_public_addresses("example.com", 443)

        with patch.object(
            safe_http, "_lookup_host", AsyncMock(side_effect=socket.gaierror("fail"))
        ):
            with self.assertRaises(safe_http.UnsafeUrlError):
                await safe_http.resolve_public_addresses("unknown.invalid", 443)


class PinnedResolverTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolver_returns_only_pinned_addresses(self) -> None:
        resolver = safe_http._PinnedResolver(
            "Example.COM.", ["93.184.216.34", "2606:4700:4700::1111"]
        )
        results = await resolver.resolve("example.com", 443)
        self.assertEqual([item["host"] for item in results], ["93.184.216.34", "2606:4700:4700::1111"])
        self.assertEqual(results[0]["family"], socket.AF_INET)
        self.assertEqual(results[1]["family"], socket.AF_INET6)
        self.assertEqual(results[0]["port"], 443)
        self.assertEqual(results[0]["hostname"], "example.com")
        with self.assertRaises(OSError):
            await resolver.resolve("other.example", 443)
        self.assertIsNone(await resolver.close())

    async def test_resolver_accepts_idna_form(self) -> None:
        resolver = safe_http._PinnedResolver("пример.рф", ["93.184.216.34"])
        results = await resolver.resolve("xn--e1afmkfd.xn--p1ai", 80)
        self.assertEqual(results[0]["host"], "93.184.216.34")


class FetchPublicUrlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        FakeSession.responses = []
        FakeSession.calls = []

    def _patch_session(self, responses=None):
        FakeSession.responses = list(responses or [])
        return patch.object(safe_http.aiohttp, "ClientSession", FakeSession)

    async def test_fetches_public_page_without_redirects(self) -> None:
        response = FakeResponse(
            200, text="<html>ok</html>", headers={"Content-Type": "text/html; charset=utf-8"}
        )
        with self._patch_session([response]), patch.object(
            safe_http, "_make_connector", return_value="connector"
        ) as connector_mock, patch.object(
            safe_http, "resolve_public_addresses", AsyncMock(return_value=["93.184.216.34"])
        ):
            final_url, text, content_type = await safe_http.fetch_public_url(
                "https://example.com/page"
            )

        self.assertEqual(final_url, "https://example.com/page")
        self.assertEqual(text, "<html>ok</html>")
        self.assertEqual(content_type, "text/html; charset=utf-8")
        connector_mock.assert_called_once_with("example.com", ["93.184.216.34"])
        self.assertEqual(len(FakeSession.calls), 1)
        called_url, kwargs = FakeSession.calls[0]
        self.assertEqual(called_url, "https://example.com/page")
        self.assertFalse(kwargs["allow_redirects"])
        self.assertIn("User-Agent", kwargs["headers"])

    async def test_follows_public_redirect_after_revalidation(self) -> None:
        responses = [
            FakeResponse(302, headers={"Location": "https://cdn.example.org/feed.xml"}),
            FakeResponse(
                200,
                text="<rss/>",
                headers={"Content-Type": "application/rss+xml; charset=utf-8"},
            ),
        ]
        with self._patch_session(responses), patch.object(
            safe_http, "_make_connector", return_value="connector"
        ) as connector_mock, patch.object(
            safe_http, "resolve_public_addresses", AsyncMock(return_value=["93.184.216.34"])
        ) as resolve_mock:
            final_url, text, content_type = await safe_http.fetch_public_url(
                "https://example.com/"
            )

        self.assertEqual(final_url, "https://cdn.example.org/feed.xml")
        self.assertEqual(text, "<rss/>")
        self.assertEqual(content_type, "application/rss+xml; charset=utf-8")
        self.assertEqual(
            [call[0] for call in FakeSession.calls],
            ["https://example.com/", "https://cdn.example.org/feed.xml"],
        )
        self.assertEqual(resolve_mock.await_count, 2)
        self.assertEqual(connector_mock.call_count, 2)

    async def test_redirect_to_localhost_or_private_ip_is_blocked(self) -> None:
        for target in (
            "http://127.0.0.1/admin",
            "http://localhost:8080/secret",
            "http://169.254.169.254/latest/meta-data",
            "http://[::1]/",
            "file:///etc/passwd",
        ):
            with self.subTest(target=target):
                FakeSession.calls = []
                public_lookup = [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
                ]
                with self._patch_session(
                    [FakeResponse(302, headers={"Location": target}), FakeResponse(200, text="SECRET")]
                ), patch.object(
                    safe_http, "_make_connector", return_value="connector"
                ), patch.object(
                    safe_http, "_lookup_host", AsyncMock(return_value=public_lookup)
                ) as lookup_mock:
                    with self.assertRaises(safe_http.UnsafeUrlError):
                        await safe_http.fetch_public_url("https://example.com/")

                self.assertEqual(len(FakeSession.calls), 1)
                self.assertEqual(FakeSession.calls[0][0], "https://example.com/")
                lookup_mock.assert_awaited_once()

    async def test_redirect_to_hostname_resolving_to_private_ip_is_blocked(self) -> None:
        with self._patch_session(
            [
                FakeResponse(302, headers={"Location": "http://internal.example/feed"}),
                FakeResponse(200, text="SECRET"),
            ]
        ), patch.object(safe_http, "_make_connector", return_value="connector") as connector_mock, patch.object(
            safe_http,
            "resolve_public_addresses",
            AsyncMock(side_effect=[["93.184.216.34"], ["10.0.0.7"]]),
        ):
            with self.assertRaises(safe_http.UnsafeUrlError):
                await safe_http.fetch_public_url("https://example.com/")

        self.assertEqual(len(FakeSession.calls), 1)
        connector_mock.assert_called_once()

    async def test_redirect_limit_and_missing_location(self) -> None:
        with self._patch_session(
            [
                FakeResponse(302, headers={"Location": "/a"}),
                FakeResponse(302, headers={"Location": "/b"}),
            ]
        ), patch.object(safe_http, "_make_connector", return_value="connector"), patch.object(
            safe_http,
            "resolve_public_addresses",
            AsyncMock(return_value=["93.184.216.34"]),
        ):
            with self.assertRaises(safe_http.SafeFetchError):
                await safe_http.fetch_public_url("https://example.com/", max_redirects=1)

        with self._patch_session([FakeResponse(302, headers={})]), patch.object(
            safe_http, "_make_connector", return_value="connector"
        ), patch.object(
            safe_http,
            "resolve_public_addresses",
            AsyncMock(return_value=["93.184.216.34"]),
        ):
            with self.assertRaises(safe_http.SafeFetchError):
                await safe_http.fetch_public_url("https://example.com/")

    async def test_http_error_network_error_and_size_limit(self) -> None:
        common = (
            patch.object(safe_http, "_make_connector", return_value="connector"),
            patch.object(
                safe_http,
                "resolve_public_addresses",
                AsyncMock(return_value=["93.184.216.34"]),
            ),
        )
        with self._patch_session([FakeResponse(404, text="nope")]), common[0], common[1]:
            with self.assertRaises(safe_http.SafeFetchError) as ctx:
                await safe_http.fetch_public_url("https://example.com/")
        self.assertIn("404", str(ctx.exception))

        with self._patch_session([OSError("network")]), patch.object(
            safe_http, "_make_connector", return_value="connector"
        ), patch.object(
            safe_http,
            "resolve_public_addresses",
            AsyncMock(return_value=["93.184.216.34"]),
        ):
            with self.assertRaises(safe_http.SafeFetchError):
                await safe_http.fetch_public_url("https://example.com/")

        with self._patch_session([FakeResponse(200, text="123456")]), patch.object(
            safe_http, "_make_connector", return_value="connector"
        ), patch.object(
            safe_http,
            "resolve_public_addresses",
            AsyncMock(return_value=["93.184.216.34"]),
        ):
            with self.assertRaises(safe_http.SafeFetchError):
                await safe_http.fetch_public_url("https://example.com/", max_bytes=5)

    async def test_unsafe_initial_url_never_opens_session(self) -> None:
        with patch.object(
            safe_http.aiohttp,
            "ClientSession",
            side_effect=AssertionError("session must not be opened"),
        ):
            with self.assertRaises(safe_http.UnsafeUrlError):
                await safe_http.fetch_public_url("http://127.0.0.1/rss")
        self.assertEqual(FakeSession.calls, [])


if __name__ == "__main__":
    unittest.main()

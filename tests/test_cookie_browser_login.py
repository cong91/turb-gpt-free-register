from __future__ import annotations

import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from core import cookie_browser_login
from core.browser_profile import BrowserProfileSession
from core.browser_session_cookies import apply_browser_cookies, clear_browser_cookies
from webui.app import _compact_account_for_list, create_app

_SAMPLE_COOKIES = [
    {
        "name": "__Secure-next-auth.session-token",
        "value": "secret-session-value",
        "domain": "chatgpt.com",
        "path": "/",
        "secure": True,
        "httpOnly": True,
        "sameSite": "lax",
        "expires": 1893456000.0,
    },
    {
        "name": "oai-did",
        "value": "device-id-123",
        "domain": ".chatgpt.com",
        "path": "/",
        "secure": False,
        "httpOnly": False,
        "sameSite": "no_restriction",
    },
    {
        "name": "ignored_third_party",
        "value": "nope",
        "domain": "evil.example.com",
        "path": "/",
    },
]


class _FakePlaywrightPage:
    def __init__(self, context: _FakePlaywrightContext) -> None:
        self._context = context
        self.wait_calls: list[int] = []
        self.close_after_pump = False

    def wait_for_timeout(self, ms: int) -> None:
        self.wait_calls.append(ms)
        if self.close_after_pump:
            self._context.pages = []
            raise RuntimeError("TargetClosedError")


class _FakePlaywrightContext:
    def __init__(self, *, fail_batch: bool = False) -> None:
        self.fail_batch = fail_batch
        self.added: list[dict] = []
        self.cleared = False
        self.page = _FakePlaywrightPage(self)
        self.pages = [self.page]

    def add_cookies(self, cookies: list[dict]) -> None:
        if self.fail_batch and len(cookies) > 1:
            raise RuntimeError("batch rejected")
        self.added.extend(cookies)

    def clear_cookies(self) -> None:
        self.cleared = True


class _FakePlaywrightBrowser:
    def __init__(self) -> None:
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected


class _FakePlaywrightDriver:
    def __init__(self, *, fail_batch: bool = False) -> None:
        self.context = _FakePlaywrightContext(fail_batch=fail_batch)
        self.browser = _FakePlaywrightBrowser()
        self.urls: list[str] = []
        self.quit_called = False

    def clear_cookies(self) -> None:
        self.context.clear_cookies()

    def get(self, url: str) -> None:
        self.urls.append(url)

    def quit(self) -> None:
        self.quit_called = True


class _FakeCdpDriver:
    def __init__(self, *, fail_batch: bool = False) -> None:
        self.fail_batch = fail_batch
        self.cdp_calls: list[tuple[str, dict]] = []
        self.window_handles = ["win-1"]
        self.urls: list[str] = []
        self.deleted_cookies = False
        self.quit_called = False

    @property
    def browser(self):
        raise RuntimeError("Unable to find url to connect to from capabilities")

    def execute_cdp_cmd(self, cmd: str, params: dict):
        self.cdp_calls.append((cmd, params))
        if self.fail_batch and cmd == "Network.setCookies":
            raise RuntimeError("batch cdp error")
        return {"success": True}

    def delete_all_cookies(self) -> None:
        self.deleted_cookies = True

    def get(self, url: str) -> None:
        self.urls.append(url)

    def quit(self) -> None:
        self.quit_called = True


class _FakeSeleniumOnlyDriver:
    def __init__(self) -> None:
        self.added: list[dict] = []

    def add_cookie(self, cookie: dict) -> None:
        self.added.append(cookie)


class BrowserCookieInjectionTests(unittest.TestCase):
    def test_apply_browser_cookies_playwright_normalizes_and_filters_domains(self) -> None:
        driver = _FakePlaywrightDriver()
        count = apply_browser_cookies(driver, _SAMPLE_COOKIES)

        self.assertEqual(count, 2)
        self.assertEqual([c["name"] for c in driver.context.added], [
            "__Secure-next-auth.session-token",
            "oai-did",
        ])
        self.assertEqual(driver.context.added[0]["sameSite"], "Lax")
        self.assertEqual(driver.context.added[1]["sameSite"], "None")
        self.assertTrue(driver.context.added[1]["secure"])

    def test_apply_browser_cookies_playwright_falls_back_per_cookie(self) -> None:
        driver = _FakePlaywrightDriver(fail_batch=True)
        count = apply_browser_cookies(driver, _SAMPLE_COOKIES)

        self.assertEqual(count, 2)
        self.assertEqual(len(driver.context.added), 2)

    def test_apply_browser_cookies_selenium_cdp_batch_and_fallback(self) -> None:
        driver = _FakeCdpDriver()
        count = apply_browser_cookies(driver, _SAMPLE_COOKIES)
        self.assertEqual(count, 2)
        self.assertEqual(driver.cdp_calls[0][0], "Network.setCookies")
        self.assertEqual(len(driver.cdp_calls[0][1]["cookies"]), 2)

        fallback_driver = _FakeCdpDriver(fail_batch=True)
        count = apply_browser_cookies(fallback_driver, _SAMPLE_COOKIES)
        self.assertEqual(count, 2)
        self.assertEqual([c[0] for c in fallback_driver.cdp_calls], [
            "Network.setCookies",
            "Network.setCookie",
            "Network.setCookie",
        ])

    def test_apply_browser_cookies_standard_selenium_fallback(self) -> None:
        driver = _FakeSeleniumOnlyDriver()
        count = apply_browser_cookies(driver, _SAMPLE_COOKIES)

        self.assertEqual(count, 2)
        self.assertEqual(driver.added[0]["expiry"], 1893456000)

    def test_clear_browser_cookies_prefers_cdp_clear_browser_cookies_on_selenium(self) -> None:
        driver = _FakeCdpDriver()
        clear_browser_cookies(driver)
        self.assertEqual(driver.cdp_calls, [("Network.clearBrowserCookies", {})])
        self.assertFalse(driver.deleted_cookies)


class CookieBrowserLoginServiceTests(unittest.TestCase):
    def test_missing_account_returns_404(self) -> None:
        with patch.object(cookie_browser_login.db, "get_account", return_value=None):
            result = cookie_browser_login.launch_cookie_browser_login(999)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], 404)

    def test_account_without_cookies_returns_400(self) -> None:
        with patch.object(
            cookie_browser_login.db,
            "get_account",
            return_value={"id": 1, "email": "user@example.com", "session_cookies": []},
        ):
            result = cookie_browser_login.launch_cookie_browser_login(1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], 400)

    def test_unsupported_protocol_driver_returns_400(self) -> None:
        with (
            patch.object(
                cookie_browser_login.db,
                "get_account",
                return_value={"id": 1, "email": "user@example.com", "session_cookies": _SAMPLE_COOKIES},
            ),
            patch.object(
                cookie_browser_login,
                "configured_browser_profile_provider",
                side_effect=RuntimeError("protocol not supported"),
            ),
        ):
            result = cookie_browser_login.launch_cookie_browser_login(1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], 400)

    def test_launch_opens_visible_browser_injects_cookies_and_cleans_up_on_close(self) -> None:
        driver = _FakePlaywrightDriver()
        cleaned_up = threading.Event()
        proxy_released = threading.Event()
        opened_kwargs: dict = {}

        profile = BrowserProfileSession(
            driver=driver,
            provider="cloak",
            timeout=90,
            keep_open=False,
            _cleanup=cleaned_up.set,
        )

        @contextmanager
        def fake_proxy(*args, **kwargs):
            try:
                yield "socks5://127.0.0.1:1080", "nordvpn_wireguard"
            finally:
                proxy_released.set()

        def fake_open(proxy=None, *, headless=None):
            opened_kwargs["proxy"] = proxy
            opened_kwargs["headless"] = headless
            return profile

        with (
            patch.object(
                cookie_browser_login.db,
                "get_account",
                return_value={"id": 42, "email": "alice@example.com", "session_cookies": _SAMPLE_COOKIES},
            ),
            patch.object(cookie_browser_login, "configured_browser_profile_provider", return_value="cloak"),
            patch.object(cookie_browser_login, "preferred_account_proxy", side_effect=fake_proxy),
            patch.object(cookie_browser_login, "open_browser_profile", side_effect=fake_open),
        ):
            result = cookie_browser_login.launch_cookie_browser_login(42, poll_interval=0.05)

            self.assertTrue(result["ok"])
            self.assertEqual(result["provider"], "cloak")
            self.assertEqual(result["applied_cookies"], 2)
            self.assertEqual(result["url"], "https://chatgpt.com/")
            self.assertEqual(opened_kwargs, {"proxy": "socks5://127.0.0.1:1080", "headless": False})
            self.assertTrue(driver.context.cleared)
            self.assertEqual(driver.urls, ["https://chatgpt.com/"])
            self.assertFalse(proxy_released.is_set())
            self.assertFalse(cleaned_up.is_set())

            # Simulate browser closing on Playwright dispatcher pump
            driver.context.page.close_after_pump = True
            self.assertTrue(cleaned_up.wait(timeout=2.0))
            self.assertTrue(proxy_released.wait(timeout=2.0))
            self.assertTrue(driver.quit_called)
            self.assertTrue(len(driver.context.page.wait_calls) >= 1)

    def test_launch_roxy_selenium_stays_alive_without_triggering_bidi_browser_property(self) -> None:
        driver = _FakeCdpDriver()
        cleaned_up = threading.Event()
        proxy_released = threading.Event()
        profile = BrowserProfileSession(
            driver=driver,
            provider="roxy",
            timeout=90,
            keep_open=False,
            _cleanup=cleaned_up.set,
        )

        @contextmanager
        def fake_proxy(*args, **kwargs):
            try:
                yield "socks5://127.0.0.1:25000", "nordvpn_wireguard"
            finally:
                proxy_released.set()

        with (
            patch.object(
                cookie_browser_login.db,
                "get_account",
                return_value={"id": 1498, "email": "roxy@example.com", "session_cookies": _SAMPLE_COOKIES},
            ),
            patch.object(cookie_browser_login, "configured_browser_profile_provider", return_value="roxy"),
            patch.object(cookie_browser_login, "preferred_account_proxy", side_effect=fake_proxy),
            patch.object(cookie_browser_login, "open_browser_profile", return_value=profile),
        ):
            result = cookie_browser_login.launch_cookie_browser_login(1498, poll_interval=0.05)

            self.assertTrue(result["ok"])
            self.assertEqual(result["provider"], "roxy")
            self.assertFalse(cleaned_up.wait(timeout=0.15))
            self.assertFalse(proxy_released.is_set())

            driver.window_handles = []
            self.assertTrue(cleaned_up.wait(timeout=2.0))
            self.assertTrue(proxy_released.wait(timeout=2.0))
            self.assertTrue(driver.quit_called)

    def test_startup_timeout_cancels_late_opening_browser(self) -> None:
        allow_open = threading.Event()
        cleaned_up = threading.Event()
        proxy_released = threading.Event()
        driver = _FakePlaywrightDriver()
        profile = BrowserProfileSession(
            driver=driver,
            provider="cloak",
            timeout=90,
            keep_open=False,
            _cleanup=cleaned_up.set,
        )

        @contextmanager
        def fake_proxy(*args, **kwargs):
            try:
                yield None, "direct"
            finally:
                proxy_released.set()

        def slow_open(proxy=None, *, headless=None):
            allow_open.wait(timeout=2.0)
            return profile

        with (
            patch.object(
                cookie_browser_login.db,
                "get_account",
                return_value={"id": 6, "email": "slow@example.com", "session_cookies": _SAMPLE_COOKIES},
            ),
            patch.object(cookie_browser_login, "configured_browser_profile_provider", return_value="cloak"),
            patch.object(cookie_browser_login, "preferred_account_proxy", side_effect=fake_proxy),
            patch.object(cookie_browser_login, "open_browser_profile", side_effect=slow_open),
        ):
            result = cookie_browser_login.launch_cookie_browser_login(6, startup_timeout=0.05, poll_interval=0.05)
            allow_open.set()
            self.assertEqual(result["status"], 504)
            self.assertFalse(result["ok"])
            self.assertTrue(cleaned_up.wait(timeout=2.0))
            self.assertTrue(proxy_released.wait(timeout=2.0))
            self.assertTrue(driver.quit_called)

    def test_startup_failure_returns_500_and_releases_proxy(self) -> None:
        proxy_released = threading.Event()

        @contextmanager
        def fake_proxy(*args, **kwargs):
            try:
                yield None, "direct"
            finally:
                proxy_released.set()

        with (
            patch.object(
                cookie_browser_login.db,
                "get_account",
                return_value={"id": 5, "email": "bob@example.com", "session_cookies": _SAMPLE_COOKIES},
            ),
            patch.object(cookie_browser_login, "configured_browser_profile_provider", return_value="roxy"),
            patch.object(cookie_browser_login, "preferred_account_proxy", side_effect=fake_proxy),
            patch.object(cookie_browser_login, "open_browser_profile", side_effect=RuntimeError("roxy offline")),
        ):
            result = cookie_browser_login.launch_cookie_browser_login(5, poll_interval=0.05)

        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], 500)
        self.assertIn("roxy offline", result["error"])
        self.assertTrue(proxy_released.wait(timeout=2.0))


class WebuiCookieBrowserLoginTests(unittest.TestCase):
    def test_compact_account_exposes_has_session_cookies_boolean_without_secret_values(self) -> None:
        with_cookies = _compact_account_for_list({
            "id": 1,
            "email": "user@example.com",
            "session_cookies": _SAMPLE_COOKIES,
        })
        self.assertTrue(with_cookies["has_session_cookies"])
        self.assertNotIn("session_cookies", with_cookies)

        without_cookies = _compact_account_for_list({
            "id": 2,
            "email": "no-cookie@example.com",
        })
        self.assertFalse(without_cookies["has_session_cookies"])

    def test_route_requires_auth_and_dispatches_cookie_browser_login(self) -> None:
        client = create_app(auth_code="secret-code").test_client()

        unauth = client.post("/api/accounts/7/cookie-browser-login", json={})
        self.assertEqual(unauth.status_code, 401)

        with patch(
            "core.cookie_browser_login.launch_cookie_browser_login",
            return_value={
                "ok": True,
                "status": 200,
                "account_id": 7,
                "email": "user@example.com",
                "provider": "roxy",
                "applied_cookies": 2,
                "url": "https://chatgpt.com/",
                "message": "ok",
            },
        ) as launcher:
            resp = client.post(
                "/api/accounts/7/cookie-browser-login",
                headers={"X-Auth-Code": "secret-code"},
                json={},
            )

        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["applied_cookies"], 2)
        self.assertNotIn("session_cookies", data)
        launcher.assert_called_once_with(7)

    def test_index_html_wires_cookie_browser_login_button(self) -> None:
        html = Path("webui/templates/index.html").read_text(encoding="utf-8")
        self.assertIn("data-account-cookie-browser", html)
        self.assertIn("/cookie-browser-login", html)
        self.assertIn("_cookieBrowserLoginAction", html)


if __name__ == "__main__":
    unittest.main()

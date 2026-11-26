"""Offline Chromium fixture for synthetic security and reauthentication pages."""
from __future__ import annotations

import unittest
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

_BASE_URL = "https://chatgpt.com"
_PASSKEYS_PATH = "/settings/security?view=passkeys"
_SESSIONS_PATH = "/settings/security?view=sessions"
_SIGNED_IN_PATH = "/settings/profile"
_ALLOWED_CHATGPT_URLS = {
    ("/settings/security", "view=passkeys"),
    ("/settings/security", "view=sessions"),
    ("/settings/profile", ""),
}


class SecurityDomFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        try:
            cls.browser = cls.playwright.chromium.launch(
                executable_path=cls.playwright.chromium.executable_path,
                headless=True,
                args=[
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--disable-default-apps",
                    "--disable-sync",
                    "--disable-domain-reliability",
                    "--disable-quic",
                    "--disable-preconnect",
                    "--disable-background-timer-throttling",
                    "--disable-renderer-backgrounding",
                    "--disable-features=MediaRouter,OptimizationHints,AutofillServerCommunication",
                    "--host-resolver-rules=MAP * ~NOTFOUND",
                    "--no-proxy-server",
                    "--no-first-run",
                ],
            )
        except Exception:
            cls.playwright.stop()
            raise
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.request_urls: list[str] = []
        self.context = self.browser.new_context(offline=True, service_workers="block")
        self.addCleanup(self.context.close)
        self.context.route("**/*", self._route_offline_fixture)
        self.addCleanup(self.assert_no_external_requests)

    def _route_offline_fixture(self, route):
        request_url = route.request.url
        self.request_urls.append(request_url)
        parsed = urlsplit(request_url)
        allowed_chatgpt = (
            parsed.scheme == "https"
            and parsed.netloc == "chatgpt.com"
            and (parsed.path, parsed.query) in _ALLOWED_CHATGPT_URLS
        )
        allowed_reauth = (
            parsed.scheme == "https"
            and parsed.netloc == "auth.openai.com"
            and parsed.path == "/log-in"
            and parsed.query == "fixture=reauth"
        )
        if allowed_chatgpt or allowed_reauth:
            route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body="<!doctype html><html><head><meta charset='utf-8'></head><body></body></html>",
            )
            return
        route.abort()

    def assert_no_external_requests(self):
        self.assertTrue(self.request_urls, "The synthetic fixture page was not loaded")
        def is_fixture_url(url: str) -> bool:
            parsed = urlsplit(url)
            return (
                parsed.scheme == "https"
                and parsed.netloc == "chatgpt.com"
                and (
                    (parsed.path == "/settings/security" and parsed.query in {
                        "view=passkeys",
                        "view=sessions",
                    })
                    or (parsed.path == "/settings/profile" and not parsed.query)
                )
            ) or (
                parsed.scheme == "https"
                and parsed.netloc == "auth.openai.com"
                and parsed.path == "/log-in"
                and parsed.query == "fixture=reauth"
            )

        self.assertEqual(
            [url for url in self.request_urls if not is_fixture_url(url)],
            [],
            "The offline fixture attempted a request outside its synthetic pages",
        )

    def _page_at_url(self, url: str, markup: str):
        page = self.context.new_page()
        self.addCleanup(page.close)
        page.goto(url, wait_until="domcontentloaded")
        page.set_content(f"<!doctype html><meta charset='utf-8'><body>{markup}</body>")
        return page

    def _page_with_markup(self, path_and_query: str, markup: str):
        return self._page_at_url(f"{_BASE_URL}{path_and_query}", markup)

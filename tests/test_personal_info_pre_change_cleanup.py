"""Tests for Phase 1 pre-change security cleanup (login -> passkey -> logout all) and live session persistence."""
from __future__ import annotations

import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core import (
    app_state_db,
    browser_email_change,
    browser_password_change,
    browser_twofa_change,
    chatgpt_plan,
    db,
    personal_info_security_cleanup,
)
from core.account_security import TwofaChangeInput
from core.browser_session_cookies import (
    apply_session_cookies,
    capture_browser_cookies,
    clear_browser_cookies,
)
from core.email_change import EmailChangeInput
from core.password_change import PasswordChangeInput


class _DummyProfile:
    def __init__(self, driver: object, provider: str = "playwright") -> None:
        self.driver = driver
        self.provider = provider
        self.closed = False
        self.cleaned = False

    def close(self) -> None:
        self.closed = True

    def cleanup(self) -> None:
        self.cleaned = True


class _DummyCookieJar:
    def __init__(self) -> None:
        self.items: list[tuple[str, str, str, str]] = []

    def set(self, name: str, value: str, *, domain: str = "", path: str = "/") -> None:
        self.items.append((name, value, domain, path))


class BrowserSessionCookiesTests(unittest.TestCase):
    def test_capture_prefers_playwright_context_and_filters_domains(self) -> None:
        driver = SimpleNamespace(
            context=SimpleNamespace(
                cookies=lambda urls: [
                    {"name": "__Secure-next-auth.session-token", "value": "tok1", "domain": ".chatgpt.com", "path": "/", "secure": True, "httpOnly": True},
                    {"name": "oai-did", "value": "did1", "domain": "auth.openai.com", "path": "/"},
                    {"name": "tracker", "value": "bad", "domain": "evil.example", "path": "/"},
                    {"name": "oai-did", "value": "did2", "domain": "auth.openai.com", "path": "/"},
                ]
            )
        )
        cookies = capture_browser_cookies(driver)
        self.assertEqual(len(cookies), 2)
        by_name = {c["name"]: c for c in cookies}
        self.assertEqual(by_name["__Secure-next-auth.session-token"]["value"], "tok1")
        self.assertEqual(by_name["oai-did"]["value"], "did2")
        self.assertNotIn("tracker", by_name)

    def test_capture_falls_back_to_selenium_cdp_and_get_cookies(self) -> None:
        cdp_driver = SimpleNamespace(
            execute_cdp_cmd=lambda cmd, params: {
                "cookies": [
                    {"name": "cf_clearance", "value": "cf1", "domain": ".chatgpt.com", "path": "/", "expiry": 1900000000},
                ]
            }
        )
        cookies = capture_browser_cookies(cdp_driver)
        self.assertEqual(len(cookies), 1)
        self.assertEqual(cookies[0]["name"], "cf_clearance")
        self.assertEqual(cookies[0]["expires"], 1900000000.0)

        selenium_driver = SimpleNamespace(
            get_cookies=lambda: [
                {"name": "session", "value": "s1", "domain": "chatgpt.com", "path": "/"},
            ]
        )
        cookies2 = capture_browser_cookies(selenium_driver)
        self.assertEqual(len(cookies2), 1)
        self.assertEqual(cookies2[0]["value"], "s1")

    def test_clear_and_apply_session_cookies(self) -> None:
        cleared = []
        driver = SimpleNamespace(delete_all_cookies=lambda: cleared.append("deleted"))
        clear_browser_cookies(driver)
        self.assertEqual(cleared, ["deleted"])

        jar = _DummyCookieJar()
        http_session = SimpleNamespace(session=SimpleNamespace(cookies=jar))
        applied = apply_session_cookies(
            http_session,
            [
                {"name": "a", "value": "1", "domain": ".chatgpt.com", "path": "/"},
                {"name": "b", "value": "2", "domain": "evil.example", "path": "/"},
            ],
        )
        self.assertEqual(applied, 1)
        self.assertEqual(jar.items, [("a", "1", ".chatgpt.com", "/")])


class PreChangeSecurityCleanupTests(unittest.TestCase):
    def test_run_pre_change_security_cleanup_clears_cookies_on_complete(self) -> None:
        events: list[str] = []
        driver = SimpleNamespace(clear_cookies=lambda: events.append("clear_cookies"))

        def fake_login(drv: object) -> str:
            events.append("login")
            return "tok-phase1"

        def fake_cleanup(drv: object, **kwargs: object) -> dict[str, object]:
            events.append("cleanup")
            self.assertEqual(kwargs["expected_email"], "user@example.com")
            self.assertEqual(kwargs["resume_stage"], "pending")
            return {
                "status": "complete",
                "passkeys_removed": True,
                "logout_all_confirmed": True,
                "removed_count": 2,
                "error": None,
            }

        res = personal_info_security_cleanup.run_pre_change_security_cleanup(
            driver,
            email="user@example.com",
            password="Password123!",
            totp_secret="JBSWY3DPEHPK3PXP",
            cleanup_runner=fake_cleanup,
            login_fn=fake_login,
        )
        self.assertEqual(res["status"], "complete")
        self.assertTrue(res["passkeys_removed"])
        self.assertTrue(res["logout_all_confirmed"])
        self.assertEqual(res["removed_count"], 2)
        self.assertEqual(events, ["login", "cleanup", "clear_cookies"])

    def test_run_pre_change_security_cleanup_fails_closed_without_clearing_cookies(self) -> None:
        events: list[str] = []
        driver = SimpleNamespace(clear_cookies=lambda: events.append("clear_cookies"))

        def fake_cleanup(drv: object, **kwargs: object) -> dict[str, object]:
            events.append("cleanup")
            return {
                "status": "uncertain",
                "passkeys_removed": True,
                "logout_all_confirmed": False,
                "removed_count": 1,
                "diagnostic_code": "logout_all_unconfirmed",
                "retryable": False,
            }

        res = personal_info_security_cleanup.run_pre_change_security_cleanup(
            driver,
            email="user@example.com",
            password="Password123!",
            cleanup_runner=fake_cleanup,
            login_fn=lambda drv: events.append("login"),
        )
        self.assertEqual(res["status"], "uncertain")
        self.assertFalse(res["logout_all_confirmed"])
        self.assertFalse(res["retryable"])
        self.assertEqual(events, ["login", "cleanup"])


class PersonalInfoPhaseOrderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        root = Path(self._tmpdir.name)
        sqlite_path = root / "turb.sqlite3"
        accounts_path = root / "accounts.json"
        accounts_path.write_text("[]\n", encoding="utf-8")
        patches = (
            patch.object(app_state_db, "APP_STATE_DB_PATH", sqlite_path),
            patch.object(db, "_SQLITE_PATH", sqlite_path),
            patch.object(db, "_DEFAULT_SQLITE_PATH", sqlite_path),
            patch.object(db, "_SQLITE_READY", False),
            patch.object(db, "_SQLITE_READY_PATH", None),
            patch.object(db, "_ACCOUNTS_JSON", accounts_path),
            patch.object(db, "_LEGACY_ACCOUNTS_JSON", root / "legacy.json"),
            patch.object(db, "_ACCOUNTS_TXT", root / "accounts.txt"),
            patch.object(db, "_TOKENS_TXT", root / "tokens.txt"),
            patch.object(db, "_VIEWER_HTML", root / "viewer.html"),
            patch.object(db, "_schedule_static_viewer_refresh"),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def _seed_account(self, email: str = "alice@example.com") -> str:
        account_id = db.insert_account(
            email=email,
            access_token="old-stale-token",
            registration_password="OldPassword123!",
            totp_secret="OLDSECRET2345678",
            twofa_status="active",
        )
        self.assertIsNotNone(account_id)
        return str(account_id)

    def test_twofa_change_runs_phase1_before_phase2_and_persists_live_token_and_cookies(self) -> None:
        account_id = self._seed_account("twofa@example.com")
        events: list[str] = []
        saved_cookie = {
            "name": "__Secure-next-auth.session-token",
            "value": "live-cookie-2fa",
            "domain": ".chatgpt.com",
            "path": "/",
            "secure": True,
            "httpOnly": True,
        }
        driver = SimpleNamespace(
            context=SimpleNamespace(cookies=lambda urls: [saved_cookie]),
        )
        profile = _DummyProfile(driver)
        item = TwofaChangeInput(
            email="twofa@example.com",
            password="OldPassword123!",
            current_totp_secret="OLDSECRET2345678",
        )

        def fake_pre_cleanup(drv: object, **kwargs: object) -> dict[str, object]:
            events.append("phase1_cleanup")
            return {
                "status": "complete",
                "passkeys_removed": True,
                "logout_all_confirmed": True,
                "removed_count": 1,
                "error": None,
                "retryable": False,
            }

        def fake_change_twofa(drv: object, it: TwofaChangeInput, **kwargs: object) -> dict[str, object]:
            events.append("phase2_change_twofa")
            self.assertEqual(kwargs.get("access_token"), "")
            self.assertTrue(kwargs.get("keep_session"))
            return {
                "ok": True,
                "email": it.email,
                "new_totp_secret": "NEWSECRET2345678",
                "remote_disabled": True,
                "access_token": "fresh-live-token-2fa",
            }

        with (
            patch.object(browser_twofa_change, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
            patch.object(browser_twofa_change, "open_browser_profile", return_value=profile),
            patch.object(browser_twofa_change, "run_pre_change_security_cleanup", side_effect=fake_pre_cleanup),
            patch.object(browser_twofa_change, "change_twofa_in_browser", side_effect=fake_change_twofa),
            patch.object(
                browser_twofa_change.twofa_change_post_auth,
                "run_twofa_post_auth",
                return_value={"plan_checked": True, "plan_type": "free", "codex_logged_in": False},
            ),
            patch.object(db, "_sync_account_exports_after_row_update"),
        ):
            res = browser_twofa_change.run_twofa_change(item)

        self.assertTrue(res["ok"])
        self.assertEqual(events, ["phase1_cleanup", "phase2_change_twofa"])
        self.assertTrue(res["access_token_saved"])
        self.assertTrue(res["cookies_saved"])
        self.assertEqual(res["security_cleanup"]["status"], "complete")

        row = db.get_account(account_id)
        self.assertEqual(row["totp_secret"], "NEWSECRET2345678")
        self.assertEqual(row["access_token"], "fresh-live-token-2fa")
        self.assertFalse(row["token_expired"])
        self.assertEqual(len(row["session_cookies"]), 1)
        self.assertEqual(row["session_cookies"][0]["value"], "live-cookie-2fa")
        self.assertEqual(row["twofa_security_cleanup"]["status"], "complete")

    def test_twofa_change_aborts_immediately_on_non_retryable_phase1_failure(self) -> None:
        account_id = self._seed_account("abort2fa@example.com")
        open_calls: list[int] = []
        driver = SimpleNamespace()
        item = TwofaChangeInput(
            email="abort2fa@example.com",
            password="OldPassword123!",
            current_totp_secret="OLDSECRET2345678",
        )

        def fake_open(**kwargs: object) -> _DummyProfile:
            open_calls.append(1)
            return _DummyProfile(driver)

        with (
            patch.object(browser_twofa_change, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
            patch.object(browser_twofa_change, "open_browser_profile", side_effect=fake_open),
            patch.object(
                browser_twofa_change,
                "run_pre_change_security_cleanup",
                return_value={
                    "status": "uncertain",
                    "passkeys_removed": True,
                    "logout_all_confirmed": False,
                    "removed_count": 0,
                    "error": "logout_all_unconfirmed",
                    "diagnostic_code": "logout_all_unconfirmed",
                    "retryable": False,
                },
            ),
            patch.object(browser_twofa_change, "change_twofa_in_browser") as mock_change,
        ):
            res = browser_twofa_change.run_twofa_change(item)

        self.assertFalse(res["ok"])
        self.assertTrue(res["remote_change_not_started"])
        self.assertEqual(len(open_calls), 1)
        mock_change.assert_not_called()
        row = db.get_account(account_id)
        self.assertEqual(row["totp_secret"], "OLDSECRET2345678")
        self.assertNotIn("twofa_change_in_flight", row)

    def test_email_change_runs_phase1_before_phase2_and_persists_live_token_and_cookies(self) -> None:
        account_id = self._seed_account("oldmail@example.com")
        events: list[str] = []
        saved_cookie = {
            "name": "__Secure-next-auth.session-token",
            "value": "live-cookie-email",
            "domain": ".chatgpt.com",
            "path": "/",
        }
        driver = SimpleNamespace(
            context=SimpleNamespace(cookies=lambda urls: [saved_cookie]),
        )
        profile = _DummyProfile(driver)
        item = EmailChangeInput(
            old_email="oldmail@example.com",
            password="OldPassword123!",
            new_email="newmail@example.com",
            code_url="https://api.example/code",
            totp_secret="OLDSECRET2345678",
        )

        def fake_pre_cleanup(drv: object, **kwargs: object) -> dict[str, object]:
            events.append("phase1_cleanup")
            return {
                "status": "complete",
                "passkeys_removed": True,
                "logout_all_confirmed": True,
                "removed_count": 0,
                "error": None,
                "retryable": False,
            }

        def fake_change_email(drv: object, it: EmailChangeInput, **kwargs: object) -> dict[str, object]:
            events.append("phase2_change_email")
            self.assertTrue(kwargs.get("keep_session"))
            return {"ok": True, "old_email": it.old_email, "new_email": it.new_email}

        with (
            patch.object(browser_email_change, "resolve_rotating_proxy", return_value=None),
            patch.object(browser_email_change, "open_browser_profile", return_value=profile),
            patch.object(browser_email_change, "run_pre_change_security_cleanup", side_effect=fake_pre_cleanup),
            patch.object(browser_email_change, "change_email_in_browser", side_effect=fake_change_email),
            patch.object(
                browser_email_change,
                "_read_chatgpt_session_once",
                return_value={"accessToken": "fresh-live-token-email", "user": {"email": "newmail@example.com"}},
            ),
            patch.object(db, "_sync_account_exports_after_row_update"),
        ):
            res = browser_email_change.run_email_change(item)

        self.assertTrue(res["ok"])
        self.assertEqual(events, ["phase1_cleanup", "phase2_change_email"])
        self.assertTrue(res["persisted"])
        self.assertTrue(res["access_token_saved"])
        self.assertTrue(res["cookies_saved"])

        row = db.get_account(account_id)
        self.assertEqual(row["email"], "newmail@example.com")
        self.assertEqual(row["access_token"], "fresh-live-token-email")
        self.assertFalse(row["token_expired"])
        self.assertEqual(len(row["session_cookies"]), 1)
        self.assertEqual(row["session_cookies"][0]["value"], "live-cookie-email")

    def test_password_change_runs_phase1_before_phase2_and_persists_live_token_and_cookies(self) -> None:
        account_id = self._seed_account("pass@example.com")
        events: list[str] = []
        saved_cookie = {
            "name": "__Secure-next-auth.session-token",
            "value": "live-cookie-pass",
            "domain": ".chatgpt.com",
            "path": "/",
        }
        driver = SimpleNamespace(
            context=SimpleNamespace(cookies=lambda urls: [saved_cookie]),
        )
        profile = _DummyProfile(driver)
        item = PasswordChangeInput(
            email="pass@example.com",
            current_password="OldPassword123!",
            new_password="NewPassword456!",
            mode="post_login_password_reset",
            totp_secret="OLDSECRET2345678",
        )

        def fake_pre_cleanup(drv: object, **kwargs: object) -> dict[str, object]:
            events.append("phase1_cleanup")
            return {
                "status": "complete",
                "passkeys_removed": True,
                "logout_all_confirmed": True,
                "removed_count": 0,
                "error": None,
                "retryable": False,
            }

        def fake_change_password(drv: object, it: PasswordChangeInput, **kwargs: object) -> dict[str, object]:
            events.append("phase2_change_password")
            self.assertEqual(kwargs.get("access_token"), "")
            self.assertTrue(kwargs.get("keep_session"))
            return {
                "ok": True,
                "email": it.email,
                "mode": it.mode,
                "access_token": "fresh-live-token-pass",
            }

        with (
            patch.object(browser_password_change, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
            patch.object(browser_password_change, "open_browser_profile", return_value=profile),
            patch.object(browser_password_change, "run_pre_change_security_cleanup", side_effect=fake_pre_cleanup),
            patch.object(browser_password_change, "change_password_in_browser", side_effect=fake_change_password),
            patch.object(browser_password_change, "_run_plan_check_with_live_browser"),
            patch.object(db, "_sync_account_exports_after_row_update"),
        ):
            res = browser_password_change.run_password_change(item)

        self.assertTrue(res["ok"])
        self.assertEqual(events, ["phase1_cleanup", "phase2_change_password"])
        self.assertTrue(res["cookies_saved"])
        self.assertEqual(res["security_cleanup"]["status"], "complete")
        row = db.get_account(account_id)
        self.assertEqual(row["registration_password"], "NewPassword456!")
        self.assertEqual(row["access_token"], "fresh-live-token-pass")
        self.assertFalse(row["token_expired"])
        self.assertEqual(len(row["session_cookies"]), 1)
        self.assertEqual(row["session_cookies"][0]["value"], "live-cookie-pass")

    def test_password_change_aborts_immediately_on_non_retryable_phase1_failure(self) -> None:
        account_id = self._seed_account("abortpass@example.com")
        open_calls: list[int] = []
        driver = SimpleNamespace()
        item = PasswordChangeInput(
            email="abortpass@example.com",
            current_password="OldPassword123!",
            new_password="NewPassword456!",
            mode="post_login_password_reset",
        )

        def fake_open(**kwargs: object) -> _DummyProfile:
            open_calls.append(1)
            return _DummyProfile(driver)

        with (
            patch.object(browser_password_change, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
            patch.object(browser_password_change, "open_browser_profile", side_effect=fake_open),
            patch.object(
                browser_password_change,
                "run_pre_change_security_cleanup",
                return_value={
                    "status": "uncertain",
                    "passkeys_removed": False,
                    "logout_all_confirmed": False,
                    "removed_count": 0,
                    "error": "cleanup_failed",
                    "diagnostic_code": "cleanup_failed",
                    "retryable": False,
                },
            ),
            patch.object(browser_password_change, "change_password_in_browser") as mock_change,
        ):
            res = browser_password_change.run_password_change(item)

        self.assertFalse(res["ok"])
        self.assertEqual(len(open_calls), 1)
        mock_change.assert_not_called()
        row = db.get_account(account_id)
        self.assertEqual(row["registration_password"], "OldPassword123!")

    def test_check_account_plan_applies_saved_session_cookies(self) -> None:
        import json

        payload = {
            "accounts": {
                "default": {
                    "entitlement": {"subscription_plan": "plus", "has_active_subscription": True}
                }
            }
        }
        fake_env = MagicMock()
        fake_env.session = SimpleNamespace(cookies=_DummyCookieJar())
        fake_env.device_id = "dev-1"
        fake_env.navigator_language.return_value = "en-US"
        fake_env.js_timezone_offset_min.return_value = 0
        fake_env.get_chatgpt_headers.return_value = {}
        fake_resp = SimpleNamespace(
            status_code=200,
            text=json.dumps(payload),
            headers={},
            json=lambda: payload,
        )
        fake_env.get.return_value = fake_resp
        saved_cookies = [
            {"name": "__Secure-next-auth.session-token", "value": "tok-c", "domain": ".chatgpt.com", "path": "/"}
        ]
        with patch.object(chatgpt_plan, "BrowserSession", return_value=fake_env):
            res = chatgpt_plan.check_account_plan(
                "live-access-token",
                session_cookies=saved_cookies,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["subscription_plan"], "plus")
        self.assertEqual(
            fake_env.session.cookies.items,
            [("__Secure-next-auth.session-token", "tok-c", ".chatgpt.com", "/")],
        )

    def test_update_account_email_with_twofa_generation_persists_live_token_and_cookies(self) -> None:
        account_id = self._seed_account("twofa-email@example.com")
        claim = db.claim_twofa_change(
            email="twofa-email@example.com",
            owner_id="owner-1",
            expected_account_id=int(account_id),
            expected_totp_secret="OLDSECRET2345678",
            expected_generation=None,
            registration_password="OldPassword123!",
        )
        self.assertIsNotNone(claim)
        ok = db.update_account_2fa(
            int(account_id),
            status="active",
            totp_secret="ROTATEDSECRET234",
            rotation_owner_id="owner-1",
            expected_email="twofa-email@example.com",
            expected_totp_secret="OLDSECRET2345678",
            expected_generation=claim["generation"],
            access_token="mid-tok",
            security_cleanup={
                "status": "complete",
                "passkeys_removed": True,
                "logout_all_confirmed": True,
                "removed_count": 0,
                "access_token_saved": True,
            },
        )
        self.assertTrue(ok)
        saved_cookie = {"name": "__Secure-next-auth.session-token", "value": "email-cookie", "domain": ".chatgpt.com", "path": "/"}
        updated = db.update_account_email(
            "twofa-email@example.com",
            "renamed-twofa@example.com",
            access_token="fresh-email-token",
            session_cookies=[saved_cookie],
        )
        self.assertTrue(updated)
        row = db.get_account(int(account_id))
        self.assertEqual(row["email"], "renamed-twofa@example.com")
        self.assertEqual(row["access_token"], "fresh-email-token")
        self.assertFalse(row["token_expired"])
        self.assertEqual(row["session_cookies"], [saved_cookie])

    def test_phase1_failure_sets_security_cleanup_required_false_for_webui_retry(self) -> None:
        account_id = self._seed_account("retry-phase1@example.com")
        item = TwofaChangeInput(
            email="retry-phase1@example.com",
            password="OldPassword123!",
            current_totp_secret="OLDSECRET2345678",
        )
        with (
            patch.object(browser_twofa_change, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
            patch.object(browser_twofa_change, "open_browser_profile", return_value=_DummyProfile(SimpleNamespace())),
            patch.object(
                browser_twofa_change,
                "run_pre_change_security_cleanup",
                return_value={
                    "status": "failed",
                    "passkeys_removed": False,
                    "logout_all_confirmed": False,
                    "removed_count": 0,
                    "error": "browser_session_verification_failed",
                    "diagnostic_code": "browser_session_verification_failed",
                    "retryable": True,
                },
            ),
            patch.object(browser_twofa_change, "change_twofa_in_browser") as mock_change,
        ):
            res = browser_twofa_change.run_twofa_change(item)
        self.assertFalse(res["ok"])
        self.assertTrue(res["retryable"])
        self.assertFalse(res["security_cleanup_required"])
        self.assertFalse(res["twofa_updated"])
        mock_change.assert_not_called()
        self.assertEqual(db.get_account(int(account_id))["totp_secret"], "OLDSECRET2345678")

    def test_unpaged_api_accounts_strips_session_cookies(self) -> None:
        from webui import app as webui_app

        account_id = self._seed_account("cookie-secret@example.com")
        snap = db.get_account_token_snapshot(int(account_id), expected_email="cookie-secret@example.com")
        self.assertIsNotNone(snap)
        db.update_account_access_token(
            int(account_id),
            access_token="tok-123",
            expected_email="cookie-secret@example.com",
            expected_token_generation=snap["token_generation"],
            session_cookies=[{"name": "__Secure-next-auth.session-token", "value": "SUPER_SECRET_COOKIE", "domain": ".chatgpt.com", "path": "/"}],
        )
        flask_app = webui_app.create_app(auth_code="test-code")
        client = flask_app.test_client()
        resp = client.get("/api/accounts", headers={"X-Auth-Code": "test-code"})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertNotIn("SUPER_SECRET_COOKIE", body)
        self.assertNotIn("session_cookies", body)


if __name__ == "__main__":
    unittest.main()

import http.client
import os
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import Mock, patch


def setUpModule():
    global app_state_db, db, TwofaChangeInput, run_twofa_change, run_twofa_change_batch

    if sys.platform == "win32":
        import asyncio.windows_utils  # noqa: F401 - load before guarding subprocess.Popen.

    stack = ExitStack()
    unittest.addModuleCleanup(stack.close)
    root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
    env_file = root / "empty.env"
    env_file.write_text("", encoding="utf-8")
    environment = {key: value for key, value in os.environ.items() if key.upper() in {"SYSTEMROOT", "WINDIR"}}
    environment.update({
        "TURB_ENV_FILE": str(env_file), "HOME": str(root), "USERPROFILE": str(root),
        "APPDATA": str(root), "LOCALAPPDATA": str(root), "TEMP": str(root), "TMP": str(root),
    })
    stack.enter_context(patch.dict(os.environ, environment, clear=True))
    stack.enter_context(patch.object(tempfile, "tempdir", str(root)))
    violations = []
    connect = sqlite3.connect

    def reject(*_args, **_kwargs):
        violations.append("network or subprocess")
        raise AssertionError("unexpected network or subprocess")

    def deny_bind(sock, address):
        caller = sys._getframe(1)
        if (sock.family == socket.AF_INET6 and address == ("::1", 0)
                and caller.f_globals.get("__name__") == "urllib3.util.connection"
                and caller.f_code.co_name == "_has_ipv6"):
            raise OSError("IPv6 probing disabled in offline tests")
        reject()

    def isolated_connect(path, *args, **kwargs):
        if not Path(path).resolve().is_relative_to(root):
            violations.append("SQLite outside temporary root")
            raise AssertionError("unexpected SQLite path")
        return connect(path, *args, **kwargs)

    def check_violations():
        if violations:
            raise AssertionError(f"offline guard violations: {violations}")

    unittest.addModuleCleanup(check_violations)
    stack.enter_context(patch.object(sqlite3, "connect", side_effect=isolated_connect))
    for owner, name in (
        (socket.socket, "connect"), (socket.socket, "connect_ex"), (socket.socket, "listen"),
        (socket.socket, "send"), (socket.socket, "sendall"), (socket.socket, "sendto"),
        (socket.socket, "sendmsg"), (socket, "create_connection"), (socket, "getaddrinfo"),
        (socket, "gethostbyname"), (socket, "gethostbyname_ex"), (ssl.SSLSocket, "connect"),
        (ssl.SSLSocket, "connect_ex"), (http.client.HTTPConnection, "connect"),
        (http.client.HTTPSConnection, "connect"), (subprocess, "Popen"),
    ):
        if hasattr(owner, name):
            stack.enter_context(patch.object(owner, name, side_effect=reject))
    stack.enter_context(patch.object(socket.socket, "bind", new=deny_bind))
    import requests
    from curl_cffi import Curl
    from curl_cffi.aio import AsyncCurl
    from curl_cffi.requests import AsyncSession, Session
    for owner, name in (
        (requests.Session, "request"), (Curl, "perform"), (AsyncCurl, "socket_action"),
        (Session, "request"), (Session, "ws_connect"), (AsyncSession, "request"), (AsyncSession, "ws_connect"),
    ):
        stack.enter_context(patch.object(owner, name, side_effect=reject))

    from core import app_state_db
    stack.enter_context(patch.object(app_state_db, "APP_STATE_DB_PATH", root / "turb.sqlite3"))
    from core import db
    from core.account_security import TwofaChangeInput
    from core.browser_twofa_change import run_twofa_change, run_twofa_change_batch


class TwofaRunnerTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        sqlite_path = root / "turb.sqlite3"
        for name, value in {
            "_DATA_DIR": root,
            "_LOG_DIR": root / "logs",
            "_DEFAULT_SQLITE_PATH": sqlite_path,
            "_ACCOUNTS_JSON": root / "accounts.json",
            "_LEGACY_ACCOUNTS_JSON": root / "legacy.json",
            "_OUTLOOK_JSON": root / "outlook.json",
            "_ACCOUNTS_TXT": root / "accounts.txt",
            "_TOKENS_TXT": root / "tokens.txt",
            "_VIEWER_HTML": root / "viewer.html",
            "_SQLITE_READY": False,
            "_SQLITE_READY_PATH": None,
        }.items():
            self.stack.enter_context(patch.object(db, name, value))
        self.stack.enter_context(patch.object(app_state_db, "APP_STATE_DB_PATH", sqlite_path))
        self.stack.enter_context(patch.object(db, "_schedule_static_viewer_refresh"))
        connect = sqlite3.connect

        def connect_to_fixture(path, *args, **kwargs):
            self.assertEqual(Path(path).resolve(), sqlite_path.resolve(), "unexpected SQLite path")
            return connect(path, *args, **kwargs)

        self.stack.enter_context(patch.object(sqlite3, "connect", side_effect=connect_to_fixture))
        for target in (
            "socket.socket.connect",
            "socket.socket.connect_ex",
            "curl_cffi.requests.Session.request",
            "requests.sessions.Session.request",
        ):
            guard = self.stack.enter_context(patch(target, side_effect=AssertionError("unexpected network")))
            self.addCleanup(guard.assert_not_called)
        self.assertEqual(db._active_sqlite_path(), sqlite_path)

        @contextmanager
        def direct_proxy(*_args, **_kwargs):
            yield None, "direct"

        self.stack.enter_context(patch(
            "core.browser_twofa_change.preferred_account_proxy",
            side_effect=direct_proxy,
        ))
        self.stack.enter_context(patch(
            "core.browser_twofa_change.configured_browser_profile_provider",
            return_value="cloak",
        ))
        self.stack.enter_context(patch(
            "core.plan_check_service.run_sync_plan_check",
            return_value={"accepted": False, "ok": False},
        ))
        self.stack.enter_context(patch(
            "core.browser_twofa_change.security_cleanup.run_twofa_security_cleanup",
            side_effect=self._complete_security_cleanup,
        ))
        self.stack.enter_context(patch(
            "core.twofa_change_cleanup.ensure_browser_identity",
            return_value="fresh-token",
        ))

    def _complete_security_cleanup(self, _driver, **kwargs):
        summary = {
            "passkeys_removed": True,
            "logout_all_confirmed": False,
            "removed_count": 0,
        }
        kwargs["checkpoint"]("passkeys_removed", summary)
        kwargs["checkpoint"]("logout_submitted", summary)
        summary["logout_all_confirmed"] = True
        kwargs["checkpoint"]("complete", summary)
        return {"status": "complete", **summary, "error": None, "retryable": False}

    def test_missing_email_is_saved_and_processed_without_duplicate(self):
        item = TwofaChangeInput("missing@example.com", "password", "OLDSECRET")
        driver = Mock()
        with (
            patch("core.browser_twofa_change.open_browser_profile", return_value=Mock(driver=driver, provider="roxy")),
            patch("core.browser_twofa_change.change_twofa_in_browser", return_value={
                "ok": True,
                "email": item.email,
                "new_totp_secret": "NEWSECRET",
                "access_token": "fresh-token",
            }),
            patch(
                "core.plan_check_service.run_sync_plan_check",
                return_value={
                    "accepted": True,
                    "ok": True,
                    "current_plan_type": "free",
                    "plus_trial_eligible": False,
                },
            ) as plan_check,
        ):
            result = run_twofa_change(item)

        self.assertTrue(result["ok"])
        self.assertTrue(result["persisted"])
        self.assertEqual(db.count_accounts(), 1)
        stored = db.get_account_by_email(item.email)
        self.assertEqual(stored["registration_password"], item.password)
        self.assertEqual(stored["totp_secret"], "NEWSECRET")
        self.assertEqual(stored["twofa_status"], "active")
        self.assertTrue(result["access_token_saved"])
        self.assertTrue(result["security_cleanup_required"])
        self.assertEqual(result["security_cleanup"]["status"], "complete")
        self.assertTrue(result["security_cleanup"]["passkeys_removed"])
        self.assertTrue(result["security_cleanup"]["logout_all_confirmed"])
        self.assertEqual(stored["twofa_security_cleanup"]["status"], "complete")
        self.assertNotIn("twofa_change_in_flight", stored)
        self.assertEqual(stored["access_token"], "fresh-token")
        self.assertFalse(stored.get("token_expired"))
        plan_check.assert_called_once()
        self.assertEqual(result["plan_check"]["status"], "success")

    def test_success_updates_existing_account_without_creating_duplicate(self):
        account_id = db.insert_account(
            email="old@example.com",
            access_token="old-token",
            registration_password="old-password",
            totp_secret="OLDSECRET",
            twofa_status="active",
        )
        item = TwofaChangeInput("old@example.com", "password", "OLDSECRET")
        driver = Mock()
        with (
            patch("core.browser_twofa_change.open_browser_profile", return_value=Mock(driver=driver, provider="roxy")),
            patch("core.browser_twofa_change.change_twofa_in_browser", return_value={
                "ok": True,
                "email": item.email,
                "new_totp_secret": "NEWSECRET",
                "access_token": "fresh-token",
            }),
            patch("core.plan_check_service.enqueue_account_plan_check") as enqueue_plan,
        ):
            result = run_twofa_change(item)

        self.assertTrue(result["ok"])
        self.assertTrue(result["persisted"])
        self.assertEqual(result["account_id"], account_id)
        self.assertEqual(db.count_accounts(), 1)
        stored = db.get_account(account_id)
        self.assertEqual(stored["totp_secret"], "NEWSECRET")
        self.assertEqual(stored["twofa_status"], "active")
        self.assertEqual(stored["registration_password"], item.password)
        self.assertEqual(db.account_line(stored), "old@example.com | password | NEWSECRET")
        enqueue_plan.assert_not_called()

    def test_change_uses_preferred_account_proxy_for_its_browser_session(self):
        account_id = db.insert_account(
            email="wireguard@example.com",
            access_token="old-token",
            registration_password="password",
            totp_secret="OLDSECRET",
            twofa_status="active",
        )
        item = TwofaChangeInput("wireguard@example.com", "password", "OLDSECRET")
        profile = Mock(driver=Mock(), provider="cloak")

        @contextmanager
        def preferred_proxy(*_args, **_kwargs):
            yield "socks5://127.0.0.1:25000", "nordvpn_wireguard"

        with (
            patch(
                "core.browser_twofa_change.preferred_account_proxy",
                side_effect=preferred_proxy,
            ) as network,
            patch("core.browser_twofa_change.open_browser_profile", return_value=profile) as open_profile,
            patch(
                "core.browser_twofa_change.change_twofa_in_browser",
                return_value={
                    "ok": True,
                    "email": item.email,
                    "new_totp_secret": "NEWSECRET",
                    "access_token": "fresh-token",
                },
            ),
        ):
            result = run_twofa_change(item)

        self.assertTrue(result["ok"])
        network.assert_called_once_with(
            None,
            rotating_scope="twofa_change",
            lane_id=None,
            lease_owner_id=f"twofa-change:{account_id}",
        )
        open_profile.assert_called_once_with(proxy="socks5://127.0.0.1:25000")

    def test_new_access_token_is_saved_even_when_replacement_fails(self):
        account_id = db.insert_account(
            email="old@example.com",
            access_token="old-token",
            registration_password="password",
            totp_secret="OLDSECRET",
            twofa_status="active",
        )
        item = TwofaChangeInput("old@example.com", "password", "OLDSECRET")
        with (
            patch(
                "core.browser_twofa_change.open_browser_profile",
                return_value=Mock(driver=Mock(), provider="roxy"),
            ),
            patch(
                "core.browser_twofa_change.change_twofa_in_browser",
                return_value={
                    "ok": False,
                    "email": item.email,
                    "remote_disabled": False,
                    "remote_change_not_started": True,
                    "access_token": "fresh-token",
                    "error": "2FA deactivate failed",
                },
            ),
        ):
            result = run_twofa_change(item)

        self.assertFalse(result["ok"])
        self.assertTrue(result["remote_change_not_started"])
        stored = db.get_account(account_id)
        self.assertNotIn("twofa_change_in_flight", stored)
        self.assertEqual(stored["totp_secret"], "OLDSECRET")
        self.assertTrue(result["access_token_saved"])
        self.assertNotIn("access_token", result)
        self.assertEqual(stored["access_token"], "fresh-token")

    def test_runner_uses_stored_token_once_before_login_fallback(self):
        account_id = db.insert_account(
            email="retry@example.com",
            access_token="stored-token",
            registration_password="password",
            totp_secret="OLDSECRET",
            twofa_status="active",
        )
        item = TwofaChangeInput("retry@example.com", "password", "OLDSECRET")
        profile = Mock(driver=Mock(), provider="cloak")

        @contextmanager
        def direct_route(*_args, **_kwargs):
            yield None, "direct"

        with (
            patch("core.browser_twofa_change.preferred_account_proxy", side_effect=direct_route),
            patch(
                "core.browser_twofa_change.open_browser_profile",
                return_value=profile,
            ) as open_profile,
            patch(
                "core.browser_twofa_change.change_twofa_in_browser",
                return_value={
                    "ok": True,
                    "email": item.email,
                    "new_totp_secret": "NEWSECRET",
                    "access_token": "fresh-token",
                },
            ) as change,
        ):
            result = run_twofa_change(item)

        self.assertTrue(result["ok"])
        self.assertTrue(result["persisted"])
        self.assertEqual(result["account_id"], account_id)
        open_profile.assert_called_once()
        change.assert_called_once_with(
            profile.driver,
            item,
            proxy=None,
            access_token="",
            allow_oauth_fallback=True,
            keep_session=True,
        )
        profile.close.assert_called_once_with()
        profile.cleanup.assert_called_once_with()

    def test_proven_pre_mutation_login_failure_allows_a_later_fresh_browser_attempt(self):
        account_id = db.insert_account(
            email="retry-browser@example.com",
            access_token="stored-token",
            registration_password="password",
            totp_secret="OLDSECRET",
            twofa_status="active",
        )
        item = TwofaChangeInput("retry-browser@example.com", "password", "OLDSECRET")
        profiles = [
            Mock(driver=Mock(), provider="cloak"),
            Mock(driver=Mock(), provider="cloak"),
        ]

        with (
            patch("core.browser_twofa_change.open_browser_profile", side_effect=profiles) as open_profile,
            patch(
                "core.browser_twofa_change.change_twofa_in_browser",
                side_effect=[
                    {
                        "ok": False,
                        "email": item.email,
                        "remote_disabled": False,
                        "remote_change_not_started": True,
                        "error": "login/session did not provide accessToken",
                    },
                    {
                        "ok": True,
                        "email": item.email,
                        "new_totp_secret": "NEWSECRET",
                        "access_token": "fresh-token",
                    },
                ],
            ) as change,
        ):
            first = run_twofa_change(item)
            self.assertFalse(first["ok"])
            self.assertFalse(first["persisted"])
            self.assertIn("login/session", first["error"])
            change.assert_called_once()
            stored = db.get_account(account_id)
            self.assertEqual(stored["totp_secret"], "OLDSECRET")
            self.assertEqual(stored["twofa_status"], "active")
            self.assertNotIn("twofa_change_in_flight", stored)

            result = run_twofa_change(item)

        self.assertTrue(result["ok"])
        self.assertTrue(result["persisted"])
        self.assertEqual(result["account_id"], account_id)
        self.assertEqual(db.get_account(account_id)["totp_secret"], "NEWSECRET")
        self.assertEqual(open_profile.call_count, 2)
        self.assertEqual(change.call_count, 2)
        profiles[0].close.assert_called_once_with()
        profiles[0].cleanup.assert_called_once_with()
        profiles[1].close.assert_called_once_with()
        profiles[1].cleanup.assert_called_once_with()

    def test_runner_resumes_enrollment_in_a_later_call_only_after_proven_safe_failure(self):
        account_id = db.insert_account(
            email="resume-browser@example.com",
            access_token="stored-token",
            registration_password="password",
            totp_secret="OLDSECRET",
            twofa_status="active",
        )
        item = TwofaChangeInput("resume-browser@example.com", "password", "OLDSECRET")
        profiles = [
            Mock(driver=Mock(), provider="cloak"),
            Mock(driver=Mock(), provider="cloak"),
        ]

        with (
            patch("core.browser_twofa_change.open_browser_profile", side_effect=profiles) as open_profile,
            patch(
                "core.browser_twofa_change.change_twofa_in_browser",
                side_effect=[
                    {
                        "ok": False,
                        "email": item.email,
                        "remote_disabled": True,
                        "activation_not_submitted": True,
                        "error": "2FA setup failed",
                    },
                    {
                        "ok": True,
                        "email": item.email,
                        "new_totp_secret": "NEWSECRET",
                        "access_token": "fresh-token",
                    },
                ],
            ) as change,
        ):
            first = run_twofa_change(item)
            self.assertFalse(first["ok"])
            self.assertFalse(first["persisted"])
            self.assertTrue(first["remote_disabled"])
            self.assertFalse(first["access_token_saved"])
            change.assert_called_once()
            stored = db.get_account(account_id)
            self.assertIsNone(stored["totp_secret"])
            self.assertEqual(stored["twofa_status"], "failed")
            self.assertIn("2FA setup failed", stored["twofa_error"])
            self.assertTrue(stored["twofa_activation_not_submitted"])
            self.assertNotIn("twofa_change_in_flight", stored)
            self.assertEqual(stored["access_token"], "stored-token")

            result = run_twofa_change(item)

        self.assertTrue(result["ok"])
        self.assertTrue(result["persisted"])
        self.assertEqual(result["account_id"], account_id)
        self.assertEqual(open_profile.call_count, 2)
        self.assertEqual(change.call_count, 2)
        self.assertEqual(change.call_args_list[1].kwargs["access_token"], "stored-token")
        self.assertTrue(change.call_args_list[1].kwargs["resume_after_remote_disable"])
        self.assertEqual(db.get_account(account_id)["totp_secret"], "NEWSECRET")
        for profile in profiles:
            profile.close.assert_called_once_with()
            profile.cleanup.assert_called_once_with()

    def test_runner_retries_after_proxy_acquisition_failure(self):
        item = TwofaChangeInput("proxy-retry@example.com", "password", "OLDSECRET")
        profiles = [Mock(driver=Mock(), provider="cloak")]

        @contextmanager
        def failed_route(*_args, **_kwargs):
            raise RuntimeError("proxy lease unavailable")
            yield  # pragma: no cover - keeps this a generator context manager.

        @contextmanager
        def direct_route(*_args, **_kwargs):
            yield None, "direct"

        with (
            patch(
                "core.browser_twofa_change.preferred_account_proxy",
                side_effect=[failed_route(), direct_route()],
            ) as preferred_proxy,
            patch("core.browser_twofa_change.open_browser_profile", return_value=profiles[0]),
            patch(
                "core.browser_twofa_change.change_twofa_in_browser",
                return_value={
                    "ok": True,
                    "email": item.email,
                    "new_totp_secret": "NEWSECRET",
                    "access_token": "fresh-token",
                },
            ),
        ):
            result = run_twofa_change(item)

        self.assertTrue(result["ok"])
        self.assertEqual(preferred_proxy.call_count, 2)
        profiles[0].close.assert_called_once_with()
        profiles[0].cleanup.assert_called_once_with()

    def test_batch_reports_each_account_progress(self):
        items = [
            TwofaChangeInput("one@example.com", "password", "OLDSECRET"),
            TwofaChangeInput("two@example.com", "password", "OLDSECRET"),
        ]
        events = []

        def run_one(item, *, proxy_lane_id=None, progress_callback=None, progress_index=None):
            progress_callback(progress_index, {"status": "running", "detail": "Đang đăng nhập"})
            return {"ok": True, "persisted": True, "email": item.email, "account_id": 1}

        with (
            patch("core.browser_twofa_change.prepare_rotating_proxy_lanes"),
            patch("core.browser_twofa_change.run_twofa_change", side_effect=run_one),
        ):
            results = run_twofa_change_batch(
                items,
                workers=2,
                progress_callback=lambda index, update: events.append((index, update.copy())),
            )

        self.assertEqual(len(results), 2)
        self.assertEqual(
            [(index, update["status"]) for index, update in events[:2]],
            [(0, "queued"), (1, "queued")],
        )
        for index in range(2):
            statuses = [update["status"] for event_index, update in events if event_index == index]
            self.assertEqual(statuses, ["queued", "running", "success"])


    def test_ambiguous_disable_failure_retains_old_factor_and_blocks_retry(self):
        account_id = db.insert_account(
            email="disable@example.com",
            access_token="old-token",
            registration_password="password",
            totp_secret="OLDSECRET",
            twofa_status="active",
        )
        item = TwofaChangeInput("disable@example.com", "password", "OLDSECRET")
        profile = Mock(driver=Mock(), provider="roxy")
        with (
            patch("core.browser_twofa_change.open_browser_profile", return_value=profile) as open_profile,
            patch(
                "core.browser_twofa_change.change_twofa_in_browser",
                return_value={
                    "ok": False,
                    "email": item.email,
                    "remote_disabled": False,
                    "error": "disable request timed out",
                },
            ) as change,
        ):
            result = run_twofa_change(item)
            retry = run_twofa_change(item)

        self.assertFalse(result["ok"])
        self.assertFalse(result["persisted"])
        self.assertFalse(result["retryable"])
        self.assertIn("disable request timed out", result["error"])
        self.assertFalse(retry["ok"])
        self.assertFalse(retry["retryable"])
        open_profile.assert_called_once()
        change.assert_called_once()
        profile.close.assert_called_once_with()
        profile.cleanup.assert_called_once_with()
        stored = db.get_account(account_id)
        self.assertEqual(stored["totp_secret"], "OLDSECRET")
        self.assertEqual(stored["twofa_status"], "active")
        self.assertIs(stored["twofa_change_in_flight"], True)

    def test_ambiguous_enrollment_failure_retains_old_factor_and_blocks_retry(self):
        account_id = db.insert_account(
            email="old@example.com",
            access_token="old-token",
            registration_password="password",
            totp_secret="OLDSECRET",
            twofa_status="active",
        )
        item = TwofaChangeInput("old@example.com", "password", "OLDSECRET")
        profile = Mock(driver=Mock(), provider="roxy")
        with (
            patch("core.browser_twofa_change.open_browser_profile", return_value=profile) as open_profile,
            patch(
                "core.browser_twofa_change.change_twofa_in_browser",
                return_value={
                    "ok": False,
                    "email": item.email,
                    "remote_disabled": True,
                    "error": "enroll failed",
                },
            ) as change,
        ):
            result = run_twofa_change(item)
            retry = run_twofa_change(item)

        self.assertFalse(result["ok"])
        self.assertFalse(result["persisted"])
        self.assertFalse(result["retryable"])
        self.assertTrue(result["remote_disabled"])
        self.assertIn("enroll failed", result["error"])
        self.assertFalse(retry["ok"])
        self.assertFalse(retry["retryable"])
        open_profile.assert_called_once()
        change.assert_called_once()
        profile.close.assert_called_once_with()
        profile.cleanup.assert_called_once_with()
        stored = db.get_account(account_id)
        self.assertEqual(stored["totp_secret"], "OLDSECRET")
        self.assertEqual(stored["twofa_status"], "active")
        self.assertIs(stored["twofa_change_in_flight"], True)
        self.assertNotIn("twofa_activation_not_submitted", stored)

    def test_empty_new_secret_after_deactivate_retains_old_factor_and_blocks_retry(self):
        account_id = db.insert_account(
            email="old@example.com",
            access_token="old-token",
            registration_password="password",
            totp_secret="OLDSECRET",
            twofa_status="active",
        )
        item = TwofaChangeInput("old@example.com", "password", "OLDSECRET")
        profile = Mock(driver=Mock(), provider="roxy")
        with (
            patch("core.browser_twofa_change.open_browser_profile", return_value=profile) as open_profile,
            patch(
                "core.browser_twofa_change.change_twofa_in_browser",
                return_value={
                    "ok": True,
                    "email": item.email,
                    "remote_disabled": True,
                    "new_totp_secret": "",
                },
            ) as change,
        ):
            result = run_twofa_change(item)
            retry = run_twofa_change(item)

        self.assertFalse(result["ok"])
        self.assertFalse(result["persisted"])
        self.assertFalse(result["retryable"])
        self.assertFalse(result["twofa_updated"])
        self.assertEqual(result["diagnostic_code"], "twofa_setup_failed")
        self.assertTrue(result["remote_disabled"])
        self.assertIn("new TOTP secret was empty", result["error"])
        self.assertFalse(retry["ok"])
        self.assertFalse(retry["retryable"])
        open_profile.assert_called_once()
        change.assert_called_once()
        profile.close.assert_called_once_with()
        profile.cleanup.assert_called_once_with()
        stored = db.get_account(account_id)
        self.assertEqual(stored["totp_secret"], "OLDSECRET")
        self.assertEqual(stored["twofa_status"], "active")
        self.assertIs(stored["twofa_change_in_flight"], True)

    def test_unchanged_returned_totp_seed_does_not_persist_or_start_cleanup(self):
        account_id = db.insert_account(
            email="same-seed@example.com",
            access_token="old-token",
            registration_password="password",
            totp_secret="MZXW6",
            twofa_status="active",
        )
        item = TwofaChangeInput("same-seed@example.com", "password", "MZXW6")
        profile = Mock(driver=Mock(), provider="roxy")
        with (
            patch("core.browser_twofa_change.open_browser_profile", return_value=profile),
            patch("core.browser_twofa_change.change_twofa_in_browser", return_value={
                "ok": True, "email": item.email, "remote_disabled": True,
                "new_totp_secret": "mzxw6===", "access_token": "fresh-token",
            }) as change,
            patch("core.browser_twofa_change.db.update_account_2fa") as persist,
            patch("core.browser_twofa_change.twofa_change_cleanup.run_cleanup") as post_cleanup,
        ):
            result = run_twofa_change(item)

        self.assertFalse(result["ok"])
        self.assertFalse(result["persisted"])
        self.assertFalse(result["twofa_updated"])
        self.assertFalse(result["retryable"])
        self.assertEqual(result["diagnostic_code"], "twofa_secret_unchanged")
        change.assert_called_once()
        persist.assert_not_called()
        post_cleanup.assert_not_called()
        stored = db.get_account(account_id)
        self.assertEqual(stored["totp_secret"], "MZXW6")
        self.assertEqual(stored["twofa_status"], "active")
        self.assertIs(stored["twofa_change_in_flight"], True)
        profile.close.assert_called_once_with()
        profile.cleanup.assert_called_once_with()

    def test_remote_disabled_resume_rejects_returned_existing_seed(self):
        account_id = db.insert_account(
            email="resume-same-seed@example.com",
            access_token="old-token",
            registration_password="password",
            totp_secret="MZXW6",
            twofa_status="active",
        )
        account = db.get_account(account_id)
        owner = __import__("uuid").uuid4().hex
        generation = db.begin_twofa_change(
            account_id,
            owner_id=owner,
            expected_email=account["email"],
            expected_totp_secret=account["totp_secret"],
            expected_generation=account.get("twofa_generation"),
            registration_password="password",
        )
        self.assertTrue(db.update_account_2fa(
            account_id,
            status="failed",
            totp_secret=None,
            error="remote 2FA disabled; replacement failed: safe failure",
            activation_not_submitted=True,
            rotation_owner_id=owner,
            expected_email=account["email"],
            expected_totp_secret=account["totp_secret"],
            expected_generation=generation,
            registration_password="password",
        ))
        item = TwofaChangeInput("resume-same-seed@example.com", "password", "MZXW6")
        profile = Mock(driver=Mock(), provider="roxy")
        with (
            patch("core.browser_twofa_change.open_browser_profile", return_value=profile),
            patch("core.browser_twofa_change.change_twofa_in_browser", return_value={
                "ok": True, "email": item.email, "remote_disabled": True,
                "new_totp_secret": "mzxw6===", "access_token": "fresh-token",
            }),
            patch("core.browser_twofa_change.db.update_account_2fa") as persist,
            patch("core.browser_twofa_change.security_cleanup.run_twofa_security_cleanup") as cleanup,
        ):
            result = run_twofa_change(item)

        self.assertFalse(result["ok"])
        self.assertEqual(result["diagnostic_code"], "twofa_secret_unchanged")
        persist.assert_not_called()
        cleanup.assert_not_called()
        stored = db.get_account(account_id)
        self.assertIsNone(stored["totp_secret"])
        self.assertIs(stored["twofa_change_in_flight"], True)
        profile.close.assert_called_once_with()
        profile.cleanup.assert_called_once_with()

    def test_remote_failure_stays_visible_when_local_failure_state_cannot_be_saved(self):
        account_id = db.insert_account(
            email="old@example.com",
            access_token="old-token",
            registration_password="password",
            totp_secret="OLDSECRET",
            twofa_status="active",
        )
        item = TwofaChangeInput("old@example.com", "password", "OLDSECRET")
        with (
            patch(
                "core.browser_twofa_change.open_browser_profile",
                return_value=Mock(driver=Mock(), provider="roxy"),
            ),
            patch(
                "core.browser_twofa_change.change_twofa_in_browser",
                return_value={
                    "ok": False,
                    "email": item.email,
                    "remote_disabled": True,
                    "activation_not_submitted": True,
                    "error": "enroll failed",
                },
            ) as change,
            patch.object(db, "update_account_2fa", side_effect=RuntimeError("disk failure")) as update_2fa,
        ):
            result = run_twofa_change(item)
            retry = run_twofa_change(item)

        self.assertFalse(result["ok"])
        self.assertFalse(result["persisted"])
        self.assertFalse(result["retryable"])
        self.assertTrue(result["remote_disabled"])
        self.assertIn("enroll failed", result["error"])
        self.assertIn("disk failure", result["warning"])
        self.assertEqual(result["account_id"], account_id)
        self.assertFalse(retry["ok"])
        self.assertFalse(retry["retryable"])
        change.assert_called_once()
        update_2fa.assert_called_once()
        stored = db.get_account(account_id)
        self.assertEqual(stored["totp_secret"], "OLDSECRET")
        self.assertEqual(stored["twofa_status"], "active")
        self.assertIs(stored["twofa_change_in_flight"], True)


if __name__ == "__main__":
    unittest.main()

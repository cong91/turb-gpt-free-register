"""Offline identity binding regressions for TOTP replacement."""
import builtins
import http.client
import io
import json
import os
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


def setUpModule():
    global account_security, browser_twofa_change, _ScriptResponse, SeleniumPageDriver, BrowserSeleniumDriver
    global _real_oauth_login

    if sys.platform == "win32":
        import asyncio.windows_utils  # noqa: F401 - import before blocking subprocesses.

    stack = ExitStack()
    unittest.addModuleCleanup(stack.close)
    root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
    env_path = root / "empty.env"
    env_path.write_text("", encoding="utf-8")
    sqlite_path = root / "turb.sqlite3"
    environment = {key: value for key, value in os.environ.items() if key.upper() in {"SYSTEMROOT", "WINDIR"}}
    environment.update({
        "TURB_ENV_FILE": str(env_path), "HOME": str(root), "USERPROFILE": str(root),
        "APPDATA": str(root), "LOCALAPPDATA": str(root), "TEMP": str(root), "TMP": str(root),
    })
    stack.enter_context(patch.dict(os.environ, environment, clear=True))
    stack.enter_context(patch.object(tempfile, "tempdir", str(root)))
    violations = []
    real_connect = sqlite3.connect

    def reject(*_args, **_kwargs):
        violations.append("network, process, or external operation")
        raise AssertionError("unexpected external operation")

    def deny_bind(sock, address):
        caller = sys._getframe(1)
        if (sock.family == socket.AF_INET6 and address == ("::1", 0)
                and caller.f_globals.get("__name__") == "urllib3.util.connection"
                and caller.f_code.co_name == "_has_ipv6"):
            raise OSError("IPv6 probing disabled in offline tests")
        reject()

    def isolated_connect(database, *args, **kwargs):
        try:
            target = Path(os.fsdecode(database)).resolve()
        except (TypeError, ValueError, OSError) as exc:
            violations.append("invalid SQLite path")
            raise AssertionError("unexpected SQLite path") from exc
        if target != sqlite_path:
            violations.append("non-temporary SQLite path")
            raise AssertionError("unexpected SQLite path")
        return real_connect(database, *args, **kwargs)

    project_root = Path(__file__).resolve().parent.parent
    real_open, real_io_open, real_os_open = builtins.open, io.open, os.open

    def check_file(file, mode="r", flags=0):
        if isinstance(file, int):
            return
        target = Path(os.fsdecode(file)).resolve()
        writing = any(char in mode for char in "wax+") or bool(
            flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        )
        source_file = target.suffix.lower() in {".py", ".pyc", ".pyd", ".dll", ".so"}
        if (writing and not target.is_relative_to(root)) or (
            target.is_relative_to(project_root) and not source_file
        ):
            violations.append("non-temporary file access")
            raise AssertionError("unexpected file access")

    def isolated_open(file, mode="r", *args, **kwargs):
        check_file(file, mode)
        return real_open(file, mode, *args, **kwargs)

    def isolated_io_open(file, mode="r", *args, **kwargs):
        check_file(file, mode)
        return real_io_open(file, mode, *args, **kwargs)

    def isolated_os_open(file, flags, *args, **kwargs):
        check_file(file, flags=flags)
        return real_os_open(file, flags, *args, **kwargs)

    def check_violations():
        if violations:
            raise AssertionError(f"offline guard violations: {violations}")

    unittest.addModuleCleanup(check_violations)
    stack.enter_context(patch.object(builtins, "open", new=isolated_open))
    stack.enter_context(patch.object(io, "open", new=isolated_io_open))
    stack.enter_context(patch.object(os, "open", new=isolated_os_open))
    stack.enter_context(patch.object(sqlite3, "connect", side_effect=isolated_connect))
    stack.enter_context(patch.object(builtins, "input", side_effect=reject))
    for owner, name in (
        (socket.socket, "connect"), (socket.socket, "connect_ex"), (socket.socket, "listen"),
        (socket.socket, "send"), (socket.socket, "sendall"), (socket.socket, "sendto"), (socket.socket, "sendmsg"),
        (ssl.SSLSocket, "connect"), (ssl.SSLSocket, "connect_ex"),
        (socket, "create_connection"), (socket, "getaddrinfo"), (socket, "gethostbyname"),
        (socket, "gethostbyname_ex"), (http.client.HTTPConnection, "connect"),
        (http.client.HTTPSConnection, "connect"), (subprocess, "Popen"),
    ):
        if hasattr(owner, name):
            stack.enter_context(patch.object(owner, name, side_effect=reject))
    stack.enter_context(patch.object(socket.socket, "bind", new=deny_bind))

    import requests
    from curl_cffi import Curl
    from curl_cffi.aio import AsyncCurl
    from curl_cffi.requests import AsyncSession as AsyncCurlSession
    from curl_cffi.requests import Session as CurlSession
    for owner, name in (
        (requests.Session, "request"), (CurlSession, "request"), (CurlSession, "ws_connect"),
        (AsyncCurlSession, "request"), (AsyncCurlSession, "ws_connect"),
        (Curl, "perform"), (AsyncCurl, "socket_action"),
    ):
        stack.enter_context(patch.object(owner, name, side_effect=reject))

    from core import app_state_db
    stack.enter_context(patch.object(app_state_db, "APP_STATE_DB_PATH", sqlite_path))
    from core import account_liveness, account_security, browser_twofa_change, db
    from core.browser_selenium_adapter import SeleniumPageDriver
    from core.browser_transport import _ScriptResponse
    from core.cloakbrowser_driver import BrowserSeleniumDriver

    _real_oauth_login = account_liveness.login_account_via_oauth
    for name, value in {
        "_DATA_DIR": root,
        "_LEGACY_DATA_DIR": root / "legacy",
        "_LOG_DIR": root / "logs",
        "_SQLITE_PATH": sqlite_path,
        "_DEFAULT_SQLITE_PATH": sqlite_path,
        "_ACCOUNTS_JSON": root / "accounts.json",
        "_ACCOUNTS_TXT": root / "accounts.txt",
        "_TOKENS_TXT": root / "tokens.txt",
        "_OUTLOOK_JSON": root / "outlook.json",
        "_JOBS_JSON": root / "jobs.json",
        "_VIEWER_HTML": root / "viewer.html",
        "_SQLITE_READY": False,
        "_SQLITE_READY_PATH": None,
    }.items():
        stack.enter_context(patch.object(db, name, value))

    for owner, name in (
        (browser_twofa_change, "preferred_account_proxy"),
        (browser_twofa_change, "open_browser_profile"),
        (account_security, "_login_existing_account"),
        (account_liveness, "login_account_via_oauth"),
        (account_liveness, "_network_preflight_with_retry"),
        (account_liveness, "wait_for_otp"),
        (browser_twofa_change.twofa_change_post_auth, "run_twofa_post_auth"),
        (browser_twofa_change.twofa_change_cleanup, "run_cleanup"),
        (db, "get_account_by_email"), (db, "claim_twofa_change"),
        (db, "release_twofa_change"), (db, "update_account_2fa"),
        (db, "update_account_access_token"),
    ):
        stack.enter_context(patch.object(owner, name, side_effect=reject))


class TwofaTokenIdentityTests(unittest.TestCase):
    def test_unverified_stored_token_never_reaches_transport_save_or_logs(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token_a, token_b = "fixture-token-account-a", "fixture-token-account-b"
        info_url = "https://chatgpt.com/backend-api/accounts/mfa_info"
        disable_url = "https://chatgpt.com/backend-api/accounts/mfa/user/disable_in_house"
        for resume in (False, True):
            with self.subTest(resume=resume):
                driver = Mock(current_url="https://chatgpt.com/")
                profile = SimpleNamespace(provider="cloak", driver=driver, close=Mock(), cleanup=Mock())
                account = {
                    "id": 7, "email": item.email, "access_token": token_b,
                    "totp_secret": item.current_totp_secret, "twofa_generation": "snapshot-generation",
                }
                if resume:
                    account.update({
                        "twofa_status": "failed", "totp_secret": "",
                        "twofa_error": "remote 2fa disabled; replacement failed: setup",
                        "twofa_activation_not_submitted": True,
                    })
                transport = Mock(device_id="device")
                transport.get_chatgpt_headers.return_value = {}
                transport.navigator_language.return_value = "en-US"
                transport.get.return_value = _ScriptResponse({
                    "status": 200, "url": info_url,
                    "json": {"factors": {"totp": [{"id": "factor"}]}},
                })
                transport.post.return_value = _ScriptResponse({"status": 200, "url": disable_url, "json": {}})
                session = {"accessToken": token_a, "user": {"email": item.email}}
                with (
                    patch.object(browser_twofa_change.db, "get_account_by_email", return_value=account),
                    patch.object(browser_twofa_change.db, "claim_twofa_change", return_value={
                        "account_id": 7, "created": False, "generation": "claimed-generation",
                        "access_token": token_b,
                    }) as claim,
                    patch.object(browser_twofa_change.db, "release_twofa_change") as release,
                    patch.object(browser_twofa_change.db, "update_account_access_token", return_value=True) as save_token,
                    patch.object(browser_twofa_change.db, "update_account_2fa", return_value=True) as save_factor,
                    patch.object(browser_twofa_change, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
                    patch.object(browser_twofa_change, "open_browser_profile", return_value=profile),
                    patch.object(account_security, "_read_chatgpt_session_once", return_value=session) as read_session,
                    patch.object(account_security, "_login_existing_account") as login,
                    patch.object(account_security, "BrowserPageTransport", return_value=transport),
                    patch.object(account_security, "setup_2fa_in_page", return_value="NEWTOTPFIXTURE") as enroll,
                    patch.object(browser_twofa_change.twofa_change_post_auth, "run_twofa_post_auth") as post_auth,
                    patch.object(browser_twofa_change.twofa_change_cleanup, "run_cleanup", return_value={
                        "status": "complete", "passkeys_removed": True, "logout_all_confirmed": True,
                    }) as cleanup,
                    self.assertLogs("core", level="INFO") as logged,
                ):
                    result = browser_twofa_change.run_twofa_change(item)

                self.assertTrue(result["ok"])
                self.assertTrue(result["persisted"])
                self.assertTrue(result["access_token_saved"])
                claim.assert_called_once()
                claim_kwargs = claim.call_args.kwargs
                self.assertTrue(claim_kwargs["owner_id"])
                self.assertEqual(claim_kwargs, {
                    "email": item.email, "owner_id": claim_kwargs["owner_id"], "expected_account_id": 7,
                    "expected_totp_secret": "" if resume else item.current_totp_secret,
                    "expected_generation": "snapshot-generation", "registration_password": item.password,
                    "resume_after_remote_disable": resume,
                })
                release.assert_not_called()
                self.assertEqual(read_session.call_count, 1 if resume else 2)
                self.assertTrue(all(call.args == (driver,) for call in read_session.call_args_list))
                login.assert_not_called()
                self.assertEqual(transport.get.call_count, 0 if resume else 1)
                self.assertEqual(transport.post.call_count, 0 if resume else 1)
                if not resume:
                    for request in (transport.get.call_args, transport.post.call_args):
                        self.assertEqual(request.kwargs["headers"]["authorization"], f"Bearer {token_a}")
                    self.assertFalse(transport.post.call_args.kwargs["allow_redirects"])
                enroll.assert_called_once_with(driver, item.email, access_token=token_a, retry_enroll=False)
                save_token.assert_not_called()
                save_factor.assert_called_once()
                self.assertEqual(save_factor.call_args.args, (7,))
                self.assertEqual(save_factor.call_args.kwargs["status"], "active")
                self.assertEqual(save_factor.call_args.kwargs["totp_secret"], "NEWTOTPFIXTURE")
                self.assertEqual(save_factor.call_args.kwargs["access_token"], token_a)
                self.assertEqual(save_factor.call_args.kwargs["rotation_owner_id"], claim_kwargs["owner_id"])
                self.assertEqual(save_factor.call_args.kwargs["expected_email"], item.email)
                self.assertEqual(save_factor.call_args.kwargs["expected_totp_secret"], "" if resume else item.current_totp_secret)
                self.assertEqual(save_factor.call_args.kwargs["expected_generation"], "claimed-generation")
                self.assertEqual(post_auth.call_args.kwargs["access_token"], token_a)
                self.assertEqual(cleanup.call_args.kwargs["access_token"], token_a)
                self.assertEqual(cleanup.call_args.kwargs["claim_owner_id"], save_factor.call_args.kwargs["claim_owner_id"])
                self.assertEqual(cleanup.call_args.kwargs["generation"], "claimed-generation")
                outputs = (transport.mock_calls, enroll.mock_calls, save_token.mock_calls, save_factor.mock_calls,
                           post_auth.mock_calls, cleanup.mock_calls, result, logged.output)
                self.assertNotIn(token_b, repr(outputs))
                for secret in (item.password, item.current_totp_secret, token_a, "NEWTOTPFIXTURE"):
                    self.assertNotIn(secret, " ".join(logged.output))

    def test_matching_token_is_used_by_actual_disable_transport(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token = "fixture-token-account-a"
        session = {"accessToken": token, "user": {"email": item.email}}
        driver = Mock(current_url="https://chatgpt.com/")
        transport = Mock(device_id="device")
        transport.get_chatgpt_headers.return_value = {}
        transport.navigator_language.return_value = "en-US"
        info_url = "https://chatgpt.com/backend-api/accounts/mfa_info"
        disable_url = "https://chatgpt.com/backend-api/accounts/mfa/user/disable_in_house"
        transport.get.return_value = _ScriptResponse({
            "status": 200, "url": info_url, "json": {"factors": {"totp": [{"id": "factor"}]}},
        })
        transport.post.return_value = _ScriptResponse({"status": 200, "url": disable_url, "json": {}})
        with (
            patch.object(account_security, "_read_chatgpt_session_once", return_value=session),
            patch.object(account_security, "BrowserPageTransport", return_value=transport),
            patch.object(account_security, "setup_2fa_in_page", return_value="NEWTOTPFIXTURE") as enroll,
        ):
            result = account_security.change_twofa_in_browser(
                driver, item, access_token=token, keep_session=True,
            )
        self.assertTrue(result["ok"])
        self.assertEqual(transport.get.call_args.kwargs["headers"]["authorization"], f"Bearer {token}")
        self.assertEqual(transport.post.call_args.args[0], disable_url)
        self.assertEqual(transport.post.call_args.kwargs["headers"]["authorization"], f"Bearer {token}")
        self.assertIs(transport.post.call_args.kwargs["allow_redirects"], False)
        enroll.assert_called_once_with(driver, item.email, access_token=token, retry_enroll=False)

    def test_token_rotated_after_disable_is_verified_before_enrollment(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        original, rotated = "original-token", "rotated-token"
        initial = {"accessToken": original, "user": {"email": item.email}}
        current = {"accessToken": rotated, "user": {"email": " ACCOUNT-A@example.invalid "}}
        for needs_login in (False, True):
            with self.subTest(needs_login=needs_login):
                driver = Mock(current_url="https://chatgpt.com/")
                transport = Mock(device_id="device")
                transport.get_chatgpt_headers.side_effect = lambda **_kwargs: {}
                transport.navigator_language.return_value = "en-US"
                transport.get.return_value = _ScriptResponse({
                    "status": 200, "url": "https://chatgpt.com/backend-api/accounts/mfa_info",
                    "json": {"factors": {"totp": [{"id": "factor"}]}},
                })
                events = []
                sessions = iter(([{"_http_status": 200}] if needs_login else []) + [initial, current])

                def read_session(received_driver, expected=driver, observed=events, responses=sessions):
                    self.assertIs(received_driver, expected)
                    observed.append("session")
                    return next(responses)

                def post(*_args, observed=events, **_kwargs):
                    observed.append("disable")
                    return _ScriptResponse({
                        "status": 200,
                        "url": "https://chatgpt.com/backend-api/accounts/mfa/user/disable_in_house",
                    })

                transport.post.side_effect = post
                with (
                    patch.object(account_security, "_read_chatgpt_session_once", side_effect=read_session),
                    patch.object(account_security, "_login_and_get_access_token", return_value=original) as login,
                    patch.object(account_security, "BrowserPageTransport", return_value=transport),
                    patch.object(account_security, "setup_2fa_in_page", side_effect=lambda *_a, observed=events, **_k: (
                        observed.append("enroll") or "NEWTOTPFIXTURE"
                    )) as enroll,
                    self.assertLogs("core.account_security", level="INFO") as logged,
                ):
                    result = account_security.change_twofa_in_browser(driver, item, keep_session=True)
                self.assertTrue(result["ok"])
                self.assertEqual(result["access_token"], rotated)
                self.assertEqual(events, (["session"] if needs_login else []) + [
                    "session", "disable", "session", "enroll",
                ])
                self.assertEqual(login.call_count, int(needs_login))
                transport.post.assert_called_once()
                self.assertEqual(transport.post.call_args.kwargs["headers"]["authorization"], f"Bearer {original}")
                enroll.assert_called_once_with(driver, item.email, access_token=rotated, retry_enroll=False)
                for secret in (original, rotated, item.password, item.current_totp_secret, "NEWTOTPFIXTURE"):
                    self.assertNotIn(secret, " ".join(logged.output))

    def test_invalid_session_after_disable_stops_before_enroll_without_leaking_tokens(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        original, unknown = "original-token", "unknown-session-token"
        initial = {"accessToken": original, "user": {"email": item.email}}
        invalid_sessions = (
            {"accessToken": unknown, "user": {"email": "account-b@example.invalid"}},
            {"accessToken": unknown, "user": {}},
            {"accessToken": "", "user": {"email": item.email}},
            {"_http_status": 200},
            None,
            TimeoutError(f"{unknown} {item.password} {item.current_totp_secret} 654321"),
        )
        for needs_login in (False, True):
            for invalid in invalid_sessions:
                with self.subTest(needs_login=needs_login, invalid=type(invalid).__name__):
                    driver = Mock(current_url="https://chatgpt.com/")
                    transport = Mock(device_id="device")
                    transport.get_chatgpt_headers.return_value = {}
                    transport.navigator_language.return_value = "en-US"
                    transport.get.return_value = _ScriptResponse({
                        "status": 200, "url": "https://chatgpt.com/backend-api/accounts/mfa_info",
                        "json": {"factors": {"totp": [{"id": "factor"}]}},
                    })
                    transport.post.return_value = _ScriptResponse({
                        "status": 200,
                        "url": "https://chatgpt.com/backend-api/accounts/mfa/user/disable_in_house",
                    })
                    sessions = ([{"_http_status": 200}] if needs_login else []) + [initial, invalid]
                    with (
                        patch.object(account_security, "_read_chatgpt_session_once", side_effect=sessions) as read_session,
                        patch.object(account_security, "_login_and_get_access_token", return_value=original) as login,
                        patch.object(account_security, "_oauth_login_and_get_access_token") as oauth,
                        patch.object(account_security, "BrowserPageTransport", return_value=transport),
                        patch.object(account_security, "setup_2fa_in_page") as enroll,
                        self.assertLogs("core.account_security", level="INFO") as logged,
                    ):
                        result = account_security.change_twofa_in_browser(driver, item)
                    self.assertFalse(result["ok"])
                    self.assertTrue(result["remote_disabled"])
                    self.assertIs(result.get("activation_not_submitted"), True)
                    self.assertIsNot(result.get("remote_change_not_started"), True)
                    self.assertIs(result.get("retryable"), False)
                    self.assertNotIn("access_token", result)
                    self.assertEqual(read_session.call_count, len(sessions))
                    self.assertTrue(all(call.args == (driver,) for call in read_session.call_args_list))
                    self.assertEqual(login.call_count, int(needs_login))
                    oauth.assert_not_called()
                    transport.get.assert_called_once()
                    transport.post.assert_called_once()
                    enroll.assert_not_called()
                    driver.get.assert_not_called()
                    for secret in (original, unknown, item.password, item.current_totp_secret, "654321"):
                        self.assertNotIn(secret, repr(result) + " ".join(logged.output))

    def test_session_token_reaches_actual_enroll_and_activation_transports(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token_a, token_b = "fixture-token-account-a", "fixture-token-account-b"
        info_url = "https://chatgpt.com/backend-api/accounts/mfa_info"
        disable_url = "https://chatgpt.com/backend-api/accounts/mfa/user/disable_in_house"
        enroll_url = "https://chatgpt.com/backend-api/accounts/mfa/enroll"
        activate_url = "https://chatgpt.com/backend-api/accounts/mfa/user/activate_enrollment"
        for resume in (False, True):
            with self.subTest(resume=resume):
                driver = Mock(current_url="https://chatgpt.com/")
                transport = Mock(device_id="device")
                transport.get_chatgpt_headers.return_value = {}
                transport.navigator_language.return_value = "en-US"
                transport.get.return_value = _ScriptResponse({
                    "status": 200, "url": info_url,
                    "json": {"factors": {"totp": [{"id": "factor"}]}},
                })
                responses = [
                    _ScriptResponse({"status": 200, "url": enroll_url, "json": {
                        "secret": "AAAAAAAAAAAAAAAAAAAAAAAA", "session_id": "fixture-session",
                    }}),
                    _ScriptResponse({"status": 200, "url": activate_url, "json": {"success": True}}),
                ]
                if not resume:
                    responses.insert(0, _ScriptResponse({"status": 200, "url": disable_url, "json": {}}))
                transport.post.side_effect = responses
                with (
                    patch.object(account_security, "_read_chatgpt_session_once", return_value={
                        "accessToken": token_a, "user": {"email": item.email},
                    }),
                    patch.object(account_security, "BrowserPageTransport", return_value=transport),
                    patch("core.twofa_setup.BrowserPageTransport", return_value=transport),
                    patch("core.chatgpt_bootstrap.authenticated_bootstrap") as bootstrap,
                    patch("core.twofa_setup._open_twofa_action"),
                    patch("core.twofa_setup.human_delay"),
                    patch("core.twofa_setup.pyotp.TOTP") as totp,
                    self.assertLogs("core", level="INFO") as logged,
                ):
                    totp.return_value.now.return_value = "123456"
                    result = account_security.change_twofa_in_browser(
                        driver, item, access_token=token_b,
                        resume_after_remote_disable=resume, keep_session=True,
                    )
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["access_token"], token_a)
                self.assertEqual(bootstrap.call_args.args, (transport, token_a))
                totp.assert_called_once_with("AAAAAAAAAAAAAAAAAAAAAAAA")
                self.assertEqual(json.loads(transport.post.call_args_list[-1].kwargs["data"])["code"], "123456")
                expected_urls = [enroll_url, activate_url] if resume else [disable_url, enroll_url, activate_url]
                self.assertEqual([call.args[0] for call in transport.post.call_args_list], expected_urls)
                for request in transport.post.call_args_list:
                    self.assertEqual(request.kwargs["headers"]["authorization"], f"Bearer {token_a}")
                    self.assertFalse(request.kwargs["allow_redirects"])
                self.assertNotIn(token_b, repr(transport.mock_calls) + repr(result) + " ".join(logged.output))
                self.assertNotIn(token_a, " ".join(logged.output))
                self.assertNotIn("123456", " ".join(logged.output))

    def test_identity_failures_block_disable_and_resume_enrollment(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token = "fixture-token-account-a"
        cases = (
            None,
            {},
            {"accessToken": token, "user": {"email": "account-b@example.invalid"}},
            {"accessToken": token, "user": {}},
            {"accessToken": token, "user": {"email": [item.email]}},
            {"accessToken": "", "user": {"email": item.email}},
            {"accessToken": [token], "user": {"email": item.email}},
            {"_http_status": 200, "user": None},
            {"_http_status": 200, "WARNING_BANNER": True},
        )
        for resume in (False, True):
            for supplied in (token, None):
                for session in cases:
                    with self.subTest(resume=resume, supplied=bool(supplied), session=session):
                        driver = Mock(current_url="https://chatgpt.com/")
                        with (
                            patch.object(account_security, "_read_chatgpt_session_once", return_value=session),
                            patch.object(account_security, "deactivate_2fa_in_page") as disable,
                            patch.object(account_security, "setup_2fa_in_page") as enroll,
                            patch.object(account_security, "_login_and_get_access_token") as login,
                            patch.object(account_security, "_oauth_login_and_get_access_token") as oauth_login,
                        ):
                            result = account_security.change_twofa_in_browser(
                                driver, item, access_token=supplied, resume_after_remote_disable=resume,
                            )
                        self.assertFalse(result["ok"])
                        self.assertIs(result["retryable"], False)
                        self.assertNotIn("access_token", result)
                        self.assertEqual(result["remote_disabled"], resume)
                        self.assertIs(result.get("activation_not_submitted"), True if resume else None)
                        self.assertIs(result.get("remote_change_not_started"), None if resume else True)
                        disable.assert_not_called()
                        enroll.assert_not_called()
                        login.assert_not_called()
                        oauth_login.assert_not_called()
                        driver.get.assert_not_called()

    def test_verified_stored_token_changes_and_resumes(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token = "fixture-token-account-a"
        session = {"accessToken": token, "user": {"email": " ACCOUNT-A@example.invalid "}}
        for resume in (False, True):
            for supplied in (token, "other-token", None):
                with self.subTest(resume=resume, supplied=supplied):
                    driver = Mock(current_url="https://chatgpt.com/")
                    events = []
                    with (
                        patch.object(account_security, "_read_chatgpt_session_once", return_value=session),
                        patch.object(account_security, "_login_and_get_access_token") as login,
                        patch.object(account_security, "deactivate_2fa_in_page", side_effect=lambda *_a, _events=events, **_k: _events.append("disable")) as disable,
                        patch.object(account_security, "setup_2fa_in_page", side_effect=lambda *_a, _events=events, **_k: _events.append("enroll") or "NEWTOTPFIXTURE") as enroll,
                        self.assertLogs("core.account_security", level="INFO") as logged,
                    ):
                        result = account_security.change_twofa_in_browser(
                            driver, item, access_token=supplied, resume_after_remote_disable=resume,
                            keep_session=True,
                        )
                    self.assertTrue(result["ok"])
                    self.assertEqual(result["access_token"], token)
                    self.assertEqual(events, ["enroll"] if resume else ["disable", "enroll"])
                    self.assertEqual(disable.call_count, 0 if resume else 1)
                    if not resume:
                        disable.assert_called_once_with(driver, access_token=token)
                    enroll.assert_called_once_with(driver, item.email, access_token=token, retry_enroll=False)
                    login.assert_not_called()
                    for secret in (item.password, item.current_totp_secret, token, "NEWTOTPFIXTURE"):
                        self.assertNotIn(secret, " ".join(logged.output))

    def test_empty_browser_session_logs_in_and_binds_the_new_token(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        driver = Mock(current_url="https://chatgpt.com/")
        session = {"accessToken": "fresh-token", "user": {"email": item.email}}
        for resume in (False, True):
            for supplied in ("stored-token", None):
                with self.subTest(resume=resume, supplied=supplied):
                    with (
                        patch.object(account_security, "_read_chatgpt_session_once", side_effect=[
                            {"_http_status": 200}, session, session,
                        ]) as read_session,
                        patch.object(account_security, "_login_and_get_access_token", return_value="fresh-token") as login,
                        patch.object(account_security, "deactivate_2fa_in_page", return_value=True) as disable,
                        patch.object(account_security, "setup_2fa_in_page", return_value="NEWTOTPFIXTURE") as enroll,
                    ):
                        result = account_security.change_twofa_in_browser(
                            driver, item, access_token=supplied, keep_session=True,
                            resume_after_remote_disable=resume,
                        )
                    self.assertTrue(result["ok"])
                    self.assertEqual(read_session.call_count, 2 if resume else 3)
                    login.assert_called_once_with(driver, item)
                    self.assertEqual(disable.call_count, 0 if resume else 1)
                    if not resume:
                        disable.assert_called_once_with(driver, access_token="fresh-token")
                    enroll.assert_called_once_with(
                        driver, item.email, access_token="fresh-token", retry_enroll=False,
                    )

    def test_login_after_expired_token_requires_fresh_identity_before_retry(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        driver = Mock(current_url="https://chatgpt.com/")
        stored_session = {"accessToken": "stored-token", "user": {"email": item.email}}
        wrong_session = {"accessToken": "wrong-token", "user": {"email": "account-b@example.invalid"}}
        with (
            patch.object(account_security, "_read_chatgpt_session_once", side_effect=[stored_session, wrong_session]),
            patch.object(account_security, "_login_existing_account", return_value=wrong_session) as login,
            patch.object(account_security, "deactivate_2fa_in_page", side_effect=account_security._MfaAuthRejectedError(
                "HTTP 401", disable_submitted=False,
            )) as disable,
            patch.object(account_security, "setup_2fa_in_page") as enroll,
        ):
            result = account_security.change_twofa_in_browser(
                driver, item, access_token="stored-token", keep_session=True,
            )
        self.assertFalse(result["ok"])
        self.assertTrue(result["remote_change_not_started"])
        self.assertNotIn("access_token", result)
        disable.assert_called_once_with(driver, access_token="stored-token")
        login.assert_called_once()
        enroll.assert_not_called()

    def test_rotated_browser_token_is_the_only_token_persisted_after_login(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        stored, login_token, current = "stale-stored-token", "login-token", "rotated-browser-token"
        driver = Mock(current_url="https://chatgpt.com/")
        profile = SimpleNamespace(provider="cloak", driver=driver, close=Mock(), cleanup=Mock())
        login_session = {"accessToken": login_token, "user": {"email": item.email}}
        current_session = {"accessToken": current, "user": {"email": item.email}}
        with (
            patch.object(browser_twofa_change.db, "get_account_by_email", return_value={
                "id": 7, "email": item.email, "access_token": stored,
                "totp_secret": item.current_totp_secret, "twofa_generation": "snapshot-generation",
            }),
            patch.object(browser_twofa_change.db, "claim_twofa_change", return_value={
                "account_id": 7, "created": False, "generation": "claimed-generation", "access_token": stored,
            }) as claim,
            patch.object(browser_twofa_change.db, "release_twofa_change") as release,
            patch.object(browser_twofa_change.db, "update_account_access_token", return_value=True) as save_token,
            patch.object(browser_twofa_change.db, "update_account_2fa", return_value=True) as save_factor,
            patch.object(browser_twofa_change, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
            patch.object(browser_twofa_change, "open_browser_profile", return_value=profile),
            patch.object(account_security, "_read_chatgpt_session_once", side_effect=[
                {"_http_status": 200}, current_session, current_session,
            ]),
            patch.object(account_security, "_login_existing_account", return_value=login_session),
            patch.object(account_security, "deactivate_2fa_in_page", return_value=True) as disable,
            patch.object(account_security, "setup_2fa_in_page", return_value="NEWTOTPFIXTURE") as enroll,
            patch.object(browser_twofa_change.twofa_change_post_auth, "run_twofa_post_auth") as post_auth,
            patch.object(browser_twofa_change.twofa_change_cleanup, "run_cleanup", return_value={
                "status": "complete", "passkeys_removed": True, "logout_all_confirmed": True,
            }) as cleanup,
            self.assertLogs("core", level="INFO") as logged,
        ):
            result = browser_twofa_change.run_twofa_change(item)
        self.assertTrue(result["ok"])
        self.assertTrue(result["access_token_saved"])
        disable.assert_called_once_with(driver, access_token=current)
        enroll.assert_called_once_with(driver, item.email, access_token=current, retry_enroll=False)
        claim.assert_called_once()
        claim_kwargs = claim.call_args.kwargs
        self.assertTrue(claim_kwargs["owner_id"])
        self.assertEqual(claim_kwargs, {
            "email": item.email, "owner_id": claim_kwargs["owner_id"], "expected_account_id": 7,
            "expected_totp_secret": item.current_totp_secret, "expected_generation": "snapshot-generation",
            "registration_password": item.password, "resume_after_remote_disable": False,
        })
        release.assert_not_called()
        save_token.assert_not_called()
        save_factor.assert_called_once()
        self.assertEqual(save_factor.call_args.args, (7,))
        self.assertEqual(save_factor.call_args.kwargs["status"], "active")
        self.assertEqual(save_factor.call_args.kwargs["totp_secret"], "NEWTOTPFIXTURE")
        self.assertEqual(save_factor.call_args.kwargs["access_token"], current)
        self.assertEqual(save_factor.call_args.kwargs["rotation_owner_id"], claim_kwargs["owner_id"])
        self.assertEqual(save_factor.call_args.kwargs["expected_email"], item.email)
        self.assertEqual(save_factor.call_args.kwargs["expected_totp_secret"], item.current_totp_secret)
        self.assertEqual(save_factor.call_args.kwargs["expected_generation"], "claimed-generation")
        self.assertEqual(post_auth.call_args.kwargs["access_token"], current)
        self.assertEqual(cleanup.call_args.kwargs["access_token"], current)
        self.assertEqual(cleanup.call_args.kwargs["claim_owner_id"], save_factor.call_args.kwargs["claim_owner_id"])
        self.assertEqual(cleanup.call_args.kwargs["generation"], "claimed-generation")
        for stale in (stored, login_token):
            self.assertNotIn(stale, repr((disable.mock_calls, enroll.mock_calls, save_factor.mock_calls,
                                          post_auth.mock_calls, cleanup.mock_calls, result)))
        for secret in (stored, login_token, current, item.password, item.current_totp_secret):
            self.assertNotIn(secret, repr(result) + " ".join(logged.output))

    def test_mfa_401_after_login_never_persists_rejected_token(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        stored_token, current_token = "stale-stored-token", "fresh-browser-token"
        info_url = "https://chatgpt.com/backend-api/accounts/mfa_info"
        disable_url = "https://chatgpt.com/backend-api/accounts/mfa/user/disable_in_house"
        enroll_url = "https://chatgpt.com/backend-api/accounts/mfa/enroll"
        activate_url = "https://chatgpt.com/backend-api/accounts/mfa/user/activate_enrollment"
        session = {"accessToken": current_token, "user": {"email": item.email}}
        for rejected_endpoint in ("lookup", "disable", "enroll", "activate"):
            with self.subTest(rejected_endpoint=rejected_endpoint):
                driver = Mock(current_url="https://chatgpt.com/")
                profile = SimpleNamespace(provider="cloak", driver=driver, close=Mock(), cleanup=Mock())
                transport = Mock(device_id="device")
                transport.get_chatgpt_headers.return_value = {}
                transport.navigator_language.return_value = "en-US"
                transport.get.return_value = _ScriptResponse({
                    "status": 401 if rejected_endpoint == "lookup" else 200,
                    "url": info_url, "json": {"factors": {"totp": [{"id": "factor"}]}},
                    "text": f"{current_token} {item.password} {item.current_totp_secret} 654321",
                })
                transport.post.side_effect = [
                    _ScriptResponse({"status": 401 if rejected_endpoint == "disable" else 200, "url": disable_url}),
                    _ScriptResponse({"status": 401 if rejected_endpoint == "enroll" else 200, "url": enroll_url, "json": {
                        "secret": "AAAAAAAAAAAAAAAAAAAAAAAA", "session_id": "fixture-session",
                    }}),
                    _ScriptResponse({"status": 401, "url": activate_url}),
                ]
                with (
                    patch.object(browser_twofa_change.db, "get_account_by_email", return_value={
                        "id": 7, "email": item.email, "access_token": stored_token,
                        "totp_secret": item.current_totp_secret, "twofa_generation": "snapshot-generation",
                    }),
                    patch.object(browser_twofa_change.db, "claim_twofa_change", return_value={
                        "account_id": 7, "created": False, "generation": "claimed-generation",
                        "access_token": stored_token,
                    }) as claim,
                    patch.object(browser_twofa_change.db, "release_twofa_change", return_value=True) as release,
                    patch.object(browser_twofa_change.db, "update_account_2fa") as save_factor,
                    patch.object(browser_twofa_change.db, "update_account_access_token") as save_token,
                    patch.object(browser_twofa_change, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
                    patch.object(browser_twofa_change, "open_browser_profile", return_value=profile),
                    patch.object(account_security, "_read_chatgpt_session_once", side_effect=[
                        {"_http_status": 200}, session, session,
                    ]),
                    patch.object(account_security, "_login_existing_account", return_value=session),
                    patch.object(account_security, "BrowserPageTransport", return_value=transport),
                    patch("core.twofa_setup.BrowserPageTransport", return_value=transport),
                    patch("core.chatgpt_bootstrap.authenticated_bootstrap"),
                    patch("core.twofa_setup._open_twofa_action"),
                    patch("core.twofa_setup.human_delay"),
                    patch("core.twofa_setup.pyotp.TOTP") as totp,
                    patch.object(account_security, "setup_2fa_in_page", wraps=account_security.setup_2fa_in_page) as enroll,
                    self.assertLogs("core", level="INFO") as logged,
                ):
                    totp.return_value.now.return_value = "123456"
                    result = browser_twofa_change.run_twofa_change(item)
                self.assertFalse(result["ok"])
                self.assertFalse(result["access_token_saved"])
                self.assertEqual(result.get("remote_change_not_started"), True if rejected_endpoint == "lookup" else None)
                self.assertEqual(result["remote_disabled"], rejected_endpoint in {"enroll", "activate"})
                claim.assert_called_once()
                claim_kwargs = claim.call_args.kwargs
                self.assertTrue(claim_kwargs["owner_id"])
                self.assertEqual(claim_kwargs, {
                    "email": item.email, "owner_id": claim_kwargs["owner_id"], "expected_account_id": 7,
                    "expected_totp_secret": item.current_totp_secret, "expected_generation": "snapshot-generation",
                    "registration_password": item.password, "resume_after_remote_disable": False,
                })
                save_token.assert_not_called()
                save_factor.assert_not_called()
                self.assertEqual(release.call_count, int(rejected_endpoint == "lookup"))
                if rejected_endpoint == "lookup":
                    release.assert_called_once_with(
                        7, owner_id=claim_kwargs["owner_id"], expected_email=item.email,
                        expected_totp_secret=item.current_totp_secret, expected_generation="claimed-generation",
                        failure_error=None,
                    )
                else:
                    self.assertIs(result["retryable"], False)
                self.assertEqual(enroll.call_count, int(rejected_endpoint in {"enroll", "activate"}))
                self.assertEqual(transport.post.call_count, {"lookup": 0, "disable": 1, "enroll": 2, "activate": 3}[rejected_endpoint])
                self.assertEqual(transport.get.call_args.kwargs["headers"]["authorization"], f"Bearer {current_token}")
                self.assertNotIn(stored_token, repr(transport.mock_calls) + repr(result))
                for secret in (stored_token, current_token, item.password, item.current_totp_secret, "654321", "123456"):
                    self.assertNotIn(secret, repr(result) + " ".join(logged.output))

    def test_rejected_browser_token_cannot_be_reused_after_login(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token = "rejected-browser-token"
        session = {"accessToken": token, "user": {"email": item.email}}
        info_url = "https://chatgpt.com/backend-api/accounts/mfa_info"
        transport = Mock(device_id="device")
        transport.get_chatgpt_headers.return_value = {}
        transport.navigator_language.return_value = "en-US"
        transport.get.return_value = _ScriptResponse({"status": 401, "url": info_url})
        with (
            patch.object(account_security, "_read_chatgpt_session_once", side_effect=[session, session]),
            patch.object(account_security, "_login_existing_account", return_value=session) as login,
            patch.object(account_security, "BrowserPageTransport", return_value=transport),
            patch.object(account_security, "setup_2fa_in_page") as enroll,
        ):
            result = account_security.change_twofa_in_browser(
                Mock(current_url="https://chatgpt.com/"), item,
                access_token="stale-stored-token", keep_session=True,
            )
        self.assertFalse(result["ok"])
        self.assertNotIn("access_token", result)
        self.assertTrue(result["remote_change_not_started"])
        login.assert_called_once()
        transport.get.assert_called_once()
        transport.post.assert_not_called()
        enroll.assert_not_called()
        self.assertNotIn(token, repr(result))

    def test_401_then_login_failure_never_returns_rejected_token(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token = "rejected-browser-token"
        session = {"accessToken": token, "user": {"email": item.email}}
        info_url = "https://chatgpt.com/backend-api/accounts/mfa_info"
        disable_url = "https://chatgpt.com/backend-api/accounts/mfa/user/disable_in_house"
        for rejected_endpoint in ("lookup", "disable"):
            with self.subTest(rejected_endpoint=rejected_endpoint):
                transport = Mock(device_id="device")
                transport.get_chatgpt_headers.return_value = {}
                transport.navigator_language.return_value = "en-US"
                transport.get.return_value = _ScriptResponse({
                    "status": 401 if rejected_endpoint == "lookup" else 200,
                    "url": info_url, "json": {"factors": {"totp": [{"id": "factor"}]}},
                })
                transport.post.return_value = _ScriptResponse({"status": 401, "url": disable_url})
                with (
                    patch.object(account_security, "_read_chatgpt_session_once", return_value=session),
                    patch.object(account_security, "_login_existing_account", side_effect=RuntimeError("login failed")) as login,
                    patch.object(account_security, "BrowserPageTransport", return_value=transport),
                    patch.object(account_security, "setup_2fa_in_page") as enroll,
                    self.assertLogs("core.account_security", level="INFO") as logged,
                ):
                    result = account_security.change_twofa_in_browser(
                        Mock(current_url="https://chatgpt.com/"), item, keep_session=True,
                        allow_oauth_fallback=False,
                    )
                self.assertFalse(result["ok"])
                self.assertNotIn("access_token", result)
                self.assertEqual(result.get("remote_change_not_started"), True if rejected_endpoint == "lookup" else None)
                self.assertEqual(login.call_count, 1 if rejected_endpoint == "lookup" else 0)
                enroll.assert_not_called()
                for secret in (token, item.password, item.current_totp_secret):
                    self.assertNotIn(secret, repr(result) + " ".join(logged.output))

    def test_reauthentication_can_replace_a_rejected_browser_token(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        old_token, login_token, current_token = "rejected-token", "login-token", "current-token"
        initial = {"accessToken": old_token, "user": {"email": item.email}}
        login_session = {"accessToken": login_token, "user": {"email": item.email}}
        current = {"accessToken": current_token, "user": {"email": item.email}}
        info_url = "https://chatgpt.com/backend-api/accounts/mfa_info"
        disable_url = "https://chatgpt.com/backend-api/accounts/mfa/user/disable_in_house"
        for rejected_endpoint in ("lookup", "disable"):
            with self.subTest(rejected_endpoint=rejected_endpoint):
                transport = Mock(device_id="device")
                transport.get_chatgpt_headers.side_effect = lambda **_kwargs: {}
                transport.navigator_language.return_value = "en-US"
                info = _ScriptResponse({
                    "status": 200, "url": info_url, "json": {"factors": {"totp": [{"id": "factor"}]}},
                })
                transport.get.side_effect = [
                    _ScriptResponse({"status": 401, "url": info_url}) if rejected_endpoint == "lookup" else info,
                    info,
                ]
                transport.post.side_effect = [
                    _ScriptResponse({"status": 401 if rejected_endpoint == "disable" else 200, "url": disable_url}),
                    _ScriptResponse({"status": 200, "url": disable_url}),
                ]
                driver = Mock(current_url="https://chatgpt.com/")
                with (
                    patch.object(account_security, "_read_chatgpt_session_once", side_effect=[initial, current, current]),
                    patch.object(account_security, "_login_existing_account", return_value=login_session) as login,
                    patch.object(account_security, "BrowserPageTransport", return_value=transport),
                    patch.object(account_security, "setup_2fa_in_page", return_value="NEWTOTPFIXTURE") as enroll,
                ):
                    result = account_security.change_twofa_in_browser(driver, item, keep_session=True)
                if rejected_endpoint == "lookup":
                    self.assertTrue(result["ok"])
                    self.assertEqual(result["access_token"], current_token)
                    login.assert_called_once()
                    enroll.assert_called_once_with(driver, item.email, access_token=current_token, retry_enroll=False)
                    self.assertEqual(
                        [call.kwargs["headers"]["authorization"] for call in transport.get.call_args_list],
                        [f"Bearer {old_token}", f"Bearer {current_token}"],
                    )
                    self.assertEqual(transport.post.call_args.kwargs["headers"]["authorization"], f"Bearer {current_token}")
                else:
                    self.assertFalse(result["ok"])
                    self.assertFalse(result["remote_disabled"])
                    self.assertIsNot(result.get("remote_change_not_started"), True)
                    self.assertNotIn("access_token", result)
                    login.assert_not_called()
                    enroll.assert_not_called()
                    self.assertEqual(transport.get.call_count, 1)
                    self.assertEqual(transport.post.call_args.kwargs["headers"]["authorization"], f"Bearer {old_token}")
                transport.post.assert_called_once()
                self.assertNotIn(login_token, repr(transport.mock_calls) + repr(result))

    def test_failed_enrollment_never_returns_a_potentially_rejected_token(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token = "fixture-browser-token"
        session = {"accessToken": token, "user": {"email": item.email}}
        enroll_url = "https://chatgpt.com/backend-api/accounts/mfa/enroll"
        activate_url = "https://chatgpt.com/backend-api/accounts/mfa/user/activate_enrollment"
        for rejected_endpoint in ("enroll", "activate"):
            with self.subTest(rejected_endpoint=rejected_endpoint):
                transport = Mock(device_id="device")
                transport.get_chatgpt_headers.return_value = {}
                transport.navigator_language.return_value = "en-US"
                responses = [_ScriptResponse({"status": 401, "url": enroll_url})]
                if rejected_endpoint == "activate":
                    responses = [
                        _ScriptResponse({"status": 200, "url": enroll_url, "json": {
                            "secret": "AAAAAAAAAAAAAAAAAAAAAAAA", "session_id": "fixture-session",
                        }}),
                        _ScriptResponse({"status": 401, "url": activate_url}),
                    ]
                transport.post.side_effect = responses
                with (
                    patch.object(account_security, "_read_chatgpt_session_once", return_value=session),
                    patch("core.twofa_setup.BrowserPageTransport", return_value=transport),
                    patch("core.chatgpt_bootstrap.authenticated_bootstrap"),
                    patch("core.twofa_setup._open_twofa_action"),
                    patch("core.twofa_setup.human_delay"),
                    patch("core.twofa_setup.pyotp.TOTP") as totp,
                    self.assertLogs("core", level="INFO") as logged,
                ):
                    totp.return_value.now.return_value = "123456"
                    result = account_security.change_twofa_in_browser(
                        Mock(current_url="https://chatgpt.com/"), item,
                        resume_after_remote_disable=True, keep_session=True,
                    )
                self.assertFalse(result["ok"])
                self.assertTrue(result["remote_disabled"])
                self.assertNotIn("access_token", result)
                self.assertNotIn(token, repr(result) + " ".join(logged.output))
                self.assertNotIn("123456", repr(result) + " ".join(logged.output))
                self.assertEqual(
                    [request.kwargs["headers"]["authorization"] for request in transport.post.call_args_list],
                    [f"Bearer {token}"] * len(responses),
                )

    def test_missing_or_wrong_email_after_login_does_not_mutate(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        login_session = {"accessToken": "login-token", "user": {"email": item.email}}
        invalid_sessions = (
            {"accessToken": "current-token", "user": {"email": "account-b@example.invalid"}},
            {"accessToken": "current-token", "user": {}},
            {"accessToken": "current-token"},
        )
        for resume in (False, True):
            for invalid_session in invalid_sessions:
                with self.subTest(resume=resume, invalid_session=invalid_session):
                    with (
                        patch.object(account_security, "_read_chatgpt_session_once", side_effect=[
                            {"_http_status": 200}, invalid_session,
                        ]),
                        patch.object(account_security, "_login_existing_account", return_value=login_session) as login,
                        patch.object(account_security, "deactivate_2fa_in_page") as disable,
                        patch.object(account_security, "setup_2fa_in_page") as enroll,
                    ):
                        result = account_security.change_twofa_in_browser(
                            Mock(current_url="https://chatgpt.com/"), item,
                            resume_after_remote_disable=resume, keep_session=True,
                        )
                    self.assertFalse(result["ok"])
                    self.assertIs(result["retryable"], False)
                    self.assertNotIn("access_token", result)
                    login.assert_called_once()
                    disable.assert_not_called()
                    enroll.assert_not_called()

    def test_browser_login_rotation_uses_current_same_account_token(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        login_token, browser_token = "login-token-a", "rotated-token-a"
        login_session = {"accessToken": login_token, "user": {"email": item.email}}
        browser_session = {"accessToken": browser_token, "user": {"email": " ACCOUNT-A@example.invalid "}}
        for resume in (False, True):
            with self.subTest(resume=resume):
                driver = Mock(current_url="https://chatgpt.com/")
                with (
                    patch.object(account_security, "_read_chatgpt_session_once", side_effect=[
                        {"_http_status": 200}, browser_session, browser_session,
                    ]),
                    patch.object(account_security, "_login_existing_account", return_value=login_session) as login,
                    patch.object(account_security, "deactivate_2fa_in_page", return_value=True) as disable,
                    patch.object(account_security, "setup_2fa_in_page", return_value="NEWTOTPFIXTURE") as enroll,
                    self.assertLogs("core.account_security", level="INFO") as logged,
                ):
                    result = account_security.change_twofa_in_browser(
                        driver, item, access_token="stale-stored-token",
                        resume_after_remote_disable=resume, keep_session=True,
                    )
                self.assertTrue(result["ok"])
                self.assertEqual(result["access_token"], browser_token)
                login.assert_called_once()
                self.assertEqual(disable.call_count, 0 if resume else 1)
                if not resume:
                    disable.assert_called_once_with(driver, access_token=browser_token)
                enroll.assert_called_once_with(driver, item.email, access_token=browser_token, retry_enroll=False)
                self.assertNotIn(login_token, repr(disable.mock_calls) + repr(enroll.mock_calls) + repr(result))
                for secret in (login_token, browser_token, item.password, item.current_totp_secret):
                    self.assertNotIn(secret, " ".join(logged.output))

    def test_missing_browser_token_after_login_never_mutates(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        with (
            patch.object(account_security, "_require_browser_token_identity", side_effect=[None, None]),
            patch.object(account_security, "_login_and_get_access_token", return_value="login-token"),
            patch.object(account_security, "deactivate_2fa_in_page") as disable,
            patch.object(account_security, "setup_2fa_in_page") as enroll,
        ):
            result = account_security.change_twofa_in_browser(
                Mock(current_url="https://chatgpt.com/"), item, keep_session=True,
            )
        self.assertFalse(result["ok"])
        self.assertIs(result["retryable"], False)
        self.assertNotIn("access_token", result)
        disable.assert_not_called()
        enroll.assert_not_called()

    def test_oauth_token_cannot_borrow_an_unrelated_browser_session(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        oauth_token = "fixture-oauth-token"
        oauth_session = {"accessToken": oauth_token, "user": {"email": item.email}}
        browser_sessions = (
            {"accessToken": "other-browser-token", "user": {"email": item.email}},
            {"accessToken": oauth_token, "user": {"email": "account-b@example.invalid"}},
            {"accessToken": oauth_token, "user": {}},
            {"_http_status": 200},
            None,
        )
        for browser_session in browser_sessions:
            with self.subTest(browser_session=browser_session):
                with (
                    patch.object(account_security, "_login_and_get_access_token", side_effect=RuntimeError(
                        "ChatGPT login did not provide accessToken"
                    )),
                    patch("core.account_liveness.login_account_via_oauth", return_value={
                        "ok": True, "access_token": oauth_token, "session": oauth_session,
                    }) as oauth,
                    patch.object(account_security, "_read_chatgpt_session_once", side_effect=[
                        {"_http_status": 200}, browser_session,
                    ]),
                    patch.object(account_security, "deactivate_2fa_in_page") as disable,
                    patch.object(account_security, "setup_2fa_in_page") as enroll,
                ):
                    result = account_security.change_twofa_in_browser(
                        Mock(current_url="https://chatgpt.com/"), item, keep_session=True,
                    )
                self.assertFalse(result["ok"])
                self.assertIs(result["remote_change_not_started"], True)
                self.assertIs(result["retryable"], False)
                self.assertNotIn("access_token", result)
                oauth.assert_called_once()
                disable.assert_not_called()
                enroll.assert_not_called()

    def test_browser_login_token_must_belong_to_the_login_session(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token_a, token_b = "fixture-token-account-a", "fixture-token-account-b"
        browser_session = {"accessToken": token_b, "user": {"email": item.email}}
        for login_session in (
            {"accessToken": token_b, "user": {"email": "account-b@example.invalid"}},
            {"accessToken": token_b},
        ):
            with self.subTest(login_session=login_session):
                with (
                    patch.object(account_security, "_read_chatgpt_session_once", side_effect=[
                        {"_http_status": 200}, browser_session,
                    ]),
                    patch.object(account_security, "_login_existing_account", return_value=login_session),
                    patch.object(account_security, "_oauth_login_and_get_access_token") as oauth,
                    patch.object(account_security, "deactivate_2fa_in_page") as disable,
                    patch.object(account_security, "setup_2fa_in_page") as enroll,
                ):
                    result = account_security.change_twofa_in_browser(
                        Mock(current_url="https://chatgpt.com/"), item, access_token=token_a,
                        keep_session=True,
                    )
                self.assertFalse(result["ok"])
                self.assertIs(result["retryable"], False)
                self.assertNotIn("access_token", result)
                oauth.assert_not_called()
                disable.assert_not_called()
                enroll.assert_not_called()

    def test_oauth_requires_the_same_verified_token_in_the_browser(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token = "fixture-oauth-token"
        session = {"accessToken": token, "user": {"email": item.email}}
        with (
            patch.object(account_security, "_login_and_get_access_token", side_effect=RuntimeError(
                "ChatGPT login did not provide accessToken"
            )),
            patch("core.account_liveness.login_account_via_oauth", return_value={
                "ok": True, "access_token": token, "session": session,
            }),
            patch.object(account_security, "_read_chatgpt_session_once", side_effect=[
                {"_http_status": 200}, session, session,
            ]),
            patch.object(account_security, "deactivate_2fa_in_page", return_value=True) as disable,
            patch.object(account_security, "setup_2fa_in_page", return_value="NEWTOTPFIXTURE") as enroll,
        ):
            result = account_security.change_twofa_in_browser(
                Mock(current_url="https://chatgpt.com/"), item, keep_session=True,
            )
        self.assertTrue(result["ok"])
        self.assertEqual(disable.call_args.kwargs["access_token"], token)
        self.assertEqual(enroll.call_args.kwargs["access_token"], token)

    def test_oauth_email_verification_never_logs_the_one_time_code(self):
        from core import account_liveness

        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token, otp = "fixture-oauth-token", "765432"
        session = {"accessToken": token, "user": {"email": item.email}}
        protocol = Mock()
        protocol.get_auth_headers.return_value = {}
        protocol.post.return_value.status_code = 200
        protocol.post.return_value.json.return_value = {
            "page": {"type": "done"}, "continue_url": "https://auth.openai.com/continue",
        }
        with (
            patch.object(account_security, "_read_chatgpt_session_once", side_effect=[
                {"_http_status": 200}, session, session,
            ]),
            patch.object(account_security, "_login_and_get_access_token", side_effect=RuntimeError(
                "ChatGPT login did not provide accessToken"
            )),
            patch.object(account_liveness, "login_account_via_oauth", new=_real_oauth_login),
            patch.object(account_liveness, "_network_preflight_with_retry", return_value=(
                protocol, "https://auth.openai.com/authorize",
            )),
            patch.object(account_liveness, "follow_authorize", return_value="https://auth.openai.com/login"),
            patch.object(account_liveness, "_password_verify", return_value={"page": {"type": "email_verification"}}),
            patch.object(account_liveness, "wait_for_otp", return_value=otp) as wait_for_otp,
            patch.object(account_liveness, "_follow_continue_and_fetch", return_value=session),
            patch.object(account_liveness, "human_delay"),
            patch.object(account_security, "deactivate_2fa_in_page", return_value=True),
            patch.object(account_security, "setup_2fa_in_page", return_value="NEWTOTPFIXTURE"),
            self.assertLogs("core", level="INFO") as logged,
        ):
            result = account_security.change_twofa_in_browser(
                Mock(current_url="https://chatgpt.com/"), item, keep_session=True,
            )
        self.assertTrue(result["ok"])
        wait_for_otp.assert_called_once()
        protocol.post.assert_called_once()
        self.assertEqual(json.loads(protocol.post.call_args.kwargs["data"])["code"], otp)
        self.assertFalse(any(otp in entry for entry in logged.output), "OAuth logged a one-time code")
        for secret in (token, item.password, item.current_totp_secret):
            self.assertNotIn(secret, " ".join(logged.output))

    def test_oauth_requires_identity_in_the_session_that_returned_its_token(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token = "fixture-token-account-b"
        invalid_sessions = (
            {"accessToken": token},
            {"accessToken": token, "user": {"email": "account-b@example.invalid"}},
        )
        for session in invalid_sessions:
            with (
                self.subTest(session=session),
                patch("core.account_liveness.login_account_via_oauth", return_value={
                    "ok": True, "access_token": token, "session": session,
                }),
                self.assertRaises(account_security._TwofaIdentityError),
            ):
                account_security._oauth_login_and_get_access_token(item)
        with (
            patch("core.account_liveness.login_account_via_oauth", return_value={
                "ok": True, "access_token": token,
                "session": {"accessToken": "other-token", "user": {"email": item.email}},
            }),
            self.assertRaises(account_security._TwofaIdentityError),
        ):
            account_security._oauth_login_and_get_access_token(item)

    def test_all_browser_adapters_bind_the_session_token_before_mutation(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token = "fixture-token-account-a"
        session = {"accessToken": token, "user": {"email": item.email}}
        for provider in ("roxy", "cloak", "browser_use", "skyvern"):
            for valid in (True, False):
                with self.subTest(provider=provider, valid=valid):
                    observed = session if valid else {**session, "user": {"email": "account-b@example.invalid"}}
                    if provider == "roxy":
                        raw_driver = Mock(current_url="https://chatgpt.com/")
                        raw_driver.execute_async_script.return_value = {"session": observed}
                        driver = SeleniumPageDriver(raw_driver)
                    else:
                        page = Mock(url="https://chatgpt.com/")
                        driver = BrowserSeleniumDriver(Mock(), Mock(), page)
                        driver.execute_async_script = Mock(return_value={"session": observed})
                    with (
                        patch.object(account_security, "deactivate_2fa_in_page", return_value=True) as disable,
                        patch.object(account_security, "setup_2fa_in_page", return_value="NEWTOTPFIXTURE") as enroll,
                    ):
                        result = account_security.change_twofa_in_browser(
                            driver, item, access_token="unverified-stored-token", keep_session=True,
                        )
                    self.assertEqual(result["ok"], valid)
                    self.assertEqual(disable.call_count, int(valid))
                    self.assertEqual(enroll.call_count, int(valid))
                    if valid:
                        self.assertEqual(disable.call_args.kwargs["access_token"], token)
                        self.assertEqual(enroll.call_args.kwargs["access_token"], token)
                    script_call = driver.execute_async_script.call_args
                    self.assertIn("location.origin !== 'https://chatgpt.com'", script_call.args[0])
                    self.assertIn("redirect: 'error'", script_call.args[0])

    def test_long_token_is_redacted_before_error_truncation(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token = "secret-fragment_" * 60
        with (
            patch.object(account_security, "_read_chatgpt_session_once", return_value={"_http_status": 200}),
            patch.object(account_security, "_login_and_get_access_token", side_effect=RuntimeError(token)),
            self.assertLogs("core.account_security", level="INFO") as logged,
        ):
            result = account_security.change_twofa_in_browser(
                Mock(current_url="https://chatgpt.com/"), item, access_token=token,
                allow_oauth_fallback=False,
            )
        self.assertFalse(result["ok"])
        self.assertNotIn("secret-fragment_", repr(result) + " ".join(logged.output))

    def test_redacts_overlapping_session_and_stored_tokens_on_failure(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token_a = "fixture-token-account"
        token_b = "fixture-token-account-b-secret"
        session = {"accessToken": token_a, "user": {"email": item.email}}
        for resume in (False, True):
            with self.subTest(resume=resume):
                with (
                    patch.object(account_security, "_read_chatgpt_session_once", return_value=session),
                    patch.object(account_security, "deactivate_2fa_in_page", return_value=True),
                    patch.object(account_security, "setup_2fa_in_page", side_effect=RuntimeError(
                        f"{token_b} {token_a} {item.password} {item.current_totp_secret} 654321"
                    )),
                    self.assertLogs("core.account_security", level="INFO") as logged,
                ):
                    result = account_security.change_twofa_in_browser(
                        Mock(current_url="https://chatgpt.com/"), item, access_token=token_b,
                        resume_after_remote_disable=resume, keep_session=True,
                    )
                self.assertFalse(result["ok"])
                self.assertTrue(result["remote_disabled"])
                self.assertNotIn("access_token", result)
                safe = account_security.redact_twofa_result(result)
                output = repr(safe) + " ".join(logged.output)
                for secret in (token_a, token_b, "-b-secret", item.password, item.current_totp_secret, "654321"):
                    self.assertNotIn(secret, output)

    def test_real_login_wrapper_does_not_expose_long_stored_token(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token = "secret-fragment_" * 60
        with (
            patch.object(account_security, "_read_chatgpt_session_once", return_value={"_http_status": 200}),
            patch.object(account_security, "_login_existing_account", side_effect=RuntimeError(token)),
            self.assertLogs("core.account_security", level="INFO") as logged,
        ):
            result = account_security.change_twofa_in_browser(
                Mock(current_url="https://chatgpt.com/"), item, access_token=token,
                allow_oauth_fallback=False,
            )
        self.assertFalse(result["ok"])
        self.assertNotIn("secret-fragment_", repr(result) + " ".join(logged.output))

    def test_oauth_fallback_logs_no_login_exception_secrets(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token = "fixture-stored-token"
        error = RuntimeError(f"session token {token} {item.password} {item.current_totp_secret} 654321")
        with (
            patch.object(account_security, "_read_chatgpt_session_once", return_value={"_http_status": 200}),
            patch.object(account_security, "_login_and_get_access_token", side_effect=error),
            patch.object(account_security, "_oauth_login_and_get_access_token", side_effect=RuntimeError("oauth failed")),
            self.assertLogs("core.account_security", level="INFO") as logged,
        ):
            result = account_security.change_twofa_in_browser(
                Mock(current_url="https://chatgpt.com/"), item, access_token=token,
            )
        self.assertFalse(result["ok"])
        text = " ".join(logged.output) + repr(result)
        for secret in (token, item.password, item.current_totp_secret, "654321"):
            self.assertNotIn(secret, text)

    def test_unknown_exception_token_never_reaches_error_or_logs(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        unknown_token = "opaque.token-that-was-never-supplied"
        session = {"accessToken": "browser-token", "user": {"email": item.email}}
        for stage in ("login", "oauth", "disable", "enroll"):
            with self.subTest(stage=stage):
                initial = {"_http_status": 200} if stage in {"login", "oauth"} else session
                login_error = RuntimeError("ChatGPT login did not provide accessToken") if stage == "oauth" else RuntimeError(unknown_token)
                with (
                    patch.object(account_security, "_read_chatgpt_session_once", return_value=initial),
                    patch.object(account_security, "_login_and_get_access_token", side_effect=login_error),
                    patch.object(account_security, "_oauth_login_and_get_access_token", side_effect=RuntimeError(unknown_token)),
                    patch.object(account_security, "deactivate_2fa_in_page", side_effect=RuntimeError(unknown_token) if stage == "disable" else None),
                    patch.object(account_security, "setup_2fa_in_page", side_effect=RuntimeError(unknown_token)),
                    self.assertLogs("core.account_security", level="INFO") as logged,
                ):
                    result = account_security.change_twofa_in_browser(
                        Mock(current_url="https://chatgpt.com/"), item, keep_session=True,
                    )
                self.assertFalse(result["ok"])
                self.assertNotIn(unknown_token, repr(result) + " ".join(logged.output))

    def test_identity_reader_failure_does_not_log_or_return_secrets(self):
        item = account_security.TwofaChangeInput(
            "account-a@example.invalid", "fixture-password", "OLDTOTPFIXTURE"
        )
        token = "fixture-token-account-a"
        with (
            patch.object(account_security, "_read_chatgpt_session_once", side_effect=RuntimeError(
                f"{token} {item.password} {item.current_totp_secret} 654321"
            )),
            patch.object(account_security, "deactivate_2fa_in_page") as disable,
            patch.object(account_security, "setup_2fa_in_page") as enroll,
            self.assertLogs("core.account_security", level="INFO") as logged,
        ):
            result = account_security.change_twofa_in_browser(
                Mock(current_url="https://chatgpt.com/"), item, access_token=token,
            )
        text = " ".join(logged.output) + repr(result)
        for secret in (token, item.password, item.current_totp_secret, "654321"):
            self.assertNotIn(secret, text)
        disable.assert_not_called()
        enroll.assert_not_called()


if __name__ == "__main__":
    unittest.main()

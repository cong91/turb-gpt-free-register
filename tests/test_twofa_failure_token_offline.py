"""Guarded offline contracts for tokens after an unsubmitted 2FA change."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

_TEST_FILE = Path(__file__).resolve()
if str(_TEST_FILE.parent) not in sys.path:
    sys.path.insert(0, str(_TEST_FILE.parent))
import twofa_concurrency_sandbox as sandbox

_EMAIL = "owner@example.invalid"
_PASSWORD = "fixture-password"
_TOTP = "FIXTURETOTP"
_OLD_TOKEN = "fixture-old-token"
_FRESH_TOKEN = "fixture-fresh-token"
_CHILD = len(sys.argv) > 1 and sys.argv[1] == "--contract"
_db = None
_violations = None


class TwofaFailureTokenOfflineTests(unittest.TestCase):
    def test_guarded_contracts(self):
        with tempfile.TemporaryDirectory(prefix="twofa-failure-token-") as directory:
            root = Path(directory).resolve()
            (root / "empty.env").write_text("", encoding="utf-8")
            process = sandbox.launch(_TEST_FILE, root, "--contract")
            try:
                stdout, stderr = process.communicate(timeout=90)
            except Exception:
                process.kill()
                process.communicate()
                raise
            self.assertEqual(process.returncode, 0, stdout + stderr)


class _Contracts(unittest.TestCase if _CHILD else object):
    def setUp(self):
        from core import account_security, browser_twofa_change

        self.security = account_security
        self.runner = browser_twofa_change
        self.item = account_security.TwofaChangeInput(_EMAIL, _PASSWORD, _TOTP)
        self.account_id = _db.insert_account(
            email=_EMAIL, access_token=_OLD_TOKEN, registration_password=_PASSWORD,
            totp_secret=_TOTP, twofa_status="active",
        )
        self.profile = SimpleNamespace(
            driver=Mock(current_url="https://chatgpt.com/"), provider="offline",
            close=Mock(), cleanup=Mock(),
        )

    def tearDown(self):
        with closing(sqlite3.connect(_db._active_sqlite_path())) as conn:
            conn.execute("DROP TRIGGER IF EXISTS reject_failure_update")
            conn.execute("DELETE FROM accounts")
            conn.commit()
        self.assertEqual(_violations, [])

    def _run(self, *, session=None, disable_error=None, before_failure=None):
        if session is None:
            session = {"accessToken": _FRESH_TOKEN, "user": {"email": self.item.email}}
        error = disable_error or self.security._MfaBeforeDisableError("lookup failed")

        def disable(*_args, **_kwargs):
            if before_failure:
                before_failure()
            raise error

        with (
            patch.object(self.runner, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
            patch.object(self.runner, "open_browser_profile", return_value=self.profile),
            patch.object(self.security, "_read_chatgpt_session_once", return_value=session) as read,
            patch.object(self.security, "deactivate_2fa_in_page", side_effect=disable) as deactivate,
            patch.object(self.security, "setup_2fa_in_page") as enroll,
            patch.object(self.security, "_login_existing_account", side_effect=RuntimeError("fixture login failed")) as login,
            patch.object(self.runner.security_cleanup, "run_twofa_security_cleanup") as cleanup,
        ):
            result = self.runner.run_twofa_change(self.item)
        enroll.assert_not_called()
        cleanup.assert_not_called()
        self.assertEqual(read.call_count, 1)
        return result, deactivate, login

    def test_verified_token_is_saved_atomically_and_exports_are_refreshed(self):
        snapshot = _db.get_account(self.account_id)
        result, deactivate, login = self._run()
        row = _db.get_account(self.account_id)
        self.assertFalse(result["ok"])
        self.assertTrue(result["remote_change_not_started"])
        self.assertTrue(result["access_token_saved"])
        self.assertNotIn("access_token", result)
        self.assertEqual(row["access_token"], _FRESH_TOKEN)
        self.assertEqual(row["totp_secret"], _TOTP)
        self.assertEqual(row["twofa_status"], "active")
        self.assertFalse(row["token_expired"])
        self.assertIsNone(row["token_expires_at"])
        self.assertNotEqual(row["token_generation"], snapshot.get("token_generation"))
        self.assertNotIn("twofa_change_in_flight", row)
        self.assertIn(_FRESH_TOKEN, (_db._TOKENS_TXT).read_text(encoding="utf-8"))
        self.assertFalse(_db.update_account_access_token(
            self.account_id, access_token="fixture-stale-writer", expected_email=_EMAIL,
            expected_token_generation=snapshot.get("token_generation"),
        ))
        self.assertFalse(_db.clear_account_access_token_if_matches(
            self.account_id, expected_access_token=_OLD_TOKEN,
        ))
        self.assertEqual(_db.get_account(self.account_id)["access_token"], _FRESH_TOKEN)
        deactivate.assert_called_once_with(self.profile.driver, access_token=_FRESH_TOKEN)
        login.assert_not_called()

    def test_wrong_identity_and_rejected_token_are_never_saved(self):
        cases = (
            ({"accessToken": _FRESH_TOKEN, "user": {"email": "other@example.invalid"}}, None),
            ({"accessToken": _FRESH_TOKEN, "user": {"email": _EMAIL}},
             self.security._MfaAuthRejectedError("fixture 401", disable_submitted=False)),
        )
        for index, (session, error) in enumerate(cases):
            with self.subTest(index=index):
                if index:
                    _db.clear_account_access_token_if_matches(self.account_id, expected_access_token=_OLD_TOKEN)
                before = _db.get_account(self.account_id)
                result, deactivate, login = self._run(session=session, disable_error=error)
                row = _db.get_account(self.account_id)
                self.assertFalse(result["ok"])
                self.assertFalse(result["access_token_saved"])
                self.assertEqual(row["access_token"], before["access_token"])
                self.assertNotIn("twofa_change_in_flight", row)
                self.assertNotIn(_FRESH_TOKEN, repr(result))
                self.assertEqual(deactivate.call_count, index)
                self.assertEqual(login.call_count, index)

    def test_rejected_lookup_response_is_not_saved_even_without_exact_401_url(self):
        cases = [
            (status, url, needs_login)
            for status, url in ((401, "https://chatgpt.com/other"),
                                (403, "https://chatgpt.com/backend-api/accounts/mfa_info"))
            for needs_login in (False, True)
        ]
        for index, (status, url, needs_login) in enumerate(cases):
            with self.subTest(status=status, needs_login=needs_login):
                email = f"rejected-{index}@example.invalid"
                item = self.security.TwofaChangeInput(email, _PASSWORD, _TOTP)
                account_id = _db.insert_account(
                    email=email, access_token=_OLD_TOKEN, registration_password=_PASSWORD,
                    totp_secret=_TOTP, twofa_status="active",
                )
                transport = Mock(device_id="fixture-device")
                transport.get_chatgpt_headers.return_value = {}
                transport.navigator_language.return_value = "en-US"
                transport.get.return_value = SimpleNamespace(status_code=status, url=url)
                session = {"accessToken": _FRESH_TOKEN, "user": {"email": email}}
                sessions = ([{"_http_status": 200}] if needs_login else []) + [session]
                with (
                    patch.object(self.runner, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
                    patch.object(self.runner, "open_browser_profile", return_value=self.profile),
                    patch.object(self.security, "_read_chatgpt_session_once", side_effect=sessions) as read,
                    patch.object(self.security, "BrowserPageTransport", return_value=transport),
                    patch.object(self.security, "_login_existing_account", return_value=session) as login,
                    patch.object(self.security, "setup_2fa_in_page") as enroll,
                ):
                    result = self.runner.run_twofa_change(item)
                self.assertFalse(result["access_token_saved"])
                self.assertTrue(result["remote_change_not_started"])
                self.assertEqual(_db.get_account(account_id)["access_token"], _OLD_TOKEN)
                self.assertNotIn("twofa_change_in_flight", _db.get_account(account_id))
                self.assertEqual(read.call_count, len(sessions))
                transport.get.assert_called_once()
                transport.post.assert_not_called()
                self.assertEqual(login.call_count, int(needs_login))
                enroll.assert_not_called()

    def test_concurrent_clear_is_preserved_and_claim_released(self):
        def clear():
            self.assertTrue(_db.clear_account_access_token_if_matches(
                self.account_id, expected_access_token=_OLD_TOKEN,
            ))

        result, _, _ = self._run(before_failure=clear)
        row = _db.get_account(self.account_id)
        self.assertFalse(result["access_token_saved"])
        self.assertEqual(row["access_token"], "")
        self.assertTrue(row["token_expired"])
        self.assertNotIn("twofa_change_in_flight", row)

    def test_concurrent_token_writer_and_aba_preserve_newer_generation(self):
        for mode in ("new-token", "aba"):
            with self.subTest(mode=mode):
                email = f"{mode}@example.invalid"
                self.item = self.security.TwofaChangeInput(email, _PASSWORD, _TOTP)
                self.account_id = _db.insert_account(
                    email=email, access_token=_OLD_TOKEN, registration_password=_PASSWORD,
                    totp_secret=_TOTP, twofa_status="active",
                )

                def write(selected=mode):
                    with closing(_db._sqlite_conn()) as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        row = json.loads(conn.execute("SELECT payload FROM accounts WHERE id=?", (self.account_id,)).fetchone()["payload"])
                        row.update({"access_token": "fixture-newer-token" if selected == "new-token" else _OLD_TOKEN,
                                    "token_generation": "fixture-newer-generation", "token_expired": True})
                        _db._persist_account_row(conn, row, self.account_id)
                        conn.commit()

                result, _, _ = self._run(before_failure=write)
                row = _db.get_account(self.account_id)
                self.assertFalse(result["access_token_saved"])
                self.assertEqual(row["access_token"], "fixture-newer-token" if mode == "new-token" else _OLD_TOKEN)
                self.assertEqual(row["token_generation"], "fixture-newer-generation")
                self.assertTrue(row["token_expired"])
                self.assertNotIn("twofa_change_in_flight", row)

    def test_failed_database_write_rolls_back_token_and_release(self):
        def fail_writes():
            with closing(sqlite3.connect(_db._active_sqlite_path())) as conn:
                conn.execute("CREATE TRIGGER reject_failure_update BEFORE UPDATE ON accounts BEGIN SELECT RAISE(ABORT, 'fixture'); END")
                conn.commit()

        result, _, _ = self._run(before_failure=fail_writes)
        row = _db.get_account(self.account_id)
        self.assertFalse(result["access_token_saved"])
        self.assertFalse(result["retryable"])
        self.assertEqual(row["access_token"], _OLD_TOKEN)
        self.assertIs(row["twofa_change_in_flight"], True)
        self.assertEqual(row["totp_secret"], _TOTP)

    def test_owner_identity_totp_credential_and_rotation_fences(self):
        for wrong in ("owner", "email", "totp", "rotation", "credential"):
            with self.subTest(wrong=wrong):
                email = f"{wrong}@example.invalid"
                account_id = _db.insert_account(email=email, access_token=_OLD_TOKEN,
                                                registration_password=_PASSWORD, totp_secret=_TOTP, twofa_status="active")
                claim = _db.claim_twofa_change(email=email, owner_id="owner", expected_account_id=account_id,
                                               expected_totp_secret=_TOTP, expected_generation=None,
                                               registration_password=_PASSWORD)
                if wrong == "credential":
                    self.assertTrue(_db.update_account_password(account_id, password="new-fixture-password"))
                before = _db.get_account(account_id)
                result = _db.release_twofa_change(
                    account_id, owner_id="other" if wrong == "owner" else "owner",
                    expected_email="other@example.invalid" if wrong == "email" else email,
                    expected_totp_secret="OTHER" if wrong == "totp" else _TOTP,
                    expected_generation="other" if wrong == "rotation" else claim["generation"],
                    access_token=_FRESH_TOKEN, expected_access_token=_OLD_TOKEN,
                    expected_token_generation=claim["token_generation"],
                )
                self.assertFalse(result)
                self.assertEqual(_db.get_account(account_id), before)


if __name__ == "__main__":
    if _CHILD:
        _db, _app_state_db, _violations = sandbox.bootstrap(_TEST_FILE)
        _db._schedule_static_viewer_refresh = lambda *_args, **_kwargs: None
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(_Contracts)
        outcome = unittest.TextTestRunner(verbosity=2).run(suite)
        sys.exit(0 if outcome.wasSuccessful() else 1)
    else:
        unittest.main()

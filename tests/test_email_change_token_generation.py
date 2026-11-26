"""Isolated token-generation checks for the email-change queue."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

_TEST_FILE = Path(__file__).resolve()
if str(_TEST_FILE.parent) not in sys.path:
    sys.path.insert(0, str(_TEST_FILE.parent))
import twofa_concurrency_sandbox as sandbox

_OLD_EMAIL = "old@example.invalid"
_NEW_EMAIL = "new@example.invalid"
_OLD_TOKEN = "synthetic-old-token"
_FRESH_TOKEN = "synthetic-fresh-token"
_CHILD = len(sys.argv) > 1 and sys.argv[1] == "--contract"
_db = None
_service = None
_violations = None


class EmailChangeTokenGenerationTests(unittest.TestCase):
    def _run_contract(self, method: str) -> None:
        with tempfile.TemporaryDirectory(prefix="email-token-generation-") as directory:
            root = Path(directory).resolve()
            self.assertFalse(root.is_relative_to(sandbox.PROJECT_ROOT))
            (root / "empty.env").write_text("", encoding="utf-8")
            process = sandbox.launch(_TEST_FILE, root, "--contract", method)
            try:
                stdout, stderr = process.communicate(timeout=3 * sandbox.WORKER_TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate()
                self.fail(f"isolated contract timed out: {method}\n{stdout}\n{stderr}")
            self.assertEqual(process.returncode, 0, f"{method}\n{stdout}\n{stderr}")


class _EmailChangeContracts(unittest.TestCase if _CHILD else object):
    def setUp(self) -> None:
        self.addCleanup(self._assert_no_forbidden_access)
        self.account_id = _db.insert_account(email=_OLD_EMAIL, access_token=_OLD_TOKEN)

    def _assert_no_forbidden_access(self) -> None:
        self.assertEqual(_violations, [])

    def _session(self):
        return SimpleNamespace(proxy=None, fingerprint_summary_text=Mock(return_value="synthetic"))

    def _login_stack(self, stack: ExitStack, login):
        from core import account_liveness, chatgpt_auth, openai_auth

        stack.enter_context(patch.object(chatgpt_auth, "get_csrf_token", return_value="synthetic"))
        stack.enter_context(patch.object(chatgpt_auth, "signin_openai", return_value="synthetic"))
        stack.enter_context(patch.object(openai_auth, "follow_authorize"))
        stack.enter_context(patch.object(account_liveness, "_login_via_password_or_otp", side_effect=login))
        stack.enter_context(patch.object(account_liveness, "_safe_fingerprint_for_account", return_value={}))
        stack.enter_context(patch.object(account_liveness, "_safe_fingerprint_text_for_account", return_value=""))

    def test_same_session_refresh_passes_original_generation_and_saves(self) -> None:
        snapshot = _db.get_account_token_snapshot(self.account_id, expected_email=_OLD_EMAIL)
        with ExitStack() as stack:
            self._login_stack(stack, lambda *_args, **_kwargs: {"accessToken": _FRESH_TOKEN})
            stack.enter_context(patch.object(_service, "_append_log"))
            update = stack.enter_context(patch.object(_db, "update_account_liveness", wraps=_db.update_account_liveness))
            result = _service._check_live_in_current_session(
                self._session(), account_id=self.account_id, email=_OLD_EMAIL, email_source="test",
            )
        self.assertTrue(result["ok"])
        self.assertEqual(_db.get_account(self.account_id)["access_token"], _FRESH_TOKEN)
        self.assertEqual(update.call_args.kwargs, {
            "expected_email": _OLD_EMAIL, "expected_token_generation": snapshot["token_generation"],
        })

    def test_same_session_snapshot_barrier_prevents_login(self) -> None:
        with (
            patch.object(_db, "get_account_token_snapshot", return_value=None),
            patch.object(_db, "update_account_liveness") as update,
            patch.object(_service, "_append_log"),
            ExitStack() as stack,
        ):
            login = Mock(side_effect=AssertionError("login must not run"))
            self._login_stack(stack, login)
            result = _service._check_live_in_current_session(
                self._session(), account_id=self.account_id, email=_OLD_EMAIL, email_source="test",
            )
        self.assertFalse(result["ok"])
        login.assert_not_called()
        update.assert_not_called()

    def test_same_session_competing_token_write_rejects_stale_token(self) -> None:
        def login(*_args, **_kwargs):
            snapshot = _db.get_account_token_snapshot(self.account_id, expected_email=_OLD_EMAIL)
            self.assertTrue(_db.update_account_access_token(
                self.account_id, access_token="synthetic-newer-token", expected_email=_OLD_EMAIL,
                expected_token_generation=snapshot["token_generation"],
            ))
            return {"accessToken": _FRESH_TOKEN}

        with ExitStack() as stack:
            self._login_stack(stack, login)
            log = stack.enter_context(patch.object(_service, "_append_log"))
            update = stack.enter_context(patch.object(_db, "update_account_liveness", wraps=_db.update_account_liveness))
            result = _service._check_live_in_current_session(
                self._session(), account_id=self.account_id, email=_OLD_EMAIL, email_source="test",
            )
        self.assertFalse(result["ok"])
        self.assertNotIn("access_token", result)
        self.assertNotIn("session", result)
        self.assertEqual(_db.get_account(self.account_id)["access_token"], "synthetic-newer-token")
        self.assertNotEqual(_db.get_account(self.account_id).get("live_check_status"), "live")
        self.assertNotIn("最新 AT 已写回", repr(log.call_args_list))
        update.assert_called_once()

    def test_initial_security_barrier_stops_before_mailbox_acquisition(self) -> None:
        claim = _db.claim_twofa_change(
            email=_OLD_EMAIL, owner_id="synthetic-owner", expected_account_id=self.account_id,
            expected_totp_secret="", expected_generation=None, registration_password="",
        )
        self.assertIsNotNone(claim)
        self.assertTrue(_service._SLOTS.acquire(blocking=False))
        with (
            patch.object(_service, "_append_log"),
            patch.object(_db, "finish_account_email_change", create=True) as finish,
            patch.object(_service, "acquire_email_from_source") as acquire,
            patch.object(_service, "_new_session") as session,
        ):
            result = _service._run(self.account_id, "test")
        self.assertFalse(result["ok"])
        acquire.assert_not_called()
        session.assert_not_called()
        self.assertFalse(finish.call_args.kwargs["ok"])
        self.assertIsNone(finish.call_args.kwargs["new_email"])

    def _run_remote_email_success(self, *, fail_fallback: bool) -> None:
        session = self._session()
        begin_tokens = []
        snapshots = []
        original_snapshot = _db.get_account_token_snapshot
        original_update = _db.update_account_liveness

        def snapshot(account_id, *, expected_email):
            result = original_snapshot(account_id, expected_email=expected_email)
            snapshots.append((expected_email, result))
            return result

        def begin(current_session, **kwargs):
            begin_tokens.append(kwargs["access_token"])
            return current_session, kwargs["access_token"], 1.0, False

        def finish(_account_id, *, ok, new_email=None, **_kwargs):
            if ok:
                self.assertTrue(_db.update_account_email(_OLD_EMAIL, new_email))
            return True

        def login(*_args, **_kwargs):
            if fail_fallback:
                raise RuntimeError("synthetic refresh failure")
            current = original_snapshot(self.account_id, expected_email=_NEW_EMAIL)
            self.assertTrue(_db.update_account_access_token(
                self.account_id, access_token="synthetic-newer-token", expected_email=_NEW_EMAIL,
                expected_token_generation=current["token_generation"],
            ))
            return {"accessToken": _FRESH_TOKEN}

        self.assertTrue(_service._SLOTS.acquire(blocking=False))
        with ExitStack() as stack:
            self._login_stack(stack, login)
            stack.enter_context(patch.object(_service, "_append_log"))
            stack.enter_context(patch.object(_db, "get_account_token_snapshot", side_effect=snapshot))
            update = stack.enter_context(patch.object(_db, "update_account_liveness", wraps=original_update))
            finish_mock = stack.enter_context(patch.object(_db, "finish_account_email_change", side_effect=finish, create=True))
            stack.enter_context(patch.object(_db, "mark_account_email_change_running", return_value=True, create=True))
            stack.enter_context(patch.object(_service, "acquire_email_from_source", return_value=_NEW_EMAIL))
            release = stack.enter_context(patch.object(_service, "release_email_if_unconsumed"))
            stack.enter_context(patch.object(_service, "email_material_line", return_value="synthetic"))
            stack.enter_context(patch.object(_service, "wait_for_otp", return_value="000000"))
            stack.enter_context(patch.object(_service, "_new_session", return_value=session))
            stack.enter_context(patch.object(_service, "_begin_change_with_optional_reauth", side_effect=begin))
            stack.enter_context(patch.object(_service, "_post_with_network_retry", return_value=({}, session)))
            enqueue = stack.enter_context(patch.object(
                _service, "_enqueue_live_check_after_change", side_effect=RuntimeError("synthetic enqueue failure"),
            ))
            result = _service._run(self.account_id, "test")

        self.assertTrue(result["ok"])
        self.assertEqual(result["email"], _NEW_EMAIL)
        self.assertFalse(result["live_check_started"])
        self.assertTrue(result["live_check_error"])
        self.assertEqual(begin_tokens, [_OLD_TOKEN])
        self.assertEqual([email for email, _snapshot in snapshots], [_OLD_EMAIL, _NEW_EMAIL])
        if fail_fallback:
            update.assert_not_called()
            enqueue.assert_called_once_with(self.account_id, _NEW_EMAIL)
            self.assertEqual(result["live_check_mode"], "queued")
        else:
            self.assertEqual(update.call_args.kwargs["expected_email"], _NEW_EMAIL)
            self.assertEqual(update.call_args.kwargs["expected_token_generation"], snapshots[1][1]["token_generation"])
            self.assertEqual(_db.get_account(self.account_id)["access_token"], "synthetic-newer-token")
            enqueue.assert_not_called()
        self.assertEqual(finish_mock.call_count, 1)
        self.assertTrue(finish_mock.call_args.kwargs["ok"])
        release.assert_not_called()

    def test_remote_email_success_survives_refresh_cas_failure(self) -> None:
        self._run_remote_email_success(fail_fallback=False)

    def test_remote_email_success_survives_refresh_and_enqueue_exceptions(self) -> None:
        self._run_remote_email_success(fail_fallback=True)

    def test_initial_token_comes_from_snapshot_not_account_read(self) -> None:
        account = _db.get_account(self.account_id)
        account["access_token"] = "synthetic-stale-account-read"
        session = self._session()
        self.assertTrue(_service._SLOTS.acquire(blocking=False))
        with (
            patch.object(_db, "get_account", return_value=account),
            patch.object(_db, "finish_account_email_change", create=True),
            patch.object(_db, "mark_account_email_change_running", return_value=True, create=True),
            patch.object(_service, "_append_log"),
            patch.object(_service, "acquire_email_from_source", return_value=_NEW_EMAIL),
            patch.object(_service, "email_material_line", return_value="synthetic"),
            patch.object(_service, "wait_for_otp", return_value="000000"),
            patch.object(_service, "_new_session", return_value=session),
            patch.object(_service, "_begin_change_with_optional_reauth", return_value=(session, _OLD_TOKEN, 1.0, False)) as begin,
            patch.object(_service, "_post_with_network_retry", return_value=({}, session)),
            patch.object(_service, "_check_live_in_current_session", return_value={"ok": True}),
        ):
            result = _service._run(self.account_id, "test")
        self.assertTrue(result["ok"])
        self.assertEqual(begin.call_args.kwargs["access_token"], _OLD_TOKEN)


def _isolated_contract(method: str):
    def run(self):
        self._run_contract(method)

    run.__name__ = method
    return run


for _name in dir(_EmailChangeContracts):
    if _name.startswith("test_"):
        setattr(EmailChangeTokenGenerationTests, _name, _isolated_contract(_name))


if __name__ == "__main__":
    if _CHILD:
        _db, _app_state_db, _violations = sandbox.bootstrap(_TEST_FILE)
        from core import email_change_service as _service

        suite = unittest.TestSuite([_EmailChangeContracts(sys.argv[2])])
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        sys.exit(0 if result.wasSuccessful() else 1)
    unittest.main()

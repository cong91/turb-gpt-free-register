"""Isolated token-generation checks for the live-check queue."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

_TEST_FILE = Path(__file__).resolve()
if str(_TEST_FILE.parent) not in sys.path:
    sys.path.insert(0, str(_TEST_FILE.parent))
import twofa_concurrency_sandbox as sandbox

_EMAIL = "live@example.invalid"
_OLD_TOKEN = "synthetic-old-token"
_NEW_TOKEN = "synthetic-live-token"
_CHILD = len(sys.argv) > 1 and sys.argv[1] == "--contract"
_db = None
_service = None
_violations = None
_ROUTE = {"proxy": None, "network_route": "direct", "proxy_mode": "auto"}


class LiveCheckTokenGenerationTests(unittest.TestCase):
    def _run_contract(self, method: str, *, named_tests: bool = False) -> None:
        with tempfile.TemporaryDirectory(prefix="live-token-generation-") as directory:
            root = Path(directory).resolve()
            self.assertFalse(root.is_relative_to(sandbox.PROJECT_ROOT))
            (root / "empty.env").write_text("", encoding="utf-8")
            command = ("--named-tests",) if named_tests else ("--contract", method)
            process = sandbox.launch(_TEST_FILE, root, *command)
            try:
                stdout, stderr = process.communicate(timeout=3 * sandbox.WORKER_TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate()
                self.fail(f"isolated contract timed out: {method}\n{stdout}\n{stderr}")
            self.assertEqual(process.returncode, 0, f"{method}\n{stdout}\n{stderr}")


class _LiveCheckContracts(unittest.TestCase if _CHILD else object):
    def setUp(self) -> None:
        self.addCleanup(self._assert_no_forbidden_access)
        self.account_id = _db.insert_account(email=_EMAIL, access_token=_OLD_TOKEN)

    def _assert_no_forbidden_access(self) -> None:
        self.assertEqual(_violations, [])

    def _run(self, check, *, email: str = _EMAIL, route: dict | None = None, proxies=None):
        self.assertTrue(_db.claim_account_live_check(acc_id=self.account_id, trigger="manual"))
        self.assertTrue(_service._QUEUE_SLOTS.acquire(blocking=False))
        with (
            patch.object(_service, "_append_log") as log,
            patch.object(_service, "resolve_rotating_proxy", side_effect=proxies or [None]) as resolve,
            patch.object(_service, "release_rotating_proxy", return_value=True),
            patch.object(_service, "resolve_plan_check_route", return_value=route or _ROUTE),
            patch.object(_service, "check_account_liveness", side_effect=check) as login,
            patch.object(_service, "_reenqueue_failed_plan_check") as plan,
        ):
            result = _service._run_live_check(
                account_id=self.account_id, email=email, proxy=None, trigger="manual",
            )
        return result, login, plan, log, resolve

    @staticmethod
    def _success(*_args, **_kwargs):
        return {"ok": True, "status": "live", "access_token": _NEW_TOKEN}

    def test_matching_snapshot_saves_token_and_reenqueues(self) -> None:
        snapshot = _db.get_account_token_snapshot(self.account_id, expected_email=_EMAIL)
        self.assertIsNotNone(snapshot)
        original_update = _db.update_account_liveness
        with patch.object(_db, "update_account_liveness", wraps=original_update) as update:
            result, login, plan, _log, _resolve = self._run(self._success)
        self.assertTrue(result["ok"])
        self.assertEqual(_db.get_account(self.account_id)["access_token"], _NEW_TOKEN)
        self.assertEqual(update.call_args.kwargs["expected_email"], _EMAIL)
        self.assertEqual(update.call_args.kwargs["expected_token_generation"], snapshot["token_generation"])
        login.assert_called_once()
        plan.assert_called_once_with(self.account_id, _EMAIL)

    def test_legacy_none_generation_is_passed_as_a_valid_snapshot(self) -> None:
        with closing(_db._sqlite_conn()) as connection:
            stored = connection.execute(
                "SELECT payload FROM accounts WHERE id=?", (self.account_id,),
            ).fetchone()
            row = json.loads(stored["payload"])
            row.pop("token_generation", None)
            connection.execute(
                "UPDATE accounts SET payload=? WHERE id=?",
                (json.dumps(row), self.account_id),
            )
            connection.commit()
        snapshot = _db.get_account_token_snapshot(self.account_id, expected_email=_EMAIL)
        self.assertIsNone(snapshot["token_generation"])
        with patch.object(_db, "update_account_liveness", wraps=_db.update_account_liveness) as update:
            result, _login, plan, _log, _resolve = self._run(self._success)
        self.assertTrue(result["ok"])
        self.assertIn("expected_token_generation", update.call_args.kwargs)
        self.assertIsNone(update.call_args.kwargs["expected_token_generation"])
        self.assertEqual(_db.get_account(self.account_id)["access_token"], _NEW_TOKEN)
        plan.assert_called_once_with(self.account_id, _EMAIL)

    def test_competing_token_write_rejects_stale_result_and_plan_enqueue(self) -> None:
        def login(*_args, **_kwargs):
            snapshot = _db.get_account_token_snapshot(self.account_id, expected_email=_EMAIL)
            self.assertTrue(_db.update_account_access_token(
                self.account_id, access_token="synthetic-newer-token", expected_email=_EMAIL,
                expected_token_generation=snapshot["token_generation"],
            ))
            return self._success()

        original_update = _db.update_account_liveness
        with patch.object(_db, "update_account_liveness", wraps=original_update) as update:
            result, _login, plan, log, _resolve = self._run(login)
        self.assertFalse(result["ok"])
        self.assertNotIn("access_token", result)
        self.assertNotIn("session", result)
        self.assertEqual(_db.get_account(self.account_id)["access_token"], "synthetic-newer-token")
        self.assertNotEqual(_db.get_account(self.account_id).get("live_check_status"), "live")
        update.assert_called_once()
        plan.assert_not_called()
        self.assertNotIn("已刷新最新 AT", repr(log.call_args_list))

    def test_claim_barrier_stops_before_proxy_and_login(self) -> None:
        claim = _db.claim_twofa_change(
            email=_EMAIL, owner_id="synthetic-owner", expected_account_id=self.account_id,
            expected_totp_secret="", expected_generation=None, registration_password="",
        )
        self.assertIsNotNone(claim)
        result, login, plan, _log, resolve = self._run(self._success)
        self.assertFalse(result["ok"])
        self.assertEqual(_db.get_account(self.account_id)["access_token"], _OLD_TOKEN)
        self.assertEqual(_db.get_account(self.account_id)["live_check_status"], "failed")
        resolve.assert_not_called()
        login.assert_not_called()
        plan.assert_not_called()

    def test_email_mismatch_does_not_write_metadata_or_log_in(self) -> None:
        result, login, plan, _log, resolve = self._run(self._success, email="wrong@example.invalid")
        self.assertFalse(result["ok"])
        self.assertEqual(_db.get_account(self.account_id)["access_token"], _OLD_TOKEN)
        self.assertEqual(_db.get_account(self.account_id)["live_check_status"], "running")
        resolve.assert_not_called()
        login.assert_not_called()
        plan.assert_not_called()

    def test_proxy_retry_keeps_initial_generation_even_after_aba(self) -> None:
        first_snapshot = _db.get_account_token_snapshot(self.account_id, expected_email=_EMAIL)
        attempts = []

        def login(*_args, **_kwargs):
            attempts.append(True)
            if len(attempts) == 1:
                self.assertTrue(_db.update_account_access_token(
                    self.account_id, access_token="synthetic-intermediate-token", expected_email=_EMAIL,
                    expected_token_generation=first_snapshot["token_generation"],
                ))
                newer = _db.get_account_token_snapshot(self.account_id, expected_email=_EMAIL)
                self.assertTrue(_db.update_account_access_token(
                    self.account_id, access_token=_OLD_TOKEN, expected_email=_EMAIL,
                    expected_token_generation=newer["token_generation"],
                ))
                return {"ok": False, "status": "failed", "error": "HTTP 403"}
            return self._success()

        original_update = _db.update_account_liveness
        with patch.object(_db, "update_account_liveness", wraps=original_update) as update:
            result, checked, plan, _log, _resolve = self._run(
                login,
                route={"proxy": "http://proxy.invalid:1", "network_route": "proxy", "proxy_mode": "auto"},
                proxies=["http://proxy.invalid:1", "http://proxy.invalid:2"],
            )
        self.assertFalse(result["ok"])
        self.assertEqual(checked.call_count, 2)
        self.assertEqual(update.call_args.kwargs["expected_token_generation"], first_snapshot["token_generation"])
        self.assertEqual(_db.get_account(self.account_id)["access_token"], _OLD_TOKEN)
        plan.assert_not_called()

    def test_existing_mocked_service_checks_in_guarded_process(self) -> None:
        self._run_contract("", named_tests=True)

    def test_exception_and_submit_failure_save_only_identity_guarded_metadata(self) -> None:
        with patch.object(_db, "update_account_liveness", wraps=_db.update_account_liveness) as update:
            result, _login, plan, _log, _resolve = self._run(RuntimeError("synthetic error"))
        self.assertFalse(result["ok"])
        self.assertEqual(update.call_args.kwargs, {"expected_email": _EMAIL})
        self.assertEqual(_db.get_account(self.account_id)["live_check_status"], "failed")
        plan.assert_not_called()
        with (
            patch.object(_service, "_append_log"),
            patch.object(_service, "_prepare_proxy_inventory"),
            patch.object(_service._EXECUTOR, "submit", side_effect=RuntimeError("submit failed")),
            patch.object(_db, "update_account_liveness", wraps=_db.update_account_liveness) as update,
        ):
            queued = _service.enqueue_account_live_check(account_id=self.account_id, email=_EMAIL)
        self.assertFalse(queued["accepted"])
        self.assertEqual(update.call_args.kwargs, {"expected_email": _EMAIL})
        self.assertEqual(_db.get_account(self.account_id)["access_token"], _OLD_TOKEN)


def _isolated_contract(method: str):
    def run(self):
        self._run_contract(method)

    run.__name__ = method
    return run


for _name in dir(_LiveCheckContracts):
    if _name.startswith("test_"):
        setattr(LiveCheckTokenGenerationTests, _name, _isolated_contract(_name))


if __name__ == "__main__":
    if _CHILD:
        _db, _app_state_db, _violations = sandbox.bootstrap(_TEST_FILE)
        from core import live_check_service as _service

        suite = unittest.TestSuite([_LiveCheckContracts(sys.argv[2])])
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        sys.exit(0 if result.wasSuccessful() else 1)
    unittest.main()

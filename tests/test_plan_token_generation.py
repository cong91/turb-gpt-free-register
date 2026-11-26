"""Offline token-epoch contracts for plan import and plan checks.

Each case runs in a fresh interpreter with a synthetic SQLite database and an
empty environment file. The shared 2FA sandbox installs network, process, file,
and SQLite guards before importing project code.
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

_TEST_FILE = Path(__file__).resolve()
_TEST_DIR = str(_TEST_FILE.parent)
if _TEST_DIR not in sys.path:
    sys.path.insert(0, _TEST_DIR)

import twofa_concurrency_sandbox as sandbox

_EMAIL = "plan-epoch@example.invalid"
_PASSWORD = "synthetic-password"
_SECRET = "JBSWY3DPEHPK3PXP"
_TOKEN_A = "synthetic-token-a"
_TOKEN_B = "synthetic-token-b"
_db = None
_violations = None
_IS_CHILD = len(sys.argv) > 1 and sys.argv[1] == "--contract"


class PlanTokenGenerationTests(unittest.TestCase):
    def _run_contract(self, method: str) -> None:
        with tempfile.TemporaryDirectory(prefix="plan-token-epoch-") as directory:
            root = Path(directory).resolve()
            (root / "empty.env").write_text("", encoding="utf-8")
            process = sandbox.launch(_TEST_FILE, root, "--contract", method)
            try:
                stdout, stderr = process.communicate(timeout=3 * sandbox.WORKER_TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate()
                self.fail(f"isolated test timed out: {method}\n{stdout}\n{stderr}")
            self.assertEqual(process.returncode, 0, f"{method}\n{stdout}\n{stderr}")


class _PlanTokenContracts(unittest.TestCase if _IS_CHILD else object):
    def setUp(self) -> None:
        self.addCleanup(self._assert_no_forbidden_access)
        self.account_id = _db.insert_account(
            email=_EMAIL, access_token=_TOKEN_A, registration_password=_PASSWORD,
            totp_secret=_SECRET, twofa_status="active",
        )

    def _assert_no_forbidden_access(self) -> None:
        self.assertEqual(_violations, [])

    def _snapshot(self) -> dict:
        snapshot = _db.get_account_token_snapshot(self.account_id, expected_email=_EMAIL)
        self.assertIsNotNone(snapshot)
        return snapshot

    def _save(self, token: str) -> None:
        snapshot = self._snapshot()
        self.assertTrue(_db.update_account_access_token(
            self.account_id, access_token=token, expected_email=_EMAIL,
            expected_token_generation=snapshot["token_generation"],
        ))

    def _assert_no_token_metadata(self, result: dict) -> None:
        self.assertNotIn("token_expired", result)
        self.assertNotIn("token_expires_at", result)

    def _assert_no_token_derived_fields(self, result: dict) -> None:
        for field in (
            "email", "user_name", "user_id", "account_id", "exp", "claim_plan_type",
            "token_expired", "token_expires_at", "needs_live_check",
        ):
            with self.subTest(field=field):
                self.assertNotIn(field, result)

    def _assert_plan_snapshots_have_no_token_metadata(self, row: dict) -> None:
        for field in ("plan_check_result_json", "plan_last_success_result_json"):
            with self.subTest(snapshot=field):
                snapshot = json.loads(row[field])
                self._assert_no_token_metadata(snapshot)
                self.assertEqual(snapshot["current_plan_type"], "plus")

    def _claim_rotation(self) -> None:
        row = _db.get_account(self.account_id)
        claim = _db.claim_twofa_change(
            email=_EMAIL, owner_id="synthetic-rotation-owner",
            expected_account_id=self.account_id, expected_totp_secret=_SECRET,
            expected_generation=row.get("twofa_generation"), registration_password=_PASSWORD,
        )
        self.assertIsNotNone(claim)

    def _login(self, login_action, before_proxy=None):
        from core import account_plan_import

        profile = SimpleNamespace(driver=object(), close=Mock(), cleanup=Mock())

        def proxy(*_args, **_kwargs):
            if before_proxy:
                before_proxy()
            return nullcontext((None, "direct"))

        with (
            patch.object(account_plan_import, "selected_account_proxy", side_effect=proxy),
            patch("core.browser_profile.open_browser_profile", return_value=profile),
            patch("core.account_security._login_and_get_access_token", side_effect=login_action),
        ):
            result = account_plan_import._login_and_save_account(
                account_id=self.account_id, email=_EMAIL, password=_PASSWORD, totp_secret=_SECRET,
            )
        profile.close.assert_called_once()
        profile.cleanup.assert_called_once()
        return result

    def _worker(self, generation, *, trigger="manual_import", check=None, rate_slot=None, recheck_delay=0):
        from core import plan_check_service as service

        check = check or Mock(return_value={"ok": True, "current_plan_type": "free"})
        with (
            patch.object(service, "required_account_proxy", return_value=nullcontext(("http://proxy.invalid", "proxy_pool"))),
            patch.object(service, "_wait_for_rate_slot", side_effect=rate_slot),
            patch.object(service, "_registration_recheck_delay", return_value=recheck_delay),
            patch.object(service.time, "sleep"),
            patch.object(service, "check_account_plan", check),
            patch.object(service._QUEUE_SLOTS, "release"),
            patch.object(service, "_run_auto_codex_oauth_for_free_account", return_value={"accepted": False, "reason": "disabled"}),
        ):
            return service._run_plan_check(
                account_id=self.account_id, email=_EMAIL, access_token=_TOKEN_A,
                trigger=trigger, proxy=None, timezone_offset_min="-", token_generation=generation,
            )

    def test_existing_plan_unit_suites_in_sandbox(self) -> None:
        names = [
            "tests.test_account_plan_import.AccountPlanImportTests",
            "tests.test_plan_check_service.PlanCheckWorkerLifecycleTests",
            "tests.test_plan_check_service.RunSyncPlanCheckTests",
        ]
        suite = unittest.defaultTestLoader.loadTestsFromNames(names)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        self.assertTrue(result.wasSuccessful())

    def test_sandbox_guards_are_installed_before_project_imports(self) -> None:
        from config import env_loader
        from core import app_state_db

        root = Path(os.environ[sandbox.ROOT_VARIABLE]).resolve()
        self.assertEqual(env_loader.env_path().resolve(), root / "empty.env")
        self.assertEqual(app_state_db.APP_STATE_DB_PATH.resolve(), root / "turb.sqlite3")
        with self.assertRaisesRegex(AssertionError, "network"):
            socket.create_connection(("example.invalid", 443))
        self.assertEqual(_violations.pop(), "network")
        with self.assertRaisesRegex(AssertionError, "SQLite outside"):
            sqlite3.connect(root.parent / "must-not-open.sqlite3")
        self.assertEqual(_violations.pop(), "SQLite outside temporary root")
        with self.assertRaisesRegex(AssertionError, "subprocess"):
            subprocess.Popen([sys.executable, "-c", "pass"])
        self.assertEqual(_violations.pop(), "subprocess")

    def test_login_snapshots_before_proxy_and_saves_with_none_epoch(self) -> None:
        from core import account_plan_import

        before = self._snapshot()
        self.assertIsNone(before["token_generation"])
        snapshot_read = Mock(wraps=_db.get_account_token_snapshot)

        def login(*_args):
            snapshot_read.assert_called_once_with(self.account_id, expected_email=_EMAIL)
            return _TOKEN_B

        with patch.object(account_plan_import.db, "get_account_token_snapshot", snapshot_read):
            result = self._login(
                login, before_proxy=lambda: snapshot_read.assert_called_once_with(self.account_id, expected_email=_EMAIL),
            )
        after = self._snapshot()
        self.assertTrue(result["ok"])
        self.assertEqual(after["access_token"], _TOKEN_B)
        self.assertIsNotNone(after["token_generation"])

    def test_login_cas_rejects_same_token_aba_and_does_not_enqueue(self) -> None:
        from core import account_plan_import

        def changed_during_login(*_args):
            self._save(_TOKEN_B)
            self._save(_TOKEN_A)
            return "obsolete-login-token"

        enqueue = Mock()
        with patch.object(account_plan_import, "_login_and_save_account", side_effect=lambda **_kwargs: self._login(changed_during_login)):
            account_plan_import._run_login_then_plan_check(
                account_id=self.account_id, email=_EMAIL, password=_PASSWORD, totp_secret=_SECRET,
                network_mode="auto", login_and_save=account_plan_import._login_and_save_account, enqueue=enqueue,
            )
        enqueue.assert_not_called()
        row = _db.get_account(self.account_id)
        self.assertEqual(row["access_token"], _TOKEN_A)
        self.assertEqual(row["plan_check_status"], "failed")
        self.assertEqual(row["plan_check_stage"], "login")

    def test_login_is_blocked_before_proxy_when_rotation_is_active(self) -> None:
        from core import account_plan_import

        self._claim_rotation()
        with patch.object(account_plan_import, "selected_account_proxy") as route:
            result = account_plan_import._login_and_save_account(
                account_id=self.account_id, email=_EMAIL, password=_PASSWORD, totp_secret=_SECRET,
            )
        self.assertFalse(result["ok"])
        route.assert_not_called()

    def test_enqueue_rejects_wrong_identity_or_token_before_claim(self) -> None:
        from core import plan_check_service as service

        with patch.object(service.db, "claim_account_plan_check") as claim:
            wrong_email = service.enqueue_account_plan_check(
                account_id=self.account_id, email="other@example.invalid", access_token=_TOKEN_A, trigger="manual",
            )
            stale = service.enqueue_account_plan_check(
                account_id=self.account_id, email=_EMAIL, access_token=_TOKEN_B, trigger="manual",
            )
        self.assertFalse(wrong_email["accepted"])
        self.assertFalse(stale["accepted"])
        claim.assert_not_called()

    def test_queue_captures_epoch_and_rotation_barrier_prevents_transport(self) -> None:
        from core import plan_check_service as service

        future = Mock()
        executor = Mock()
        executor.submit.return_value = future
        before = self._snapshot()
        with (
            patch.object(service, "prepare_rotating_proxy_lanes"),
            patch.object(service, "_get_executor_locked", return_value=executor),
        ):
            queued = service.enqueue_account_plan_check(
                account_id=self.account_id, email=_EMAIL, access_token=_TOKEN_A, trigger="manual_import",
            )
        self.assertTrue(queued["accepted"])
        args = executor.submit.call_args.kwargs
        self.assertEqual(args["token_generation"], before["token_generation"])
        self._claim_rotation()
        check = Mock()
        with (
            patch.object(service, "check_account_plan", check),
            patch.object(service, "required_account_proxy") as route,
        ):
            result = service._run_plan_check(**args)
        self.assertFalse(result["ok"])
        check.assert_not_called()
        route.assert_not_called()
        service._on_plan_check_done(future)

    def test_queued_token_aba_is_rejected_immediately_before_transport(self) -> None:
        self.assertTrue(_db.claim_account_plan_check(acc_id=self.account_id))
        generation = self._snapshot()["token_generation"]
        check = Mock()

        def change_after_rate_wait():
            self._save(_TOKEN_B)
            self._save(_TOKEN_A)

        result = self._worker(generation, check=check, rate_slot=change_after_rate_wait)
        self.assertFalse(result["ok"])
        check.assert_not_called()

    def test_stale_plan_result_keeps_plan_and_preserves_new_token_metadata(self) -> None:
        self.assertTrue(_db.claim_account_plan_check(acc_id=self.account_id))
        generation = self._snapshot()["token_generation"]

        def check(*_args, **_kwargs):
            self._save(_TOKEN_B)
            return {
                "ok": True, "current_plan_type": "plus", "plus_trial_eligible": False,
                "token_expired": True, "token_expires_at": "2000-01-01T00:00:00Z",
            }

        result = self._worker(generation, check=Mock(side_effect=check))
        row = _db.get_account(self.account_id)
        self.assertTrue(result["ok"])
        self.assertEqual(row["current_plan_type"], "plus")
        self.assertEqual(row["access_token"], _TOKEN_B)
        self.assertIs(row["token_expired"], False)
        self.assertIsNone(row["token_expires_at"])
        self._assert_plan_snapshots_have_no_token_metadata(row)

    def test_registration_recheck_stops_after_rotation_and_keeps_first_plan(self) -> None:
        self.assertTrue(_db.claim_account_plan_check(acc_id=self.account_id))
        generation = self._snapshot()["token_generation"]
        check = Mock(return_value={
            "ok": True, "current_plan_type": "free", "plus_trial_eligible": False,
            "token_expired": True, "token_expires_at": "2000-01-01T00:00:00Z",
        })
        calls = 0

        def rate_slot():
            nonlocal calls
            calls += 1
            if calls == 2:
                self._save(_TOKEN_B)

        result = self._worker(generation, trigger="registration_auto", check=check, rate_slot=rate_slot, recheck_delay=1)
        row = _db.get_account(self.account_id)
        self.assertTrue(result["ok"])
        check.assert_called_once()
        self.assertEqual(row["current_plan_type"], "free")
        self.assertIs(row["token_expired"], False)
        self.assertIsNone(row["token_expires_at"])

    def test_current_plan_result_updates_token_metadata_for_matching_none_epoch(self) -> None:
        self.assertTrue(_db.claim_account_plan_check(acc_id=self.account_id))
        generation = self._snapshot()["token_generation"]
        self.assertIsNone(generation)
        plan = {
            "ok": True, "current_plan_type": "plus", "plus_trial_eligible": False,
            "token_expired": False, "token_expires_at": "2030-01-01T00:00:00Z",
        }
        result = self._worker(generation, check=Mock(return_value=plan))
        self.assertTrue(result["ok"])
        row = _db.get_account(self.account_id)
        self.assertIs(row["token_expired"], False)
        self.assertEqual(row["token_expires_at"], "2030-01-01T00:00:00Z")
        self._assert_plan_snapshots_have_no_token_metadata(row)

    def test_current_failed_plan_updates_token_metadata_without_embedding_it(self) -> None:
        generation = self._snapshot()["token_generation"]
        failure = {
            "ok": False, "error": "expired", "token_expired": True,
            "token_expires_at": "2000-01-01T00:00:00Z",
        }
        self.assertTrue(_db.update_account_plan_check(
            acc_id=self.account_id, result=failure, expected_email=_EMAIL,
            expected_token_generation=generation,
        ))
        row = _db.get_account(self.account_id)
        self.assertIs(row["token_expired"], True)
        self.assertEqual(row["token_expires_at"], "2000-01-01T00:00:00Z")
        saved = json.loads(row["plan_check_result_json"])
        self._assert_no_token_metadata(saved)
        self.assertEqual(saved["error"], "expired")

    def test_unguarded_plan_update_keeps_plan_without_overwriting_token_metadata(self) -> None:
        self._save(_TOKEN_B)
        plan = {
            "ok": True, "current_plan_type": "plus", "token_expired": True,
            "token_expires_at": "2000-01-01T00:00:00Z",
        }
        self.assertTrue(_db.update_account_plan_check(acc_id=self.account_id, result=plan, expected_email=_EMAIL))
        row = _db.get_account(self.account_id)
        self.assertEqual(row["current_plan_type"], "plus")
        self.assertIs(row["token_expired"], False)
        self.assertIsNone(row["token_expires_at"])
        self._assert_plan_snapshots_have_no_token_metadata(row)
        self.assertTrue(plan["token_expired"])

    def test_failed_plan_snapshot_drops_stale_token_metadata_and_preserves_last_success(self) -> None:
        generation = self._snapshot()["token_generation"]
        success = {
            "ok": True, "current_plan_type": "plus", "token_expired": False,
            "token_expires_at": "2030-01-01T00:00:00Z",
        }
        self.assertTrue(_db.update_account_plan_check(
            acc_id=self.account_id, result=success, expected_email=_EMAIL,
            expected_token_generation=generation,
        ))
        last_success = _db.get_account(self.account_id)["plan_last_success_result_json"]
        self._save(_TOKEN_B)
        failure = {
            "ok": False, "error": "expired", "token_expired": True,
            "token_expires_at": "2000-01-01T00:00:00Z",
        }
        self.assertTrue(_db.update_account_plan_check(
            acc_id=self.account_id, result=failure, expected_email=_EMAIL,
            expected_token_generation=generation,
        ))
        row = _db.get_account(self.account_id)
        self.assertEqual(row["plan_last_success_result_json"], last_success)
        self._assert_no_token_metadata(json.loads(last_success))
        saved_failure = json.loads(row["plan_check_result_json"])
        self._assert_no_token_metadata(saved_failure)
        self.assertEqual(saved_failure["error"], "expired")
        self.assertIs(row["token_expired"], False)
        self.assertIsNone(row["token_expires_at"])
        self.assertTrue(failure["token_expired"])

    def test_sync_browser_check_uses_matching_epoch_for_token_metadata(self) -> None:
        from core import plan_check_service as service

        self._save(_TOKEN_B)
        plan = {
            "ok": True, "current_plan_type": "plus", "plus_trial_eligible": False,
            "token_expired": False, "token_expires_at": "2030-01-01T00:00:00Z",
        }
        with (
            patch.object(service, "_wait_for_rate_slot"),
            patch.object(service, "check_account_plan", return_value=plan),
        ):
            result = service.run_sync_plan_check(
                account_id=self.account_id, email=_EMAIL, access_token=_TOKEN_B,
                trigger="password_change", browser_transport=object(),
            )
        self.assertTrue(result["accepted"])
        self.assertIs(result["token_expired"], False)
        self.assertEqual(result["token_expires_at"], "2030-01-01T00:00:00Z")
        row = _db.get_account(self.account_id)
        self.assertEqual(row["token_expires_at"], "2030-01-01T00:00:00Z")
        self._assert_plan_snapshots_have_no_token_metadata(row)

    def test_sync_browser_mismatched_token_omits_metadata(self) -> None:
        from core import plan_check_service as service

        self._save(_TOKEN_B)
        plan = {
            "ok": True, "current_plan_type": "plus", "plus_trial_eligible": False,
            "token_expired": True, "token_expires_at": "2000-01-01T00:00:00Z",
            "email": _EMAIL, "user_name": "synthetic-user", "user_id": "synthetic-user-id",
            "account_id": "synthetic-account-id", "exp": 946684800, "claim_plan_type": "free",
            "needs_live_check": True,
        }
        with (
            patch.object(service, "_wait_for_rate_slot"),
            patch.object(service, "check_account_plan", return_value=plan),
        ):
            result = service.run_sync_plan_check(
                account_id=self.account_id, email=_EMAIL, access_token=_TOKEN_A,
                trigger="password_change", browser_transport=object(),
            )
        self.assertTrue(result["accepted"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["current_plan_type"], "plus")
        self._assert_no_token_derived_fields(result)
        self.assertTrue(plan["token_expired"])
        row = _db.get_account(self.account_id)
        self.assertEqual(row["current_plan_type"], "plus")
        self.assertIs(row["token_expired"], False)
        self.assertIsNone(row["token_expires_at"])
        self._assert_plan_snapshots_have_no_token_metadata(row)

    def test_sync_browser_mismatched_failure_omits_token_derived_fields(self) -> None:
        from core import plan_check_service as service

        self._save(_TOKEN_B)
        plan = {
            "ok": False, "error": "expired", "token_expired": True,
            "token_expires_at": "2000-01-01T00:00:00Z", "exp": 946684800,
            "claim_plan_type": "free", "needs_live_check": True,
        }
        with (
            patch.object(service, "_wait_for_rate_slot"),
            patch.object(service, "check_account_plan", return_value=plan),
        ):
            result = service.run_sync_plan_check(
                account_id=self.account_id, email=_EMAIL, access_token=_TOKEN_A,
                trigger="password_change", browser_transport=object(),
            )
        self.assertTrue(result["accepted"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "expired")
        self._assert_no_token_derived_fields(result)
        row = _db.get_account(self.account_id)
        self._assert_no_token_metadata(json.loads(row["plan_check_result_json"]))
        self.assertIs(row["token_expired"], False)
        self.assertIsNone(row["token_expires_at"])

    def test_sync_browser_check_under_claim_saves_plan_without_token_metadata(self) -> None:
        from core import plan_check_service as service

        self._claim_rotation()
        transport = object()
        plan = {
            "ok": True, "current_plan_type": "plus", "plus_trial_eligible": False,
            "token_expired": True, "token_expires_at": "2000-01-01T00:00:00Z",
            "email": _EMAIL, "user_name": "synthetic-user", "user_id": "synthetic-user-id",
            "account_id": "synthetic-account-id", "exp": 946684800, "claim_plan_type": "free",
            "needs_live_check": True,
        }
        with (
            patch.object(service, "_wait_for_rate_slot"),
            patch.object(service, "check_account_plan", return_value=plan) as check,
        ):
            result = service.run_sync_plan_check(
                account_id=self.account_id, email=_EMAIL, access_token=_TOKEN_A,
                trigger="twofa_change", browser_transport=transport,
            )
        self.assertTrue(result["accepted"])
        self.assertTrue(result["ok"])
        self._assert_no_token_derived_fields(result)
        self.assertIs(check.call_args.kwargs["browser_transport"], transport)
        row = _db.get_account(self.account_id)
        self.assertEqual(row["current_plan_type"], "plus")
        self.assertIsNot(row.get("token_expired"), True)
        self.assertNotEqual(row.get("token_expires_at"), "2000-01-01T00:00:00Z")
        self._assert_plan_snapshots_have_no_token_metadata(row)

    def test_sync_browser_token_aba_during_check_omits_metadata(self) -> None:
        from core import plan_check_service as service

        def check(*_args, **_kwargs):
            self._save(_TOKEN_B)
            self._save(_TOKEN_A)
            return {
                "ok": True, "current_plan_type": "plus", "plus_trial_eligible": False,
                "token_expired": True, "token_expires_at": "2000-01-01T00:00:00Z",
            }

        with (
            patch.object(service, "_wait_for_rate_slot"),
            patch.object(service, "check_account_plan", side_effect=check),
        ):
            result = service.run_sync_plan_check(
                account_id=self.account_id, email=_EMAIL, access_token=_TOKEN_A,
                trigger="password_change", browser_transport=object(),
            )
        self.assertTrue(result["accepted"])
        self.assertTrue(result["ok"])
        self._assert_no_token_derived_fields(result)
        row = _db.get_account(self.account_id)
        self.assertEqual(row["access_token"], _TOKEN_A)
        self.assertEqual(row["current_plan_type"], "plus")
        self.assertIs(row["token_expired"], False)
        self.assertIsNone(row["token_expires_at"])
        self._assert_plan_snapshots_have_no_token_metadata(row)

    def test_sync_browser_token_rotation_after_persistence_omits_metadata(self) -> None:
        from core import plan_check_service as service

        update = _db.update_account_plan_check

        def rotate_after_write(**kwargs):
            saved = update(**kwargs)
            self._save(_TOKEN_B)
            return saved

        plan = {
            "ok": True, "current_plan_type": "plus", "plus_trial_eligible": False,
            "token_expired": True, "token_expires_at": "2000-01-01T00:00:00Z",
            "email": _EMAIL, "user_name": "synthetic-user", "user_id": "synthetic-user-id",
            "account_id": "synthetic-account-id", "exp": 946684800, "claim_plan_type": "free",
            "needs_live_check": True,
        }
        with (
            patch.object(service, "_wait_for_rate_slot"),
            patch.object(service, "check_account_plan", return_value=plan),
            patch.object(service.db, "update_account_plan_check", side_effect=rotate_after_write),
        ):
            result = service.run_sync_plan_check(
                account_id=self.account_id, email=_EMAIL, access_token=_TOKEN_A,
                trigger="password_change", browser_transport=object(),
            )
        self.assertTrue(result["accepted"])
        self.assertTrue(result["ok"])
        self._assert_no_token_derived_fields(result)
        row = _db.get_account(self.account_id)
        self.assertEqual(row["access_token"], _TOKEN_B)
        self.assertIs(row["token_expired"], False)
        self.assertIsNone(row["token_expires_at"])
        self._assert_plan_snapshots_have_no_token_metadata(row)

    def test_sync_browser_claim_during_write_omits_metadata_after_release(self) -> None:
        from core import plan_check_service as service

        update = _db.update_account_plan_check

        def claim_during_write(**kwargs):
            with sqlite3.connect(_db._active_sqlite_path()) as connection:
                connection.execute(
                    "INSERT INTO twofa_security_cleanup_claims (account_id, owner_id, stage, claimed_at) "
                    "VALUES (?, ?, ?, ?)",
                    (self.account_id, "test-owner", "pending", "test-time"),
                )
            try:
                return update(**kwargs)
            finally:
                with sqlite3.connect(_db._active_sqlite_path()) as connection:
                    connection.execute(
                        "DELETE FROM twofa_security_cleanup_claims WHERE account_id=?", (self.account_id,),
                    )

        plan = {
            "ok": True, "current_plan_type": "plus", "plus_trial_eligible": False,
            "token_expired": True, "token_expires_at": "2000-01-01T00:00:00Z",
            "email": _EMAIL, "user_name": "synthetic-user", "user_id": "synthetic-user-id",
            "account_id": "synthetic-account-id", "exp": 946684800, "claim_plan_type": "free",
            "needs_live_check": True,
        }
        with (
            patch.object(service, "_wait_for_rate_slot"),
            patch.object(service, "check_account_plan", return_value=plan),
            patch.object(service.db, "update_account_plan_check", side_effect=claim_during_write),
        ):
            result = service.run_sync_plan_check(
                account_id=self.account_id, email=_EMAIL, access_token=_TOKEN_A,
                trigger="password_change", browser_transport=object(),
            )
        self.assertTrue(result["accepted"])
        self.assertTrue(result["ok"])
        self._assert_no_token_derived_fields(result)
        row = _db.get_account(self.account_id)
        self.assertEqual(row["current_plan_type"], "plus")
        self.assertIsNot(row.get("token_expired"), True)
        self.assertNotEqual(row.get("token_expires_at"), "2000-01-01T00:00:00Z")
        self._assert_plan_snapshots_have_no_token_metadata(row)

    def test_sync_browser_rejected_persistence_omits_metadata(self) -> None:
        from core import plan_check_service as service

        plan = {
            "ok": True, "current_plan_type": "plus", "plus_trial_eligible": False,
            "token_expired": True, "token_expires_at": "2000-01-01T00:00:00Z",
            "email": _EMAIL, "user_name": "synthetic-user", "user_id": "synthetic-user-id",
            "account_id": "synthetic-account-id", "exp": 946684800, "claim_plan_type": "free",
            "needs_live_check": True,
        }
        with (
            patch.object(service, "_wait_for_rate_slot"),
            patch.object(service, "check_account_plan", return_value=plan),
            patch.object(service.db, "update_account_plan_check", return_value=False) as update,
        ):
            result = service.run_sync_plan_check(
                account_id=self.account_id, email=_EMAIL, access_token=_TOKEN_A,
                trigger="password_change", browser_transport=object(),
            )
        update.assert_called_once()
        self.assertTrue(result["accepted"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["current_plan_type"], "plus")
        self._assert_no_token_derived_fields(result)
        self.assertTrue(plan["token_expired"])


def _isolated_contract(method: str):
    def run(self):
        self._run_contract(method)

    run.__name__ = method
    return run


for _name in dir(_PlanTokenContracts):
    if _name.startswith("test_"):
        setattr(PlanTokenGenerationTests, _name, _isolated_contract(_name))


if __name__ == "__main__":
    if _IS_CHILD:
        _db, _app_state_db, _violations = sandbox.bootstrap(_TEST_FILE)
        suite = unittest.TestSuite([_PlanTokenContracts(sys.argv[2])])
        outcome = unittest.TextTestRunner(verbosity=2).run(suite)
        sys.exit(0 if outcome.wasSuccessful() else 1)
    unittest.main()

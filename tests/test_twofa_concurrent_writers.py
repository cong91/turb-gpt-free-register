"""Isolated regression contracts for logout-all and competing TOTP writers.

Run this file directly with unittest. Each scenario runs in its own subprocess,
with all project imports, SQLite connections and external effects guarded by
``twofa_concurrency_sandbox``. Browser and remote logout actions are synthetic;
the real persistence and workflow code is exercised against temporary SQLite.
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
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

_EMAIL = "concurrent@example.invalid"
_PASSWORD = "synthetic-password"
_OLD_SECRET = "JBSWY3DPEHPK3PXP"
_NEW_SECRET = "GEZDGNBVGY3TQOJQ"
_STALE_SECRET = "MFRGGZDFMZTWQ2LK"
_TOKEN_A = "synthetic-token-a-before-logout"
_TOKEN_B = "synthetic-token-b-before-logout"
_TOKEN_AFTER = "synthetic-token-issued-after-logout"
_ROTATION_OWNER = "synthetic-rotation-owner"
_CLEANUP_OWNER = "synthetic-cleanup-owner"
_TIMEOUT = sandbox.WORKER_TIMEOUT
_IS_CONTRACT_CHILD = len(sys.argv) >= 2 and sys.argv[1] == "--contract"
_db = None
_violations = None
_generations: dict[int, str] = {}


def _wait(event: threading.Event, description: str) -> None:
    if not event.wait(_TIMEOUT):
        raise AssertionError(f"timed out waiting for {description}")


def _claim(account_id: int, *, owner: str = _ROTATION_OWNER, secret: str = _OLD_SECRET,
           snapshot_generation: str | None = None) -> dict | None:
    return _db.claim_twofa_change(
        email=_EMAIL, owner_id=owner, expected_account_id=account_id,
        expected_totp_secret=secret, expected_generation=snapshot_generation,
        registration_password=_PASSWORD,
    )


def _begin(account_id: int) -> dict | None:
    claim = _claim(account_id)
    if claim:
        _generations[account_id] = claim["generation"]
    return claim


def _save_rotation(account_id: int) -> bool:
    current_token = _db.get_account(account_id).get("access_token")
    return _db.update_account_2fa(
        account_id,
        status="active",
        totp_secret=_NEW_SECRET,
        registration_password=_PASSWORD,
        access_token=current_token,
        rotation_owner_id=_ROTATION_OWNER,
        expected_email=_EMAIL,
        expected_totp_secret=_OLD_SECRET,
        expected_generation=_generations[account_id],
        claim_owner_id=_CLEANUP_OWNER,
        security_cleanup={
            "status": "pending", "passkeys_removed": False,
            "logout_all_confirmed": False, "removed_count": 0,
            "access_token_saved": True,
        },
    )


def _checkpoint(account_id: int, status: str) -> bool:
    return _db.update_twofa_security_cleanup(
        account_id,
        status=status,
        passkeys_removed=status in {"passkeys_removed", "logout_submitted", "uncertain"},
        logout_all_confirmed=False,
        removed_count=0,
        claim_owner_id=_CLEANUP_OWNER,
        expected_email=_EMAIL,
        expected_totp_secret=_NEW_SECRET,
        expected_generation=_generations[account_id],
    )


def _complete(account_id: int) -> bool:
    return _db.complete_twofa_security_cleanup(
        account_id,
        expected_access_token=_TOKEN_A,
        removed_count=0,
        claim_owner_id=_CLEANUP_OWNER,
        expected_email=_EMAIL,
        expected_totp_secret=_NEW_SECRET,
        expected_generation=_generations[account_id],
    )


def _seed(account_id: int) -> None:
    if not _begin(account_id):
        raise AssertionError("rotation intent was not acquired")
    if not _save_rotation(account_id):
        raise AssertionError("new TOTP and cleanup claim were not saved")


def _reach_logout(account_id: int) -> None:
    if not _checkpoint(account_id, "passkeys_removed"):
        raise AssertionError("passkeys_removed checkpoint was not saved")
    if not _checkpoint(account_id, "logout_submitted"):
        raise AssertionError("logout_submitted checkpoint was not saved")


def _profile() -> SimpleNamespace:
    return SimpleNamespace(provider="offline", driver=object(), close=Mock(), cleanup=Mock())


class TwofaConcurrentWritersTests(unittest.TestCase):
    """One fresh interpreter and synthetic database per named contract."""

    def _run_contract(self, method: str) -> None:
        with tempfile.TemporaryDirectory(prefix="twofa-writers-") as directory:
            root = Path(directory).resolve()
            self.assertFalse(root.is_relative_to(sandbox.PROJECT_ROOT))
            (root / "empty.env").write_text("", encoding="utf-8")
            process = sandbox.launch(_TEST_FILE, root, "--contract", method)
            try:
                stdout, stderr = process.communicate(timeout=3 * _TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate()
                self.fail(f"isolated test timed out: {method}\n{stdout}\n{stderr}")
            self.assertEqual(process.returncode, 0, f"{method}\n{stdout}\n{stderr}")


class _ConcurrentWriterContracts(unittest.TestCase if _IS_CONTRACT_CHILD else object):
    """Behavior assertions executed only inside the guarded child process."""

    def setUp(self) -> None:
        self.root = Path(os.environ[sandbox.ROOT_VARIABLE]).resolve()
        self.addCleanup(self._assert_no_forbidden_access)
        self.account_id = _db.insert_account(
            email=_EMAIL,
            access_token=_TOKEN_A,
            registration_password=_PASSWORD,
            totp_secret=_OLD_SECRET,
            twofa_status="active",
        )

    def _assert_no_forbidden_access(self) -> None:
        self.assertEqual(_violations, [], "test attempted an unapproved network, file, process, or DB access")

    def _row(self) -> dict:
        row = _db.get_account(self.account_id)
        self.assertIsInstance(row, dict)
        return row

    def _assert_new_totp_and_stage(self, stage: str) -> None:
        row = self._row()
        self.assertEqual(row.get("totp_secret"), _NEW_SECRET)
        self.assertEqual(row.get("twofa_status"), "active")
        self.assertEqual(row.get("twofa_security_cleanup", {}).get("status"), stage)

    def _assert_not_live_or_exported(self, forbidden_token: str) -> None:
        """Inspect public reads, a real plan queue, and any existing exports."""
        row = self._row()
        self.assertNotEqual(row.get("access_token"), forbidden_token)
        self.assertNotIn(forbidden_token, _db.account_line(row, "legacy"))
        from core import account_plan_import

        queued = []
        with patch.object(account_plan_import, "_schedule_login_tasks"):
            result = account_plan_import.queue_imported_plan_checks(
                _EMAIL,
                get_account_by_email=_db.get_account_by_email,
                enqueue=lambda **kwargs: queued.append(kwargs) or {"accepted": True},
            )
        self.assertIsInstance(result, dict)
        self.assertNotIn(forbidden_token, [entry.get("access_token") for entry in queued])
        for name in ("accounts.json", "accounts.txt", "tokens.txt", "viewer.html"):
            path = self.root / name
            if path.exists():
                self.assertNotIn(forbidden_token, path.read_text(encoding="utf-8"), name)

    def test_sandbox_guards_precede_config_and_project_imports(self) -> None:
        from config import env_loader
        from core import app_state_db

        self.assertEqual(env_loader.env_path().resolve(), self.root / "empty.env")
        self.assertEqual(app_state_db.APP_STATE_DB_PATH.resolve(), self.root / "turb.sqlite3")
        self.assertEqual(self._row()["email"], _EMAIL)
        with self.assertRaisesRegex(AssertionError, "SQLite outside"):
            sqlite3.connect(self.root.parent / "must-not-open.sqlite3")
        self.assertEqual(_violations.pop(), "SQLite outside temporary root")
        with self.assertRaisesRegex(AssertionError, "network"):
            socket.create_connection(("example.invalid", 443))
        self.assertEqual(_violations.pop(), "network")
        from curl_cffi import Curl
        with self.assertRaisesRegex(AssertionError, "network"):
            Curl().perform()
        self.assertEqual(_violations.pop(), "network")
        with self.assertRaisesRegex(AssertionError, "file outside"):
            (sandbox.PROJECT_ROOT / ".env").read_text(encoding="utf-8")
        self.assertEqual(_violations.pop(), "file outside temporary root")

    def _run_interleaved_cleanup(self, outcome: str) -> tuple[bool, dict]:
        from core import twofa_change_cleanup

        # This writer reads its token generation before the competing change
        # claims the account, then tries its CAS during cleanup.
        token_snapshot = _db.get_account_token_snapshot(self.account_id, expected_email=_EMAIL)
        self.assertIsNotNone(token_snapshot)
        _seed(self.account_id)
        writer_finished = threading.Event()
        writer_results = []
        writer_failures = []
        observed_before_logout = []
        reached_logout = []
        facts = {"passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 0}

        def competing_writer() -> None:
            try:
                writer_results.append(_db.update_account_access_token(
                    self.account_id, access_token=_TOKEN_B, expected_email=_EMAIL,
                    expected_token_generation=token_snapshot["token_generation"],
                ))
            except BaseException as exc:
                writer_failures.append(exc)
            finally:
                writer_finished.set()

        def cleanup(_driver, *, checkpoint, **_kwargs):
            checkpoint("passkeys_removed", {**facts, "passkeys_removed": True})
            writer = threading.Thread(target=competing_writer, daemon=True)
            writer.start()
            _wait(writer_finished, "concurrent token writer to commit or reject before logout")
            writer.join(_TIMEOUT)
            if not writer_results or writer_failures:
                raise AssertionError("concurrent token writer did not complete cleanly")
            observed_before_logout.append(self._row().get("access_token"))
            checkpoint("logout_submitted", {**facts, "passkeys_removed": True})
            reached_logout.append(True)
            if outcome == "uncertain":
                raise TimeoutError("synthetic logout confirmation lost")
            checkpoint("complete", {**facts, "passkeys_removed": True, "logout_all_confirmed": True})
            return {"status": "complete", **facts, "passkeys_removed": True, "logout_all_confirmed": True}

        with patch.object(twofa_change_cleanup, "ensure_browser_identity", return_value=_TOKEN_A):
            result = twofa_change_cleanup.run_cleanup(
                None, account_id=self.account_id, email=_EMAIL, password=_PASSWORD,
                totp_secret=_NEW_SECRET, access_token=_TOKEN_A, stage="pending",
                claim_owner_id=_CLEANUP_OWNER, generation=_generations[self.account_id],
                cleanup_runner=cleanup,
            )
        self.assertEqual(writer_failures, [])
        self.assertEqual(len(writer_results), 1)
        self.assertEqual(reached_logout, [True], "test did not reach the submitted logout checkpoint")
        if writer_results[0]:
            self.assertEqual(observed_before_logout, [_TOKEN_B], "writer must commit before logout")
        else:
            self.assertNotIn(_TOKEN_B, observed_before_logout)
        return bool(writer_results[0]), result

    def test_competing_token_writer_before_logout_is_fenced_after_complete(self) -> None:
        _committed, result = self._run_interleaved_cleanup("complete")
        self.assertEqual(result.get("status"), "complete")
        self._assert_new_totp_and_stage("complete")
        self._assert_not_live_or_exported(_TOKEN_B)
        self._assert_not_live_or_exported(_TOKEN_A)

    def test_competing_token_writer_before_logout_is_fenced_after_uncertain(self) -> None:
        _committed, result = self._run_interleaved_cleanup("uncertain")
        self.assertEqual(result.get("status"), "uncertain")
        self.assertIs(result.get("retryable"), False)
        self.assertIn(self._row()["twofa_security_cleanup"]["status"], {"logout_submitted", "uncertain"})
        self._assert_not_live_or_exported(_TOKEN_B)
        self._assert_not_live_or_exported(_TOKEN_A)

    def _run_precommitted_token(self, *, uncertain: bool) -> None:
        snapshot = _db.get_account_token_snapshot(self.account_id, expected_email=_EMAIL)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["access_token"], _TOKEN_A)
        writer_results = []
        writer_errors = []

        def writer() -> None:
            try:
                writer_results.append(_db.update_account_access_token(
                    self.account_id, access_token=_TOKEN_B, expected_email=_EMAIL,
                    expected_token_generation=snapshot["token_generation"],
                ))
            except BaseException as exc:
                writer_errors.append(exc)

        thread = threading.Thread(target=writer, daemon=True)
        thread.start()
        thread.join(_TIMEOUT)
        self.assertFalse(thread.is_alive(), "pre-logout token writer did not finish")
        self.assertEqual(writer_errors, [])
        self.assertEqual(writer_results, [True], "B must actually commit before rotation and logout")
        self.assertEqual(self._row().get("access_token"), _TOKEN_B)
        _seed(self.account_id)
        self.assertEqual(self._row().get("access_token"), _TOKEN_B)
        _reach_logout(self.account_id)
        if uncertain:
            self.assertTrue(_checkpoint(self.account_id, "uncertain"))
            self._assert_new_totp_and_stage("uncertain")
        else:
            self.assertTrue(_complete(self.account_id))
            self._assert_new_totp_and_stage("complete")
        self._assert_not_live_or_exported(_TOKEN_B)

    def test_token_b_actually_committed_before_logout_is_not_live_after_complete(self) -> None:
        self._run_precommitted_token(uncertain=False)

    def test_token_b_actually_committed_before_logout_is_not_live_after_uncertain(self) -> None:
        self._run_precommitted_token(uncertain=True)

    def test_crash_at_logout_submitted_quarantines_token_and_forbids_retry(self) -> None:
        worker = sandbox.LineWorker(sandbox.launch(_TEST_FILE, self.root, "--worker", "crash-logout", str(self.account_id)))
        try:
            self.assertEqual(worker.receive(), "submitted")
            code, error = worker.finish()
            self.assertEqual(code, 73, error)
        finally:
            worker.kill()
        self._assert_new_totp_and_stage("logout_submitted")
        self._assert_not_live_or_exported(_TOKEN_A)
        from core import browser_twofa_change
        from core.account_security import TwofaChangeInput

        with (
            patch.object(browser_twofa_change, "open_browser_profile", side_effect=AssertionError("browser forbidden")) as opened,
            patch.object(browser_twofa_change, "change_twofa_in_browser", side_effect=AssertionError("rotation forbidden")) as rotated,
        ):
            result = browser_twofa_change.run_twofa_change(TwofaChangeInput(_EMAIL, _PASSWORD, _OLD_SECRET))
        self.assertFalse(result.get("ok"))
        self.assertIs(result.get("retryable"), False)
        opened.assert_not_called()
        rotated.assert_not_called()
        self._assert_new_totp_and_stage("logout_submitted")

    def test_token_issued_after_logout_completion_can_be_saved_and_used(self) -> None:
        _seed(self.account_id)
        _reach_logout(self.account_id)
        self.assertTrue(_complete(self.account_id))
        snapshot = _db.get_account_token_snapshot(self.account_id, expected_email=_EMAIL)
        self.assertIsNotNone(snapshot, "a new login must be possible after cleanup completes")
        self.assertTrue(_db.update_account_access_token(
            self.account_id, access_token=_TOKEN_AFTER, expected_email=_EMAIL,
            expected_token_generation=snapshot["token_generation"],
        ))
        row = self._row()
        self.assertEqual(row.get("access_token"), _TOKEN_AFTER)
        self.assertIsNot(row.get("token_expired"), True)
        self._assert_new_totp_and_stage("complete")
        from core.account_plan_import import queue_imported_plan_checks

        queued = []
        queue_imported_plan_checks(
            _EMAIL, get_account_by_email=_db.get_account_by_email,
            enqueue=lambda **kwargs: queued.append(kwargs) or {"accepted": True},
        )
        self.assertEqual([item["access_token"] for item in queued], [_TOKEN_AFTER])

    def test_login_started_before_logout_cannot_save_its_old_token_after_completion(self) -> None:
        from core import account_plan_import, account_security, browser_profile

        login_ready = threading.Event()
        release_login = threading.Event()
        saved = []
        failures = []
        issued = []

        def old_login(*_args, **_kwargs):
            issued.append(_TOKEN_B)  # The remote fixture issued B before logout.
            login_ready.set()
            _wait(release_login, "release of pre-logout login")
            return issued[0]

        def run_login() -> None:
            try:
                saved.append(account_plan_import._login_and_save_account(
                    account_id=self.account_id, email=_EMAIL, password=_PASSWORD,
                    totp_secret=_OLD_SECRET, network_mode="direct",
                ))
            except BaseException as exc:
                failures.append(exc)

        with (
            patch.object(account_plan_import, "selected_account_proxy", return_value=nullcontext((None, "direct"))),
            patch.object(browser_profile, "open_browser_profile", side_effect=_profile),
            patch.object(account_security, "_login_and_get_access_token", side_effect=old_login),
        ):
            thread = threading.Thread(target=run_login, daemon=True)
            thread.start()
            try:
                _wait(login_ready, "old login to finish before logout")
                _seed(self.account_id)
                _reach_logout(self.account_id)
                self.assertTrue(_complete(self.account_id))
            finally:
                release_login.set()
                thread.join(_TIMEOUT)
            self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(issued, [_TOKEN_B])
        self.assertEqual(len(saved), 1)
        self.assertFalse(saved[0].get("ok"), "stale token writer reported success")
        self._assert_new_totp_and_stage("complete")
        self._assert_not_live_or_exported(_TOKEN_B)

    def test_stale_rotation_cannot_claim_after_another_rotation_completes(self) -> None:
        stale = _db.get_account(self.account_id)
        self.assertEqual(stale["totp_secret"], _OLD_SECRET)
        _seed(self.account_id)
        _reach_logout(self.account_id)
        self.assertTrue(_complete(self.account_id))
        before = self._row()
        self.assertFalse(_claim(
            self.account_id, owner="stale-worker", secret=stale["totp_secret"],
            snapshot_generation=stale.get("twofa_generation"),
        ))
        after = self._row()
        self.assertEqual(after.get("totp_secret"), before.get("totp_secret"))
        self.assertEqual(after.get("twofa_security_cleanup"), before.get("twofa_security_cleanup"))
        self.assertFalse(_db.has_twofa_security_cleanup_claim(self.account_id))

    def test_credential_import_cannot_overwrite_claimed_new_factor(self) -> None:
        from core import account_plan_import

        _seed(self.account_id)
        snapshot = self._row()
        snapshot["access_token"] = ""
        # Do not run an asynchronous login after this contract has returned;
        # only the real synchronous credential import/write is under test here.
        with patch.object(account_plan_import, "_schedule_login_tasks"):
            queued = account_plan_import.queue_imported_plan_checks(
                f"{_EMAIL} | {_PASSWORD} | {_STALE_SECRET}",
                get_account_by_email=lambda _email: snapshot,
                enqueue=lambda **_kwargs: {"accepted": True},
                login_and_save=lambda **_kwargs: {"ok": False, "error": "offline fixture"},
            )
        self.assertIsInstance(queued, dict)
        self._assert_new_totp_and_stage("pending")
        self.assertTrue(_db.has_twofa_security_cleanup_claim(self.account_id))
        self.assertFalse(_db.release_twofa_security_cleanup_claim(
            self.account_id, owner_id="other-owner", expected_email=_EMAIL,
            expected_totp_secret=_NEW_SECRET, expected_generation=_generations[self.account_id],
        ))

    def test_totp_setup_result_cannot_replace_claimed_new_factor(self) -> None:
        _seed(self.account_id)
        _db.update_account_totp_secret(
            self.account_id, {"ok": True, "status": "success", "totp_secret": _STALE_SECRET},
        )
        self._assert_new_totp_and_stage("pending")
        self.assertTrue(_db.has_twofa_security_cleanup_claim(self.account_id))

    def test_credential_revision_change_fences_stale_rotation_commit(self) -> None:
        self.assertTrue(_begin(self.account_id))
        before = self._row()
        self.assertTrue(_db.update_account_password(
            self.account_id, password="new-password-from-competing-writer",
        ))
        changed = self._row()
        self.assertNotEqual(changed.get("credential_generation"), before.get("credential_generation"))
        self.assertFalse(
            _save_rotation(self.account_id),
            "rotation with a stale credential revision reported success",
        )
        after = self._row()
        self.assertEqual(after.get("totp_secret"), _OLD_SECRET)
        self.assertNotIn("twofa_security_cleanup", after)
        self.assertTrue(after.get("twofa_change_in_flight"))
        self.assertTrue(after.get("twofa_change_credential_generation"))

    def test_stale_setup_finish_cannot_commit_after_password_revision_change(self) -> None:
        email = "setup-revision@example.invalid"
        account_id = _db.insert_account(
            email=email, access_token=_TOKEN_A, registration_password=_PASSWORD,
            totp_secret=None, twofa_status="pending",
        )
        initial = _db.get_account(account_id)
        setup = _db.claim_twofa_change(
            email=email, owner_id="setup-owner", expected_account_id=account_id,
            expected_totp_secret="", expected_generation=initial.get("twofa_generation"),
            registration_password=_PASSWORD, purpose="setup",
        )
        self.assertIsNotNone(setup)
        self.assertTrue(_db.update_account_password(account_id, password="new-password"))
        self.assertFalse(_db.finish_twofa_setup(
            account_id,
            owner_id="setup-owner",
            expected_email=email,
            expected_totp_secret="",
            expected_generation=setup["generation"],
            totp_secret=_NEW_SECRET,
            access_token=_TOKEN_AFTER,
            extra={},
        ))
        row = _db.get_account(account_id)
        self.assertFalse(row.get("totp_secret"))
        self.assertEqual(row.get("access_token"), _TOKEN_A)
        self.assertTrue(row.get("twofa_change_in_flight"))
        self.assertEqual(row.get("twofa_change_purpose"), "setup")

    def test_liveness_writer_with_stale_token_generation_cannot_replace_new_token(self) -> None:
        snapshot = _db.get_account_token_snapshot(self.account_id, expected_email=_EMAIL)
        self.assertIsNotNone(snapshot)
        self.assertTrue(_db.update_account_access_token(
            self.account_id,
            access_token=_TOKEN_B,
            expected_email=_EMAIL,
            expected_token_generation=snapshot["token_generation"],
        ))
        self.assertFalse(_db.update_account_liveness(
            self.account_id,
            {"ok": True, "status": "live", "access_token": "stale-live-token"},
            expected_email=_EMAIL,
            expected_token_generation=snapshot["token_generation"],
        ))
        row = self._row()
        self.assertEqual(row.get("access_token"), _TOKEN_B)
        self.assertEqual(row.get("live_check_status"), "failed")
        self.assertIn("Token state changed", row.get("live_check_error", ""))
        fresh = _db.get_account_token_snapshot(self.account_id, expected_email=_EMAIL)
        self.assertIsNotNone(fresh)
        self.assertTrue(_db.update_account_liveness(
            self.account_id,
            {"ok": True, "status": "live", "access_token": _TOKEN_AFTER},
            expected_email=_EMAIL,
            expected_token_generation=fresh["token_generation"],
        ))
        self.assertEqual(self._row().get("access_token"), _TOKEN_AFTER)

    def test_finish_and_finalize_setup_require_owner_and_sync_outlook_archive(self) -> None:
        email = "archive-setup@example.invalid"
        account_id = _db.insert_account(
            email=email, access_token=_TOKEN_A, registration_password=_PASSWORD,
            totp_secret=None, twofa_status="pending",
        )
        inserted, skipped = _db.import_outlook_accounts([{
            "email": email,
            "password": "outlook-material-password",
            "client_id": "synthetic-client-id",
            "refresh_token": "synthetic-refresh-token",
        }])
        self.assertEqual((inserted, skipped), (1, 0))
        initial = _db.get_account(account_id)
        setup = _db.claim_twofa_change(
            email=email, owner_id="archive-owner", expected_account_id=account_id,
            expected_totp_secret="", expected_generation=initial.get("twofa_generation"),
            registration_password=_PASSWORD, purpose="setup",
        )
        self.assertIsNotNone(setup)
        finish_kwargs = {
            "expected_email": email,
            "expected_totp_secret": "",
            "expected_generation": setup["generation"],
            "totp_secret": _NEW_SECRET,
            "access_token": _TOKEN_AFTER,
            "extra": {"user": {"id": "synthetic-user"}, "account": {"planType": "free"}},
        }
        self.assertFalse(_db.finish_twofa_setup(account_id, owner_id="wrong-owner", **finish_kwargs))
        self.assertEqual(_db.get_outlook_by_email(email).get("status"), "available")
        self.assertTrue(_db.finish_twofa_setup(account_id, owner_id="archive-owner", **finish_kwargs))
        committed = _db.get_account(account_id)
        self.assertEqual(committed.get("totp_secret"), _NEW_SECRET)
        self.assertEqual(committed.get("access_token"), _TOKEN_AFTER)
        self.assertEqual(committed.get("twofa_change_purpose"), "setup_committed")
        self.assertTrue(committed.get("twofa_change_in_flight"))
        pool = _db.get_outlook_by_email(email)
        self.assertEqual(pool.get("status"), "used")
        self.assertEqual(pool.get("registered_account_id"), account_id)
        self.assertEqual(pool.get("access_token"), _TOKEN_AFTER)
        self.assertEqual(pool.get("totp_secret"), _NEW_SECRET)
        self.assertTrue(_db.update_twofa_setup_metadata(
            account_id,
            owner_id="archive-owner",
            expected_email=email,
            expected_totp_secret=_NEW_SECRET,
            expected_generation=setup["generation"],
            updates={
                "codex": {"status": "success", "ok": True},
                "network_traffic": {"bytes": 42},
            },
        ))
        committed = _db.get_account(account_id)
        committed_extra = json.loads(committed["extra_json"])
        self.assertEqual(committed_extra["codex"]["status"], "success")
        self.assertEqual(committed_extra["network_traffic"]["bytes"], 42)
        self.assertEqual(committed.get("codex_status"), "success")
        committed_exports = json.loads((self.root / "accounts.json").read_text(encoding="utf-8"))
        committed_export = next(row for row in committed_exports if int(row["id"]) == account_id)
        self.assertEqual(committed_export.get("totp_secret"), _NEW_SECRET)
        self.assertEqual(committed_export.get("access_token"), _TOKEN_AFTER)
        self.assertEqual(committed_export.get("twofa_change_purpose"), "setup_committed")
        committed_export_text = (self.root / "accounts.json").read_text(encoding="utf-8")
        self.assertIn(email, (self.root / "accounts.txt").read_text(encoding="utf-8"))
        self.assertIn(_TOKEN_AFTER, (self.root / "tokens.txt").read_text(encoding="utf-8"))
        self.assertFalse(_db.finalize_twofa_setup(
            account_id,
            owner_id="wrong-owner",
            expected_email=email,
            expected_totp_secret=_NEW_SECRET,
            expected_generation=setup["generation"],
        ))
        self.assertTrue(_db.get_account(account_id).get("twofa_change_in_flight"))
        self.assertEqual(
            (self.root / "accounts.json").read_text(encoding="utf-8"),
            committed_export_text,
        )
        self.assertTrue(_db.finalize_twofa_setup(
            account_id,
            owner_id="archive-owner",
            expected_email=email,
            expected_totp_secret=_NEW_SECRET,
            expected_generation=setup["generation"],
        ))
        finalized = _db.get_account(account_id)
        self.assertNotIn("twofa_change_in_flight", finalized)
        self.assertNotIn("twofa_change_owner_hash", finalized)
        self.assertNotIn("twofa_change_purpose", finalized)
        self.assertEqual(finalized.get("totp_secret"), _NEW_SECRET)
        self.assertFalse(_db.update_twofa_setup_metadata(
            account_id,
            owner_id="archive-owner",
            expected_email=email,
            expected_totp_secret=_NEW_SECRET,
            expected_generation=setup["generation"],
            updates={"codex": {"status": "failed", "message": "stale"}},
        ))
        finalized_exports = json.loads((self.root / "accounts.json").read_text(encoding="utf-8"))
        finalized_export = next(row for row in finalized_exports if int(row["id"]) == account_id)
        self.assertEqual(finalized_export.get("totp_secret"), finalized.get("totp_secret"))
        self.assertEqual(finalized_export.get("access_token"), finalized.get("access_token"))
        self.assertNotIn("twofa_change_in_flight", finalized_export)
        self.assertNotIn("twofa_change_owner_hash", finalized_export)
        self.assertNotIn("twofa_change_purpose", finalized_export)
        self.assertIn(_TOKEN_AFTER, (self.root / "tokens.txt").read_text(encoding="utf-8"))

    def test_setup_owner_excludes_competing_rotation_and_only_owner_can_finish(self) -> None:
        email = "setup@example.invalid"
        account_id = _db.insert_account(
            email=email, access_token=_TOKEN_A, registration_password=_PASSWORD,
            totp_secret=None, twofa_status="pending",
        )
        initial = _db.get_account(account_id)
        snapshot_generation = initial.get("twofa_generation")
        setup = _db.claim_twofa_change(
            email=email, owner_id="setup-owner", expected_account_id=account_id,
            expected_totp_secret="", expected_generation=snapshot_generation,
            registration_password=_PASSWORD, purpose="setup",
        )
        self.assertIsNotNone(setup)
        competing = _db.claim_twofa_change(
            email=email, owner_id="rotation-owner", expected_account_id=account_id,
            expected_totp_secret="", expected_generation=snapshot_generation,
            registration_password=_PASSWORD,
        )
        self.assertIsNone(competing, "rotation acquired the account during setup")
        finish = {
            "expected_email": email, "expected_totp_secret": "",
            "expected_generation": setup["generation"],
            "totp_secret": _NEW_SECRET, "access_token": _TOKEN_A, "extra": {},
        }
        self.assertFalse(_db.finish_twofa_setup(account_id, owner_id="wrong-owner", **finish))
        self.assertFalse(_db.get_account(account_id).get("totp_secret"))
        self.assertTrue(_db.finish_twofa_setup(account_id, owner_id="setup-owner", **finish))
        self.assertEqual(_db.get_account(account_id).get("totp_secret"), _NEW_SECRET)
        stale = _db.claim_twofa_change(
            email=email, owner_id="stale-rotation", expected_account_id=account_id,
            expected_totp_secret="", expected_generation=snapshot_generation,
            registration_password=_PASSWORD,
        )
        self.assertIsNone(stale, "stale rotation reused a pre-setup snapshot")

    def test_stale_account_snapshot_cannot_erase_rotation_intent(self) -> None:
        snapshot_before_intent = _db._load_accounts()
        self.assertTrue(_begin(self.account_id))
        # This is the repository's bulk persistence boundary. The stale row is
        # captured before intent and deliberately saved after intent commits.
        with self.assertRaisesRegex(RuntimeError, "account snapshot changed concurrently"):
            _db._save_accounts(snapshot_before_intent)
        self.assertFalse(_claim(self.account_id, owner="other-owner"), "stale snapshot erased durable rotation intent")
        self.assertTrue(_save_rotation(self.account_id), "stale snapshot invalidated the real owner")
        self._assert_new_totp_and_stage("pending")
        self.assertTrue(_db.has_twofa_security_cleanup_claim(self.account_id))

    def test_stale_account_snapshot_cannot_remove_active_cleanup_claim(self) -> None:
        snapshot_before_rotation = _db._load_accounts()
        _seed(self.account_id)
        with self.assertRaisesRegex(RuntimeError, "account snapshot changed concurrently"):
            _db._save_accounts(snapshot_before_rotation)
        self._assert_new_totp_and_stage("pending")
        self.assertTrue(_db.has_twofa_security_cleanup_claim(self.account_id))
        self.assertTrue(_checkpoint(self.account_id, "passkeys_removed"), "stale snapshot invalidated cleanup owner")

    def test_stale_account_snapshot_cannot_regress_completed_cleanup(self) -> None:
        _seed(self.account_id)
        snapshot_pending = _db._load_accounts()
        _reach_logout(self.account_id)
        self.assertTrue(_complete(self.account_id))
        self.assertFalse(_db.has_twofa_security_cleanup_claim(self.account_id))
        # This write happens strictly after completion released its claim.
        with self.assertRaisesRegex(RuntimeError, "account snapshot changed concurrently"):
            _db._save_accounts(snapshot_pending)
        self._assert_new_totp_and_stage("complete")
        self.assertFalse(_db.has_twofa_security_cleanup_claim(self.account_id))
        self._assert_not_live_or_exported(_TOKEN_A)

    def test_stale_totp_setup_result_after_completion_cannot_replace_new_factor(self) -> None:
        _seed(self.account_id)
        _reach_logout(self.account_id)
        self.assertTrue(_complete(self.account_id))
        _db.update_account_totp_secret(
            self.account_id, {"ok": True, "status": "success", "totp_secret": _STALE_SECRET},
        )
        self._assert_new_totp_and_stage("complete")
        self.assertFalse(_db.has_twofa_security_cleanup_claim(self.account_id))

    def test_same_email_competing_processes_create_one_account_and_one_rotation(self) -> None:
        # Use a fresh email: both workers must read missing before either inserts.
        from core import db
        other_email = "new-account@example.invalid"
        self.assertIsNone(db.get_account_by_email(other_email))
        workers = [sandbox.LineWorker(sandbox.launch(_TEST_FILE, self.root, "--worker", "new-account", other_email)) for _ in range(2)]
        try:
            for worker in workers:
                self.assertEqual(worker.receive(), "missing")
            for worker in workers:
                worker.send("claim")
            claim_results = [json.loads(worker.receive()) for worker in workers]
            self.assertEqual(sum(bool(claimed) for claimed in claim_results), 1)
            for worker in workers:
                worker.send("rotate")
            results = [json.loads(worker.receive()) for worker in workers]
            for worker in workers:
                code, error = worker.finish()
                self.assertEqual(code, 0, error)
        finally:
            for worker in workers:
                worker.kill()
        rows = [row for row in db.list_accounts(archived="all") if row.get("email", "").casefold() == other_email.casefold()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(sum(bool(result["mutated"]) for result in results), 1)
        self.assertEqual(sum(bool(result["ok"]) for result in results), 1)


def _isolated_contract(method: str):
    def run(self):
        self._run_contract(method)

    run.__name__ = method
    run.__doc__ = getattr(_ConcurrentWriterContracts, method).__doc__
    return run


for _name in dir(_ConcurrentWriterContracts):
    if _name.startswith("test_"):
        setattr(TwofaConcurrentWritersTests, _name, _isolated_contract(_name))


def _worker(operation: str, argument: str) -> None:
    if operation == "crash-logout":
        account_id = int(argument)
        _seed(account_id)
        _reach_logout(account_id)
        print("submitted", flush=True)
        os._exit(73)
    if operation != "new-account":
        raise ValueError("unknown isolated worker")

    from core import browser_twofa_change
    from core.account_security import TwofaChangeInput

    real_lookup = _db.get_account_by_email
    real_claim = _db.claim_twofa_change
    mutated = []

    def synchronized_lookup(email):
        result = real_lookup(email)
        if result is not None:
            raise AssertionError("expected both workers to observe a missing account")
        print("missing", flush=True)
        if sys.stdin.readline().strip() != "claim":
            raise AssertionError("missing claim barrier")
        return result

    def synchronized_claim(**kwargs):
        claimed = real_claim(**kwargs)
        print(json.dumps(bool(claimed)), flush=True)
        if sys.stdin.readline().strip() != "rotate":
            raise AssertionError("missing rotation barrier")
        return claimed

    def rotate(_driver, item, **_kwargs):
        mutated.append(item.email)
        return {
            "ok": True, "remote_disabled": True, "email": item.email,
            "new_totp_secret": _NEW_SECRET, "access_token": _TOKEN_A,
        }

    def completed_cleanup(_driver, *, checkpoint, **_kwargs):
        facts = {"passkeys_removed": True, "logout_all_confirmed": False, "removed_count": 0}
        checkpoint("passkeys_removed", facts)
        checkpoint("logout_submitted", facts)
        checkpoint("complete", {**facts, "logout_all_confirmed": True})
        return {"status": "complete", **facts, "logout_all_confirmed": True}

    with (
        patch.object(browser_twofa_change.db, "get_account_by_email", side_effect=synchronized_lookup),
        patch.object(browser_twofa_change.db, "claim_twofa_change", side_effect=synchronized_claim),
        patch.object(browser_twofa_change, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
        patch.object(browser_twofa_change, "open_browser_profile", side_effect=_profile),
        patch.object(browser_twofa_change, "change_twofa_in_browser", side_effect=rotate),
        patch.object(browser_twofa_change.twofa_change_post_auth, "run_twofa_post_auth"),
        patch.object(browser_twofa_change.twofa_change_cleanup, "ensure_browser_identity", return_value=_TOKEN_A),
        patch.object(browser_twofa_change.security_cleanup, "run_twofa_security_cleanup", side_effect=completed_cleanup),
    ):
        result = browser_twofa_change.run_twofa_change(TwofaChangeInput(argument, _PASSWORD, _OLD_SECRET))
    if _violations:
        raise AssertionError(f"worker attempted forbidden access: {_violations}")
    print(json.dumps({"ok": bool(result.get("ok")), "mutated": bool(mutated)}), flush=True)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in {"--contract", "--worker"}:
        _db, _app_state_db, _violations = sandbox.bootstrap(_TEST_FILE)
        if sys.argv[1] == "--worker":
            _worker(sys.argv[2], sys.argv[3])
        else:
            suite = unittest.TestSuite([_ConcurrentWriterContracts(sys.argv[2])])
            result = unittest.TextTestRunner(verbosity=2).run(suite)
            sys.exit(0 if result.wasSuccessful() else 1)
    else:
        unittest.main()

"""Offline regression tests for TOTP intent, cleanup, and token recovery."""
from __future__ import annotations

import json
import socket
import sqlite3
import tempfile
import threading
import unittest
import uuid
from contextlib import ExitStack, closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import app_state_db, browser_twofa_change, db, twofa_change_cleanup
from core.account_security import TwofaChangeInput


class TwofaChangeRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.sqlite_path = self.root / "turb.sqlite3"
        self.owner_id = uuid.uuid4().hex
        for name, value in {
            "_DATA_DIR": self.root,
            "_LOG_DIR": self.root / "logs",
            "_DEFAULT_SQLITE_PATH": self.sqlite_path,
            "_ACCOUNTS_JSON": self.root / "accounts.json",
            "_OUTLOOK_JSON": self.root / "outlook.json",
            "_ACCOUNTS_TXT": self.root / "accounts.txt",
            "_TOKENS_TXT": self.root / "tokens.txt",
            "_VIEWER_HTML": self.root / "viewer.html",
            "_SQLITE_READY": False,
            "_SQLITE_READY_PATH": None,
        }.items():
            self.stack.enter_context(patch.object(db, name, value))
        self.stack.enter_context(patch.object(app_state_db, "APP_STATE_DB_PATH", self.sqlite_path))
        self.stack.enter_context(patch.object(db, "_schedule_static_viewer_refresh"))
        self.network = self.stack.enter_context(
            patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network"))
        )
        self.addCleanup(self.network.assert_not_called)
        self.item = TwofaChangeInput("owner@example.invalid", "test-password", "OLDTOTP")
        self.rotation_snapshot_secret = self.item.current_totp_secret
        self.account_id = db.insert_account(
            email=self.item.email, access_token="old-token", registration_password=self.item.password,
            totp_secret=self.item.current_totp_secret, twofa_status="active",
        )
        self.profile = SimpleNamespace(provider="test", driver=Mock(), close=Mock(), cleanup=Mock())
        self.stack.enter_context(patch.object(
            browser_twofa_change, "preferred_account_proxy", return_value=nullcontext((None, "direct")),
        ))
        self.open_profile = self.stack.enter_context(patch.object(
            browser_twofa_change, "open_browser_profile", return_value=self.profile,
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change.twofa_change_post_auth, "run_twofa_post_auth",
        ))
        self.ensure_identity = self.stack.enter_context(patch.object(
            twofa_change_cleanup, "ensure_browser_identity", return_value="fresh-session-token",
        ))
        self.cleanup_runner = self.stack.enter_context(patch.object(
            browser_twofa_change.security_cleanup, "run_twofa_security_cleanup", side_effect=self._cleanup,
        ))

    def _claim_change(self, *, owner_id=None, resume_after_remote_disable=False):
        account = db.get_account(self.account_id)
        self.rotation_owner_id = owner_id or uuid.uuid4().hex
        self.rotation_snapshot_secret = str(account.get("totp_secret") or "")
        self.rotation_generation = db.begin_twofa_change(
            self.account_id,
            owner_id=self.rotation_owner_id,
            expected_email=account["email"],
            expected_totp_secret=self.rotation_snapshot_secret,
            expected_generation=account.get("twofa_generation"),
            registration_password=account.get("registration_password", ""),
            resume_after_remote_disable=resume_after_remote_disable,
        )
        return self.rotation_generation

    def _rotation_fence(self):
        return {
            "rotation_owner_id": self.rotation_owner_id,
            "expected_email": self.item.email,
            "expected_totp_secret": self.rotation_snapshot_secret,
            "expected_generation": self.rotation_generation,
        }

    def _cleanup_fence(self):
        return {
            "expected_email": self.item.email,
            "expected_totp_secret": "NEWTOTP",
            "expected_generation": self.rotation_generation,
        }

    def _start_cleanup(self, *, saved=True, already_started=False):
        if not already_started:
            self.assertIsInstance(self._claim_change(), str)
        self.assertTrue(db.update_account_2fa(
            self.account_id, status="active", totp_secret="NEWTOTP",
            security_cleanup={"status": "pending", "access_token_saved": saved},
            claim_owner_id=self.owner_id, access_token="old-token" if saved else None,
            **self._rotation_fence(),
        ))

    def _checkpoint(self, status, *, removed_count=0, passkeys_removed=False):
        self.assertTrue(db.update_twofa_security_cleanup(
            self.account_id, status=status, claim_owner_id=self.owner_id,
            passkeys_removed=passkeys_removed, removed_count=removed_count,
            **self._cleanup_fence(),
        ))

    def _reach_logout_submitted(self, removed_count):
        for count in range(removed_count):
            self._checkpoint("passkey_submitted", removed_count=count)
            self._checkpoint("pending", removed_count=count + 1)
        self._checkpoint("passkeys_removed", removed_count=removed_count, passkeys_removed=True)
        self._checkpoint("logout_submitted", removed_count=removed_count, passkeys_removed=True)

    def _complete_cleanup(self, removed_count, *, expected_access_token="old-token"):
        return db.complete_twofa_security_cleanup(
            self.account_id, expected_access_token=expected_access_token, removed_count=removed_count,
            claim_owner_id=self.owner_id, **self._cleanup_fence(),
        )

    @staticmethod
    def _cleanup(_driver, **kwargs):
        checkpoint = kwargs["checkpoint"]
        facts = {"passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 0}
        if kwargs["resume_stage"] == "pending":
            checkpoint("passkey_submitted", facts)
            facts = {**facts, "removed_count": 1}
            checkpoint("pending", facts)
            facts = {**facts, "passkeys_removed": True}
            checkpoint("passkeys_removed", facts)
        else:
            facts = {**facts, "passkeys_removed": True}
        checkpoint("logout_submitted", facts)
        facts = {**facts, "logout_all_confirmed": True}
        checkpoint("complete", facts)
        return {"status": "complete", **facts, "error": None, "retryable": False}

    def _rotate(self, *_args, **_kwargs):
        self.assertIs(db.get_account(self.account_id).get("twofa_change_in_flight"), True)
        return {
            "ok": True, "remote_disabled": True, "new_totp_secret": "NEWTOTP",
            "access_token": "fresh-token", "email": self.item.email,
        }

    def test_failed_new_totp_save_keeps_intent_and_blocks_new_batch(self):
        with (
            patch.object(browser_twofa_change, "change_twofa_in_browser", side_effect=self._rotate) as rotate,
            patch.object(db, "update_account_2fa", side_effect=RuntimeError("cannot save NEWTOTP")),
        ):
            first = browser_twofa_change.run_twofa_change(self.item)
            second = browser_twofa_change.run_twofa_change(self.item)
        self.assertFalse(first["ok"])
        self.assertFalse(first["retryable"])
        self.assertFalse(second["ok"])
        self.assertFalse(second["retryable"])
        self.assertEqual(rotate.call_count, 1)
        self.assertEqual(self.open_profile.call_count, 1)
        row = db.get_account(self.account_id)
        self.assertIs(row["twofa_change_in_flight"], True)
        self.assertEqual(row["totp_secret"], "OLDTOTP")
        self.assertNotIn("NEWTOTP", json.dumps(second))

    def test_process_crash_after_remote_call_leaves_blocking_intent(self):
        def crash(*_args, **_kwargs):
            self.assertIs(db.get_account(self.account_id)["twofa_change_in_flight"], True)
            raise SystemExit("simulated crash")

        with patch.object(browser_twofa_change, "change_twofa_in_browser", side_effect=crash) as rotate:
            with self.assertRaises(SystemExit):
                browser_twofa_change.run_twofa_change(self.item)
            second = browser_twofa_change.run_twofa_change(self.item)
        self.assertFalse(second["ok"])
        self.assertFalse(second["retryable"])
        rotate.assert_called_once()

    def test_uncertain_remote_failure_is_not_resumed_or_retried(self):
        with patch.object(browser_twofa_change, "change_twofa_in_browser", return_value={
            "ok": False, "remote_disabled": True, "error": "activation transport failed",
        }) as rotate:
            first = browser_twofa_change.run_twofa_change(self.item)
            second = browser_twofa_change.run_twofa_change(self.item)
        self.assertFalse(first["retryable"])
        self.assertFalse(second["retryable"])
        rotate.assert_called_once()
        row = db.get_account(self.account_id)
        self.assertIs(row["twofa_change_in_flight"], True)
        self.assertEqual(row["totp_secret"], "OLDTOTP")

    def _assert_submitted_cleanup_failure_is_not_retried(self, stage):
        def submit_then_fail(_driver, *, checkpoint, **_kwargs):
            facts = {"passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 0}
            if stage == "logout_submitted":
                facts["passkeys_removed"] = True
                checkpoint("passkeys_removed", facts)
            checkpoint(stage, facts)
            raise RuntimeError("synthetic confirmation lost")

        self.cleanup_runner.side_effect = submit_then_fail
        with patch.object(browser_twofa_change, "change_twofa_in_browser", side_effect=self._rotate) as rotate:
            first = browser_twofa_change.run_twofa_change(self.item)
            second = browser_twofa_change.run_twofa_change(self.item)
        self.assertFalse(first["ok"])
        self.assertFalse(first["retryable"])
        self.assertEqual(first["security_cleanup"]["status"], "uncertain")
        self.assertFalse(second["ok"])
        self.assertFalse(second["retryable"])
        self.assertEqual(second["security_cleanup"]["status"], "uncertain")
        rotate.assert_called_once()
        self.open_profile.assert_called_once()
        self.ensure_identity.assert_called_once()
        self.cleanup_runner.assert_called_once()
        row = db.get_account(self.account_id)
        self.assertEqual(row["twofa_security_cleanup"]["status"], "uncertain")
        self.assertTrue(db.has_twofa_security_cleanup_claim(self.account_id))
        if stage == "logout_submitted":
            self.assertEqual(row["access_token"], "")
            self.assertTrue(row["token_expired"])
        else:
            self.assertEqual(row["access_token"], "fresh-session-token")
            self.assertFalse(row["token_expired"])

    def test_uncertain_passkey_submission_is_not_retried(self):
        self._assert_submitted_cleanup_failure_is_not_retried("passkey_submitted")

    def test_uncertain_logout_submission_is_not_retried(self):
        self._assert_submitted_cleanup_failure_is_not_retried("logout_submitted")

    def test_only_one_process_can_claim_existing_account(self):
        generation = self._claim_change(owner_id="first-owner")
        self.assertIsInstance(generation, str)
        self.assertIsNone(self._claim_change(owner_id="second-owner"))
        self.assertIs(db.get_account_by_email(self.item.email.upper())["twofa_change_in_flight"], True)

    def test_proven_pre_mutation_failure_releases_intent_without_changing_factor(self):
        with patch.object(browser_twofa_change, "change_twofa_in_browser", return_value={
            "ok": False, "remote_disabled": False, "remote_change_not_started": True,
            "retryable": False, "error": "email verification required",
        }) as rotate:
            result = browser_twofa_change.run_twofa_change(self.item)
        self.assertFalse(result["ok"])
        rotate.assert_called_once()
        row = db.get_account(self.account_id)
        self.assertNotIn("twofa_change_in_flight", row)
        self.assertEqual(row["totp_secret"], "OLDTOTP")
        self.assertEqual(row["twofa_status"], "active")
        self.assertIsInstance(self._claim_change(), str)

    def test_failed_pre_mutation_release_keeps_intent_and_blocks_fresh_batch(self):
        with (
            patch.object(browser_twofa_change, "change_twofa_in_browser", return_value={
                "ok": False, "remote_disabled": False, "remote_change_not_started": True,
                "error": "login failed",
            }) as rotate,
            patch.object(db, "release_twofa_change", return_value=False),
        ):
            first = browser_twofa_change.run_twofa_change(self.item)
            second = browser_twofa_change.run_twofa_change(self.item)
        self.assertFalse(first["retryable"])
        self.assertFalse(second["retryable"])
        self.assertIs(db.get_account(self.account_id)["twofa_change_in_flight"], True)
        rotate.assert_called_once()

    def test_unproven_remote_disabled_failure_cannot_resume(self):
        with closing(sqlite3.connect(self.sqlite_path)) as conn, conn:
            row = json.loads(conn.execute(
                "SELECT payload FROM accounts WHERE id=?", (self.account_id,),
            ).fetchone()[0])
            row.update({
                "twofa_status": "failed", "totp_secret": None,
                "twofa_error": "remote 2FA disabled; replacement failed: activation timed out",
            })
            conn.execute("UPDATE accounts SET payload=? WHERE id=?", (json.dumps(row), self.account_id))
        with patch.object(browser_twofa_change, "change_twofa_in_browser") as rotate:
            result = browser_twofa_change.run_twofa_change(self.item)
        self.assertFalse(result["retryable"])
        rotate.assert_not_called()

    def test_row_mutation_serializes_independent_sqlite_writer(self):
        mutator_entered = threading.Event()
        writer_started = threading.Event()
        writer_committed = threading.Event()
        release_mutator = threading.Event()
        failures = []

        def mutate(row):
            mutator_entered.set()
            if not release_mutator.wait(5):
                raise AssertionError("mutator was not released")
            row["note"] = "mutation preserved"

        def account_worker():
            try:
                with db._LOCK:
                    db._mutate_account_row(acc_id=self.account_id, mutator=mutate)
            except Exception as exc:  # noqa: BLE001 - surface thread failures in the test thread.
                failures.append(exc)

        def independent_writer():
            try:
                with closing(sqlite3.connect(self.sqlite_path, timeout=5)) as conn:
                    writer_started.set()
                    conn.execute("BEGIN IMMEDIATE")
                    row = json.loads(conn.execute(
                        "SELECT payload FROM accounts WHERE id=?", (self.account_id,),
                    ).fetchone()[0])
                    row["twofa_change_in_flight"] = True
                    conn.execute("UPDATE accounts SET payload=? WHERE id=?", (json.dumps(row), self.account_id))
                    conn.commit()
                    writer_committed.set()
            except Exception as exc:  # noqa: BLE001 - surface thread failures in the test thread.
                failures.append(exc)

        account_thread = threading.Thread(target=account_worker)
        writer_thread = threading.Thread(target=independent_writer)
        account_thread.start()
        try:
            self.assertTrue(mutator_entered.wait(5))
            writer_thread.start()
            self.assertTrue(writer_started.wait(5))
            self.assertFalse(writer_committed.wait(0.2), "independent writer bypassed the transaction")
        finally:
            release_mutator.set()
            account_thread.join(5)
            if writer_thread.ident is not None:
                writer_thread.join(5)
        self.assertFalse(account_thread.is_alive())
        self.assertFalse(writer_thread.is_alive())
        self.assertEqual(failures, [])
        self.assertTrue(writer_committed.is_set())
        row = db.get_account(self.account_id)
        self.assertEqual(row["note"], "mutation preserved")
        self.assertIs(row["twofa_change_in_flight"], True)

    def test_row_mutator_false_and_exception_roll_back_and_release_write_lock(self):
        def decline(row):
            row["note"] = "must not persist"
            return False

        def fail(row):
            row["note"] = "must not persist"
            raise ValueError("test mutator failure")

        with db._LOCK:
            self.assertFalse(db._mutate_account_row(acc_id=self.account_id, mutator=decline))
            with self.assertRaisesRegex(ValueError, "test mutator failure"):
                db._mutate_account_row(acc_id=self.account_id, mutator=fail)
        self.assertNotEqual(db.get_account(self.account_id).get("note"), "must not persist")
        with closing(sqlite3.connect(self.sqlite_path, timeout=1)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()

    def test_claim_rechecks_remote_disabled_resume_state(self):
        self.assertIsNone(self._claim_change(resume_after_remote_disable=True))
        generation = self._claim_change()
        self.assertIsInstance(generation, str)
        self.assertTrue(db.update_account_2fa(
            self.account_id, status="failed", totp_secret=None,
            error="remote 2FA disabled; replacement failed: safe failure",
            activation_not_submitted=True, **self._rotation_fence(),
        ))
        self.assertIsNone(self._claim_change())
        self.assertIsInstance(self._claim_change(resume_after_remote_disable=True), str)

    def test_malformed_cleanup_fails_closed_for_rotation_and_export(self):
        db.save_personal_info_change_batch("old-batch", "password", [
            {"account_id": self.account_id, "change_status": "success"},
        ])
        with closing(sqlite3.connect(self.sqlite_path)) as conn, conn:
            payload = json.loads(conn.execute(
                "SELECT payload FROM accounts WHERE id=?", (self.account_id,),
            ).fetchone()[0])
            payload["twofa_security_cleanup"] = None
            conn.execute("UPDATE accounts SET payload=? WHERE id=?", (json.dumps(payload), self.account_id))
        with patch.object(browser_twofa_change, "change_twofa_in_browser") as rotate:
            result = browser_twofa_change.run_twofa_change(self.item)
        self.assertFalse(result["retryable"])
        rotate.assert_not_called()
        self.assertIsNone(self._claim_change())
        self.assertEqual(db.get_personal_info_change_export_rows("old-batch"), [])

    def test_marker_write_failure_stops_before_remote_change(self):
        with (
            patch.object(db, "claim_twofa_change", side_effect=sqlite3.OperationalError("disk error")),
            patch.object(browser_twofa_change, "change_twofa_in_browser") as rotate,
        ):
            result = browser_twofa_change.run_twofa_change(self.item)
        self.assertFalse(result["ok"])
        rotate.assert_not_called()
        self.assertNotIn("twofa_change_in_flight", db.get_account(self.account_id))

    def test_existing_durable_remote_disabled_failure_can_resume_enrollment(self):
        self.assertIsInstance(self._claim_change(), str)
        self.assertTrue(db.update_account_2fa(
            self.account_id, status="failed", totp_secret=None,
            error="remote 2FA disabled; replacement failed: confirmed failure",
            activation_not_submitted=True, **self._rotation_fence(),
        ))
        with patch.object(browser_twofa_change, "change_twofa_in_browser", side_effect=self._rotate) as rotate:
            result = browser_twofa_change.run_twofa_change(self.item)
        self.assertTrue(rotate.call_args.kwargs["resume_after_remote_disable"])
        self.assertTrue(result["ok"])
        row = db.get_account(self.account_id)
        self.assertNotIn("twofa_change_in_flight", row)
        self.assertEqual(row["totp_secret"], "NEWTOTP")
        self.assertEqual(row["twofa_security_cleanup"]["status"], "complete")

    def test_missing_rotation_token_defers_logout_and_recovers_without_rotation(self):
        def rotate_without_token(*args, **kwargs):
            result = self._rotate(*args, **kwargs)
            result.pop("access_token")
            return result

        with patch.object(
            browser_twofa_change, "change_twofa_in_browser", side_effect=rotate_without_token,
        ) as rotate:
            first = browser_twofa_change.run_twofa_change(self.item)
        self.assertFalse(first["ok"])
        self.assertFalse(first["access_token_saved"])
        self.assertTrue(first["retryable"])
        self.cleanup_runner.assert_not_called()
        self.ensure_identity.assert_not_called()
        row = db.get_account(self.account_id)
        self.assertEqual(row["totp_secret"], "NEWTOTP")
        self.assertEqual(row["access_token"], "old-token")
        self.assertEqual(row["twofa_security_cleanup"]["status"], "pending")
        self.assertIs(row["twofa_security_cleanup"]["access_token_saved"], False)
        self.assertFalse(db.has_twofa_security_cleanup_claim(self.account_id))

        with patch.object(browser_twofa_change, "change_twofa_in_browser") as rotate_again:
            second = browser_twofa_change.run_twofa_change(self.item)
        rotate.assert_called_once()
        rotate_again.assert_not_called()
        self.assertTrue(second["ok"])
        self.assertTrue(second["access_token_saved"])
        self.assertEqual(self.ensure_identity.call_args.kwargs["totp_secret"], "NEWTOTP")
        row = db.get_account(self.account_id)
        self.assertEqual(row["twofa_security_cleanup"]["status"], "complete")
        self.assertEqual(row["access_token"], "")
        self.assertTrue(row["token_expired"])

    def test_retry_token_save_failure_preserves_unsaved_fact_and_allows_another_retry(self):
        self._start_cleanup(saved=False)
        self.assertTrue(db.release_twofa_security_cleanup_claim(
            self.account_id, owner_id=self.owner_id, **self._cleanup_fence(),
        ))
        with (
            patch.object(db, "save_twofa_cleanup_access_token", return_value=False),
            patch.object(browser_twofa_change, "change_twofa_in_browser") as rotate,
        ):
            first = browser_twofa_change.run_twofa_change(self.item)
        self.assertFalse(first["ok"])
        self.assertFalse(first["access_token_saved"])
        self.assertTrue(first["retryable"])
        self.cleanup_runner.assert_not_called()
        rotate.assert_not_called()
        self.assertFalse(db.get_account(self.account_id)["twofa_security_cleanup"]["access_token_saved"])
        second = browser_twofa_change.run_twofa_change(self.item)
        self.assertTrue(second["ok"])
        self.assertTrue(second["access_token_saved"])

    def test_completed_logout_with_unsaved_token_fails_closed_without_new_session(self):
        self._start_cleanup(saved=False)
        self._reach_logout_submitted(2)
        self.assertFalse(self._complete_cleanup(2))
        # Simulate a corrupted externally written state; normal finalization rejects it.
        with closing(sqlite3.connect(self.sqlite_path)) as conn, conn:
            payload = json.loads(conn.execute(
                "SELECT payload FROM accounts WHERE id=?", (self.account_id,),
            ).fetchone()[0])
            payload["twofa_security_cleanup"].update(status="complete", logout_all_confirmed=True)
            conn.execute("UPDATE accounts SET payload=? WHERE id=?", (json.dumps(payload), self.account_id))
        with patch.object(browser_twofa_change, "change_twofa_in_browser") as rotate:
            result = browser_twofa_change.run_twofa_change(self.item)
        rotate.assert_not_called()
        self.open_profile.assert_not_called()
        self.ensure_identity.assert_not_called()
        self.cleanup_runner.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertFalse(result["retryable"])
        self.assertFalse(result["access_token_saved"])
        self.assertTrue(result["security_cleanup"]["logout_all_confirmed"])
        row = db.get_account(self.account_id)
        self.assertEqual(row["access_token"], "")
        self.assertTrue(row["token_expired"])
        self.assertFalse(row["twofa_security_cleanup"]["access_token_saved"])
        self.assertEqual(row["twofa_security_cleanup"]["removed_count"], 2)
        self.assertFalse(db.save_twofa_cleanup_access_token(
            self.account_id, access_token="new-token", claim_owner_id=self.owner_id,
            expected_access_token="", **self._cleanup_fence(),
        ))

    def test_failed_finalization_leaves_logout_submitted_and_blocks_rotation(self):
        with (
            patch.object(browser_twofa_change, "change_twofa_in_browser", side_effect=self._rotate) as rotate,
            patch.object(db, "complete_twofa_security_cleanup", return_value=False),
        ):
            first = browser_twofa_change.run_twofa_change(self.item)
            second = browser_twofa_change.run_twofa_change(self.item)
        self.assertFalse(first["ok"])
        self.assertFalse(first["retryable"])
        self.assertEqual(first["security_cleanup"]["status"], "uncertain")
        self.assertFalse(second["retryable"])
        rotate.assert_called_once()
        row = db.get_account(self.account_id)
        self.assertEqual(row["twofa_security_cleanup"]["status"], "logout_submitted")
        self.assertEqual(row["access_token"], "")
        self.assertTrue(row["token_expired"])
        self.assertIsNone(row["token_expires_at"])
        self.assertTrue(db.has_twofa_security_cleanup_claim(self.account_id))

    def test_finalization_exception_keeps_logout_submitted_and_does_not_report_success(self):
        with (
            patch.object(browser_twofa_change, "change_twofa_in_browser", side_effect=self._rotate),
            patch.object(db, "complete_twofa_security_cleanup", side_effect=sqlite3.OperationalError("write failed")),
        ):
            result = browser_twofa_change.run_twofa_change(self.item)
        self.assertFalse(result["ok"])
        self.assertFalse(result["retryable"])
        self.assertEqual(result["security_cleanup"]["status"], "uncertain")
        row = db.get_account(self.account_id)
        self.assertEqual(row["twofa_security_cleanup"]["status"], "logout_submitted")
        self.assertEqual(row["access_token"], "")
        self.assertTrue(row["token_expired"])
        self.assertIsNone(row["token_expires_at"])
        self.assertTrue(db.has_twofa_security_cleanup_claim(self.account_id))

    def test_finalization_commits_completion_with_token_already_quarantined(self):
        self._start_cleanup()
        self._reach_logout_submitted(2)
        submitted = db.get_account(self.account_id)
        self.assertEqual(submitted["twofa_security_cleanup"]["status"], "logout_submitted")
        self.assertEqual(submitted["access_token"], "")
        self.assertTrue(submitted["token_expired"])
        with closing(sqlite3.connect(self.sqlite_path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE account_audit (payload TEXT NOT NULL);
                CREATE TRIGGER audit_complete AFTER UPDATE ON accounts
                BEGIN INSERT INTO account_audit(payload) VALUES (NEW.payload); END;
            """)
        self.assertTrue(self._complete_cleanup(2))
        with closing(sqlite3.connect(self.sqlite_path)) as conn:
            changes = conn.execute("SELECT payload FROM account_audit").fetchall()
        self.assertEqual(len(changes), 1)
        row = json.loads(changes[0][0])
        self.assertEqual(row["twofa_security_cleanup"]["status"], "complete")
        self.assertEqual(row["access_token"], "")
        self.assertTrue(row["token_expired"])
        exported = json.loads((self.root / "accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(exported[0]["access_token"], "")
        self.assertNotIn("old-token", (self.root / "tokens.txt").read_text(encoding="utf-8"))

    def test_finalization_rollback_preserves_quarantine_and_blocks_token_writes(self):
        snapshot = db.get_account_token_snapshot(self.account_id, expected_email=self.item.email)
        self.assertIsNotNone(snapshot)
        self._start_cleanup()
        self._reach_logout_submitted(1)
        before = db.get_account(self.account_id)
        self.assertEqual(before["access_token"], "")
        self.assertTrue(before["token_expired"])
        with closing(sqlite3.connect(self.sqlite_path)) as conn, conn:
            conn.executescript("""
                CREATE TRIGGER reject_finalization BEFORE UPDATE ON accounts
                BEGIN SELECT RAISE(ABORT, 'disk failure'); END;
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self._complete_cleanup(1)
        self.assertEqual(db.get_account(self.account_id), before)
        self.assertTrue(db.has_twofa_security_cleanup_claim(self.account_id))
        with closing(sqlite3.connect(self.sqlite_path)) as conn, conn:
            conn.execute("DROP TRIGGER reject_finalization")
        for generation in (snapshot["token_generation"], before["token_generation"]):
            with self.subTest(token_generation=generation):
                self.assertFalse(db.update_account_access_token(
                    self.account_id, access_token="newer-token", expected_email=self.item.email,
                    expected_token_generation=generation,
                ))
                self.assertEqual(db.get_account(self.account_id), before)
        self.assertTrue(self._complete_cleanup(1))
        row = db.get_account(self.account_id)
        self.assertEqual(row["access_token"], "")
        self.assertTrue(row["token_expired"])
        self.assertEqual(row["twofa_security_cleanup"]["status"], "complete")
        self.assertFalse(db.has_twofa_security_cleanup_claim(self.account_id))

    def test_cleanup_only_retry_after_busy_and_completion_never_rotates(self):
        self._start_cleanup()
        key = self.item.email.casefold()
        with browser_twofa_change._TWOFA_CHANGE_LOCKS_GUARD:
            browser_twofa_change._TWOFA_CHANGE_ACTIVE.add(key)
        try:
            busy = browser_twofa_change.run_twofa_change(self.item, cleanup_only=True)
        finally:
            with browser_twofa_change._TWOFA_CHANGE_LOCKS_GUARD:
                browser_twofa_change._TWOFA_CHANGE_ACTIVE.discard(key)
        self.assertTrue(busy["busy"])
        self.assertTrue(busy["retryable"])
        self._reach_logout_submitted(1)
        self.assertTrue(self._complete_cleanup(1))
        with (
            patch.object(browser_twofa_change, "change_twofa_in_browser") as rotate,
            patch.object(browser_twofa_change, "prepare_rotating_proxy_lanes"),
        ):
            result = browser_twofa_change.run_twofa_change_batch(
                [self.item], cleanup_only_indexes={0},
            )[0]
        self.assertTrue(result["ok"])
        self.assertTrue(result["access_token_saved"])
        self.assertEqual(result["security_cleanup"]["status"], "complete")
        rotate.assert_not_called()
        self.open_profile.assert_not_called()

    def test_cleanup_only_retry_with_missing_state_fails_closed(self):
        def remove_saved_factor(row):
            row["totp_secret"] = None
            row["twofa_status"] = "failed"
            row["twofa_security_cleanup"] = {
                "status": "pending", "passkeys_removed": False,
                "logout_all_confirmed": False, "removed_count": 0,
                "access_token_saved": True,
            }
            return True

        self.assertTrue(db._mutate_account_row(acc_id=self.account_id, mutator=remove_saved_factor))
        with patch.object(browser_twofa_change, "change_twofa_in_browser") as rotate:
            result = browser_twofa_change.run_twofa_change(self.item, cleanup_only=True)
        self.assertFalse(result["ok"])
        self.assertFalse(result["retryable"])
        self.assertFalse(result["persisted"])
        self.assertFalse(result["twofa_updated"])
        rotate.assert_not_called()
        self.open_profile.assert_not_called()

    def test_historical_batch_cannot_export_current_unfinished_account(self):
        db.save_personal_info_change_batch("old-batch", "password", [
            {"account_id": self.account_id, "email": self.item.email, "change_status": "success"},
        ])
        self.assertEqual(len(db.get_personal_info_change_export_rows("old-batch")), 1)
        self.assertIsInstance(self._claim_change(), str)
        self.assertEqual(db.get_personal_info_change_export_rows("old-batch"), [])
        self._start_cleanup(already_started=True)
        for stage, count, removed in (
            ("pending", 0, False), ("passkey_submitted", 0, False),
            ("pending", 1, False), ("passkeys_removed", 1, True),
            ("logout_submitted", 1, True), ("uncertain", 1, True),
        ):
            with self.subTest(stage=stage):
                self._checkpoint(stage, removed_count=count, passkeys_removed=removed)
                self.assertEqual(db.get_personal_info_change_export_rows("old-batch"), [])


if __name__ == "__main__":
    unittest.main()

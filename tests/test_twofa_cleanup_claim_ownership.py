"""Durable SQLite ownership and transaction contracts in guarded child processes."""
from __future__ import annotations

import inspect
import json
import os
import queue
import socket
import sqlite3
import subprocess
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from tests.test_twofa_cleanup_claim_durable import (
    _EMAIL,
    _NEW_SECRET,
    _NEW_TOKEN,
    _OLD_TOKEN,
    _OTHER_EMAIL,
    _WORKER_TIMEOUT,
    TwofaCleanupClaimDurableTests,
    _database_rejections,
    _DurableClaimContracts,
    _isolated_contract,
    _network_attempts,
    _start_child,
    app_state_db,
    db,
)


class _DurableClaimOwnershipContracts(_DurableClaimContracts):
    """Executed by the harness only after its isolation guards are active."""

    @contextmanager
    def _deny_commits(self, *, allow: int = 0):
        guarded_connect = sqlite3.connect
        commits = 0

        def authorize(operation, arg, *_rest):
            nonlocal commits
            if operation == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
                commits += 1
                if commits > allow:
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def connect_with_denied_commit(*args, **kwargs):
            connection = guarded_connect(*args, **kwargs)
            connection.set_authorizer(authorize)
            return connection

        with patch.object(sqlite3, "connect", side_effect=connect_with_denied_commit):
            yield

    def _move_to_logout(self, *, owner: str = "owner", count: int = 0) -> None:
        for previous in range(count):
            self.assertTrue(self._checkpoint("passkey_submitted", owner=owner, count=previous))
            self.assertTrue(self._checkpoint("pending", owner=owner, count=previous + 1))
        self.assertTrue(self._checkpoint("passkeys_removed", owner=owner, count=count, removed=True))
        self.assertTrue(self._checkpoint("logout_submitted", owner=owner, count=count, removed=True))

    def _begin_fresh_rotation(self, account_id: int) -> dict:
        account = db.get_account(account_id)
        owner = "fresh-rotation-owner"
        generation = db.begin_twofa_change(
            account_id, owner_id=owner, expected_email=account["email"],
            expected_totp_secret=account["totp_secret"], expected_generation=account.get("twofa_generation"),
            registration_password=account["registration_password"],
        )
        self.assertIsInstance(generation, str)
        return {
            "rotation_owner_id": owner, "expected_email": account["email"],
            "expected_totp_secret": account["totp_secret"], "expected_generation": generation,
        }

    def test_sqlite_environment_and_network_guards_precede_project_imports(self):
        from config import env_loader

        self.assertEqual(app_state_db.APP_STATE_DB_PATH.resolve(), self.sqlite_path)
        self.assertEqual(db._active_sqlite_path().resolve(), self.sqlite_path)
        self.assertEqual(Path(os.environ["TURB_ENV_FILE"]).resolve(), self.root / "empty.env")
        self.assertEqual(env_loader.env_path().resolve(), self.root / "empty.env")
        with self.assertRaisesRegex(AssertionError, "outside the isolated"):
            sqlite3.connect(self.root.parent / "must-not-open.sqlite3")
        self.assertEqual(_database_rejections.pop(), "outside isolated database")
        with self.assertRaisesRegex(AssertionError, "network access"):
            socket.create_connection(("example.invalid", 443))
        self.assertTrue(_network_attempts.pop())
        with self.assertRaisesRegex(AssertionError, "network access"):
            from curl_cffi import Curl
            Curl().perform()
        self.assertTrue(_network_attempts.pop())
        self.assertEqual(db.get_account(self.account_id)["email"], _EMAIL)

    def test_competing_processes_claim_one_account_only_once(self):
        workers = [_start_child(self.root, "--claim", str(self.account_id), owner) for owner in ("one", "two")]
        try:
            ready_lines: queue.Queue = queue.Queue()
            for worker in workers:
                threading.Thread(target=lambda process=worker: ready_lines.put(process.stdout.readline()), daemon=True).start()
            for _worker in workers:
                try:
                    line = ready_lines.get(timeout=_WORKER_TIMEOUT)
                except queue.Empty:
                    self.fail("worker did not reach the claim barrier")
                self.assertEqual(line.strip(), "ready", "worker exited before the claim barrier")
            for worker in workers:
                worker.stdin.write("go\n")
                worker.stdin.flush()
            results = []
            for worker in workers:
                out, err = worker.communicate(timeout=_WORKER_TIMEOUT)
                self.assertEqual(worker.returncode, 0, err)
                results.append(json.loads(out))
        finally:
            for worker in workers:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate()
        self.assertEqual(sum(result is not None for result in results), 1)
        winner = next(result for result in results if result is not None)
        self.assertIn(winner, {"one", "two"})
        self.assertTrue(db.has_twofa_security_cleanup_claim(self.account_id))
        self.assertFalse(self._release_claim(owner="two" if winner == "one" else "one"))
        self.assertTrue(self._release_claim(owner=winner))

    def test_different_accounts_can_be_claimed_independently(self):
        other_id = self._insert_account(_OTHER_EMAIL)
        self._generations[other_id] = self._seed_pending(other_id)
        self._claim(owner="first")
        worker = _start_child(self.root, "--claim", str(other_id), "second")
        try:
            out, err = worker.communicate(input="go\n", timeout=_WORKER_TIMEOUT)
        except subprocess.TimeoutExpired:
            worker.kill()
            worker.communicate()
            self.fail("independent-account worker timed out")
        self.assertEqual(worker.returncode, 0, err)
        ready, claimed = out.splitlines()
        self.assertEqual(ready, "ready")
        self.assertEqual(json.loads(claimed), "second")
        self.assertTrue(db.has_twofa_security_cleanup_claim(self.account_id))
        self.assertTrue(db.has_twofa_security_cleanup_claim(other_id))
        self.assertTrue(self._release_claim(owner="first"))
        self.assertTrue(db.has_twofa_security_cleanup_claim(other_id))

    def test_wrong_and_stale_owners_cannot_checkpoint_save_release_or_complete(self):
        self._claim(owner="stale")
        self.assertTrue(self._release_claim(owner="stale"))
        self._claim(owner="current")
        before = self._state()
        for owner in ("wrong", "stale", ""):
            with self.subTest(owner=owner):
                self.assertFalse(self._checkpoint("passkeys_removed", owner=owner, removed=True))
                self.assertFalse(self._save_token(owner=owner))
                self.assertFalse(self._release_claim(owner=owner))
                self.assertEqual(self._state(), before)
        self._move_to_logout(owner="current")
        before = self._state()
        for owner in ("wrong", "stale", ""):
            with self.subTest(completion_owner=owner):
                self.assertFalse(self._complete(owner=owner))
                self.assertEqual(self._state(), before)

    def test_omitted_owner_cannot_checkpoint_while_claimed(self):
        self._claim()
        before = self._state()
        with self.assertRaises(TypeError):
            db.update_twofa_security_cleanup(
                self.account_id, status="passkeys_removed", passkeys_removed=True, **self._cleanup_fence(),
            )
        self.assertFalse(self._checkpoint("passkeys_removed", owner="", removed=True))
        self.assertEqual(self._state(), before)

    def test_omitted_owner_cannot_save_token_while_claimed(self):
        self._claim()
        before = self._state()
        with self.assertRaises(TypeError):
            db.save_twofa_cleanup_access_token(
                self.account_id, access_token=_NEW_TOKEN, expected_access_token=_OLD_TOKEN,
                **self._cleanup_fence(),
            )
        self.assertFalse(self._save_token(owner=""))
        self.assertEqual(self._state(), before)

    def test_omitted_owner_cannot_complete_while_claimed(self):
        self._claim()
        self._move_to_logout()
        before = self._state()
        with self.assertRaises(TypeError):
            db.complete_twofa_security_cleanup(
                self.account_id, expected_access_token=_OLD_TOKEN, removed_count=0, **self._cleanup_fence(),
            )
        self.assertFalse(self._complete(owner=""))
        self.assertEqual(self._state(), before)

    def test_passkey_submission_returns_to_pending_only_after_count_increases(self):
        self._claim()
        self.assertTrue(self._checkpoint("passkey_submitted"))
        submitted = self._state()
        for count in (0, 2):
            with self.subTest(unconfirmed_count=count):
                self.assertFalse(self._checkpoint("pending", count=count))
                self.assertEqual(self._state(), submitted)
        self.assertTrue(self._checkpoint("pending", count=1))
        row, claim = self._state()
        self.assertEqual((row["twofa_security_cleanup"]["status"], row["twofa_security_cleanup"]["removed_count"]), ("pending", 1))
        self.assertTrue(claim)
        self.assertTrue(self._checkpoint("passkey_submitted", count=1))
        self.assertTrue(self._checkpoint("pending", count=2))
        self.assertEqual(self._state()[0]["twofa_security_cleanup"]["removed_count"], 2)

    def test_submitted_logout_uncertain_and_complete_cannot_regress(self):
        self._claim()
        self._move_to_logout()
        logout = self._state()
        for stage in ("pending", "passkey_submitted", "passkeys_removed"):
            with self.subTest(from_stage="logout_submitted", to_stage=stage):
                self.assertFalse(self._checkpoint(stage, removed=stage == "passkeys_removed"))
                self.assertEqual(self._state(), logout)
        self.assertTrue(self._checkpoint("uncertain", removed=True))
        uncertain = self._state()
        for stage in ("pending", "passkey_submitted", "passkeys_removed", "logout_submitted", "complete"):
            with self.subTest(from_stage="uncertain", to_stage=stage):
                self.assertFalse(self._checkpoint(stage, removed=stage in {"passkeys_removed", "logout_submitted"}))
                self.assertEqual(self._state(), uncertain)

    def test_complete_checkpoint_cannot_regress_or_be_reclaimed(self):
        self._claim()
        self._move_to_logout()
        self.assertTrue(self._complete())
        completed = self._state()
        self.assertFalse(completed[1])
        for stage in ("pending", "passkey_submitted", "passkeys_removed", "logout_submitted", "uncertain"):
            with self.subTest(to_stage=stage):
                self.assertFalse(self._checkpoint(stage))
                self.assertEqual(self._state(), completed)
        self.assertIsNone(db.claim_twofa_security_cleanup(
            self.account_id, stage="pending", owner_id="new", expected_removed_count=0, **self._cleanup_fence(),
        ))

    def test_submitted_claim_cannot_be_released_by_its_owner(self):
        self._claim()
        self.assertTrue(self._checkpoint("passkey_submitted"))
        before = self._state()
        self.assertFalse(self._release_claim())
        self.assertEqual(self._state(), before)
        self.assertIsNone(db.claim_twofa_security_cleanup(
            self.account_id, stage="passkey_submitted", owner_id="other", expected_removed_count=0,
            **self._cleanup_fence(),
        ))

    def test_logout_submission_cannot_be_released_by_its_owner(self):
        self._claim()
        self._move_to_logout()
        before = self._state()
        self.assertFalse(self._release_claim())
        self.assertEqual(self._state(), before)

    def test_owner_can_save_token_only_if_expected_token_still_matches(self):
        self._claim()
        self.assertIn("expected_access_token", inspect.signature(db.save_twofa_cleanup_access_token).parameters,
                      "token save needs a compare-and-set precondition")
        before = self._state()
        self.assertFalse(self._save_token(expected_access_token="stale-token"))
        self.assertEqual(self._state(), before)
        self.assertTrue(self._save_token(expected_access_token=_OLD_TOKEN))
        row, claim = self._state()
        self.assertEqual(row["access_token"], _NEW_TOKEN)
        self.assertTrue(row["twofa_security_cleanup"]["access_token_saved"])
        self.assertTrue(claim)

    def test_completion_deletes_claim_and_invalidates_matching_token(self):
        self._claim()
        self._move_to_logout(count=2)
        self.assertTrue(self._complete(count=2))
        row, claim = self._state()
        self.assertFalse(claim)
        self.assertEqual(row["twofa_security_cleanup"]["status"], "complete")
        self.assertTrue(row["twofa_security_cleanup"]["passkeys_removed"])
        self.assertTrue(row["twofa_security_cleanup"]["logout_all_confirmed"])
        self.assertEqual(row["twofa_security_cleanup"]["removed_count"], 2)
        self.assertEqual(row["access_token"], "")
        self.assertTrue(row["token_expired"])

    def test_completion_rejects_a_token_written_after_logout_submission(self):
        snapshot = db.get_account_token_snapshot(self.account_id, expected_email=_EMAIL)
        self.assertIsNone(snapshot)
        account = db.get_account(self.account_id)
        self._claim()
        self._move_to_logout()
        self.assertFalse(db.update_account_access_token(
            self.account_id, access_token=_NEW_TOKEN, expected_email=_EMAIL,
            expected_token_generation=account.get("token_generation"),
        ))
        with closing(sqlite3.connect(self.sqlite_path)) as connection, connection:
            payload = json.loads(connection.execute(
                "SELECT payload FROM accounts WHERE id=?", (self.account_id,),
            ).fetchone()[0])
            payload.update(access_token=_NEW_TOKEN, token_expired=False)
            connection.execute("UPDATE accounts SET payload=? WHERE id=?", (json.dumps(payload), self.account_id))
        self.assertFalse(self._complete())
        row, claim = self._state()
        self.assertEqual(row["access_token"], _NEW_TOKEN)
        self.assertFalse(row["token_expired"])
        self.assertEqual(row["twofa_security_cleanup"]["status"], "logout_submitted")
        self.assertTrue(claim)

    def test_completion_rolls_back_account_and_claim_when_commit_fails(self):
        self._claim()
        self._move_to_logout()
        before = self._state()
        with self._deny_commits():
            try:
                completed = self._complete()
            except sqlite3.DatabaseError:
                completed = False
        self.assertFalse(completed)
        self.assertEqual(self._state(), before)
        self.assertTrue(db.has_twofa_security_cleanup_claim(self.account_id))
        self.assertFalse(self._release_claim(owner="other"))

    def test_completion_does_not_partially_commit_if_a_second_commit_fails(self):
        self._claim()
        self._move_to_logout()
        before = self._state()
        with self._deny_commits(allow=1):
            try:
                completed = self._complete()
            except sqlite3.DatabaseError:
                completed = False
        row, claimed = self._state()
        if completed:
            self.assertEqual(row["twofa_security_cleanup"]["status"], "complete")
            self.assertEqual(row["access_token"], "")
            self.assertFalse(claimed)
        else:
            self.assertEqual((row, claimed), before)

    def test_released_claim_cannot_reuse_a_stale_pending_checkpoint(self):
        self._claim()
        self.assertTrue(self._checkpoint("passkeys_removed", removed=True))
        self.assertTrue(self._release_claim())
        self.assertIsNone(db.claim_twofa_security_cleanup(
            self.account_id, stage="pending", owner_id="stale", expected_removed_count=0,
            **self._cleanup_fence(),
        ))
        self.assertEqual(db.claim_twofa_security_cleanup(
            self.account_id, stage="passkeys_removed", owner_id="retry", expected_removed_count=0,
            **self._cleanup_fence(),
        ), "retry")

    def test_reserving_a_fresh_claim_requires_an_in_flight_twofa_change(self):
        fresh_id = self._insert_account("fresh@example.invalid")
        self.assertIn("claim_owner_id", inspect.signature(db.update_account_2fa).parameters,
                      "saving the new TOTP must reserve its cleanup claim atomically")
        before = db.get_account(fresh_id)
        self.assertFalse(db.update_account_2fa(
            fresh_id, status="active", totp_secret=_NEW_SECRET,
            security_cleanup={"status": "pending", "access_token_saved": True}, claim_owner_id="fresh-owner",
            access_token=_OLD_TOKEN, rotation_owner_id="fresh-rotation-owner", expected_email=before["email"],
            expected_totp_secret=before["totp_secret"], expected_generation=before.get("twofa_generation"),
        ))
        self.assertEqual(db.get_account(fresh_id), before)
        self.assertFalse(db.has_twofa_security_cleanup_claim(fresh_id))

    def test_fresh_totp_persistence_reserves_claim_in_the_same_transaction(self):
        fresh_id = self._insert_account("fresh@example.invalid")
        rotation_fence = self._begin_fresh_rotation(fresh_id)
        self.assertIn("claim_owner_id", inspect.signature(db.update_account_2fa).parameters,
                      "saving the new TOTP must reserve its cleanup claim atomically")
        before = db.get_account(fresh_id)
        with self._deny_commits():
            try:
                saved = db.update_account_2fa(
                    fresh_id, status="active", totp_secret=_NEW_SECRET,
                    security_cleanup={"status": "pending", "access_token_saved": True},
                    claim_owner_id="fresh-owner", access_token=_OLD_TOKEN, **rotation_fence,
                )
            except sqlite3.DatabaseError:
                saved = False
        self.assertFalse(saved)
        self.assertEqual(db.get_account(fresh_id), before)
        self.assertFalse(db.has_twofa_security_cleanup_claim(fresh_id))
        self.assertTrue(db.update_account_2fa(
            fresh_id, status="active", totp_secret=_NEW_SECRET,
            security_cleanup={"status": "pending", "access_token_saved": True}, claim_owner_id="fresh-owner",
            access_token=_OLD_TOKEN, **rotation_fence,
        ))
        row = db.get_account(fresh_id)
        self.assertEqual(row["totp_secret"], _NEW_SECRET)
        self.assertEqual(row["twofa_security_cleanup"]["status"], "pending")
        self.assertNotIn("twofa_change_in_flight", row)
        self.assertTrue(db.has_twofa_security_cleanup_claim(fresh_id))
        self.assertIsNone(db.claim_twofa_security_cleanup(
            fresh_id, stage="pending", owner_id="retry", expected_email=rotation_fence["expected_email"],
            expected_totp_secret=_NEW_SECRET, expected_generation=rotation_fence["expected_generation"],
            expected_removed_count=0,
        ))

    def test_fresh_totp_and_claim_cannot_be_partially_committed(self):
        fresh_id = self._insert_account("fresh@example.invalid")
        rotation_fence = self._begin_fresh_rotation(fresh_id)
        self.assertIn("claim_owner_id", inspect.signature(db.update_account_2fa).parameters)
        before = db.get_account(fresh_id)
        with self._deny_commits(allow=1):
            try:
                saved = db.update_account_2fa(
                    fresh_id, status="active", totp_secret=_NEW_SECRET,
                    security_cleanup={"status": "pending", "access_token_saved": True},
                    claim_owner_id="fresh-owner", access_token=_OLD_TOKEN, **rotation_fence,
                )
            except sqlite3.DatabaseError:
                saved = False
        row = db.get_account(fresh_id)
        claimed = db.has_twofa_security_cleanup_claim(fresh_id)
        if saved:
            self.assertEqual(row["totp_secret"], _NEW_SECRET)
            self.assertEqual(row["twofa_security_cleanup"]["status"], "pending")
            self.assertNotIn("twofa_change_in_flight", row)
            self.assertTrue(claimed)
            self.assertIsNone(db.claim_twofa_security_cleanup(
                fresh_id, stage="pending", owner_id="other", expected_email=rotation_fence["expected_email"],
                expected_totp_secret=_NEW_SECRET, expected_generation=rotation_fence["expected_generation"],
                expected_removed_count=0,
            ))
        else:
            self.assertEqual(row, before)
            self.assertFalse(claimed)


class TwofaCleanupClaimOwnershipTests(TwofaCleanupClaimDurableTests):
    """Run the ownership and transaction contracts in isolated interpreters."""


for _method in dir(_DurableClaimOwnershipContracts):
    if _method.startswith("test_"):
        setattr(
            TwofaCleanupClaimOwnershipTests,
            _method,
            _isolated_contract(_method, _DurableClaimOwnershipContracts),
        )

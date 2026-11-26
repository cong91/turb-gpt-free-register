import json
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from core import app_state_db, db


class TwofaSecurityCleanupPersistenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.sqlite_path = self.root / "turb.sqlite3"
        self.owner_id = uuid.uuid4().hex
        self.rotation_owner_id = uuid.uuid4().hex
        self.rotation_generation = None
        self.rotation_snapshot_secret = "OLDTOTPSECRET"
        self.rotation_email = "user@example.invalid"
        paths = {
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
        }
        for name, value in paths.items():
            patcher = patch.object(db, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(app_state_db, "APP_STATE_DB_PATH", self.sqlite_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.account_id = db.insert_account(
            email="user@example.invalid",
            access_token="test-access-token",
            registration_password="test-password",
            totp_secret="OLDTOTPSECRET",
            twofa_status="active",
            codex_status="failed",
            codex_error="test-codex-error",
            source_cdk="test-cdk",
            extra={"registration_driver": "test-driver"},
        )

    def _claim_rotation(self):
        account = db.get_account(self.account_id)
        self.rotation_owner_id = uuid.uuid4().hex
        self.rotation_email = account["email"]
        self.rotation_snapshot_secret = account.get("totp_secret") or ""
        self.rotation_generation = db.begin_twofa_change(
            self.account_id,
            owner_id=self.rotation_owner_id,
            expected_email=self.rotation_email,
            expected_totp_secret=self.rotation_snapshot_secret,
            expected_generation=account.get("twofa_generation"),
            registration_password=account.get("registration_password", ""),
        )
        self.assertIsInstance(self.rotation_generation, str)
        return self.rotation_generation

    def _rotation_fence(self):
        return {
            "rotation_owner_id": self.rotation_owner_id,
            "expected_email": self.rotation_email,
            "expected_totp_secret": self.rotation_snapshot_secret,
            "expected_generation": self.rotation_generation,
        }

    def _cleanup_fence(self):
        return {
            "expected_email": self.rotation_email,
            "expected_totp_secret": "NEWTOTPSECRET",
            "expected_generation": self.rotation_generation,
        }

    def _account_payload(self):
        with closing(sqlite3.connect(self.sqlite_path)) as conn, conn:
            row = conn.execute(
                "SELECT payload FROM accounts WHERE id = ?", (self.account_id,)
            ).fetchone()
        return json.loads(row[0])

    def _add_audit_trigger(self):
        with closing(sqlite3.connect(self.sqlite_path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE account_audit (payload TEXT NOT NULL);
                CREATE TRIGGER audit_account_update AFTER UPDATE ON accounts
                BEGIN
                    INSERT INTO account_audit(payload) VALUES (NEW.payload);
                END;
            """)

    def _start_cleanup(self, *, saved=True):
        self._claim_rotation()
        self.assertTrue(db.update_account_2fa(
            self.account_id, status="active", totp_secret="NEWTOTPSECRET",
            security_cleanup={"status": "pending", "access_token_saved": not saved},
            claim_owner_id=self.owner_id, access_token="test-access-token" if saved else "",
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

    def _complete_cleanup(self, removed_count, *, expected_access_token="test-access-token"):
        self.assertTrue(db.complete_twofa_security_cleanup(
            self.account_id, expected_access_token=expected_access_token,
            removed_count=removed_count, claim_owner_id=self.owner_id,
            expected_email=self.rotation_email, expected_totp_secret="NEWTOTPSECRET",
            expected_generation=self.rotation_generation,
        ))

    def test_initial_active_totp_and_pending_cleanup_are_one_atomic_update(self):
        self._claim_rotation()
        self._add_audit_trigger()
        self.assertTrue(db.update_account_2fa(
            self.account_id,
            status="active",
            totp_secret="NEWTOTPSECRET",
            registration_password="new-test-password",
            security_cleanup={
                "status": "pending",
                "passkeys_removed": False,
                "logout_all_confirmed": False,
                "removed_count": 0,
                "updated_at": "caller-controlled-time",
                "password": "test-password",
                "factor_id": "factor-secret-id",
                "url": "https://example.invalid/private?token=secret",
            },
            claim_owner_id=self.owner_id, access_token="test-access-token",
            **self._rotation_fence(),
        ))
        with closing(sqlite3.connect(self.sqlite_path)) as conn, conn:
            changes = conn.execute("SELECT payload FROM account_audit").fetchall()
        self.assertTrue(db.has_twofa_security_cleanup_claim(self.account_id))
        self.assertFalse(db.release_twofa_security_cleanup_claim(
            self.account_id, owner_id=uuid.uuid4().hex, **self._cleanup_fence(),
        ))
        self.assertEqual(len(changes), 1)
        row = json.loads(changes[0][0])
        self.assertEqual(row, self._account_payload())
        self.assertEqual(row["twofa_status"], "active")
        self.assertEqual(row["totp_secret"], "NEWTOTPSECRET")
        self.assertEqual(row["registration_password"], "new-test-password")
        cleanup = row["twofa_security_cleanup"]
        self.assertEqual(set(cleanup), {
            "status", "passkeys_removed", "logout_all_confirmed", "removed_count", "updated_at", "error",
            "access_token_saved",
        })
        self.assertEqual(cleanup["status"], "pending")
        self.assertFalse(cleanup["passkeys_removed"])
        self.assertFalse(cleanup["logout_all_confirmed"])
        self.assertEqual(cleanup["removed_count"], 0)
        self.assertTrue(cleanup["updated_at"])
        self.assertNotEqual(cleanup["updated_at"], "caller-controlled-time")
        self.assertIsNone(cleanup["error"])
        self.assertNotIn("secret", json.dumps(cleanup).lower())
        self.assertEqual(row["access_token"], "test-access-token")
        self.assertEqual(row["codex_status"], "failed")
        self.assertEqual(row["codex_error"], "test-codex-error")

    def test_token_save_status_survives_cleanup_checkpoints(self):
        for saved in (False, True):
            with self.subTest(saved=saved):
                if saved:
                    self.account_id = db.insert_account(
                        email="saved@example.invalid", access_token="test-access-token",
                        totp_secret="OLDTOTPSECRET", twofa_status="active",
                    )
                self._start_cleanup(saved=saved)
                self.assertIs(self._account_payload()["twofa_security_cleanup"]["access_token_saved"], saved)
                for stage, count, removed in (
                    ("passkey_submitted", 0, False), ("pending", 1, False),
                    ("passkeys_removed", 1, True), ("logout_submitted", 1, True),
                ):
                    self._checkpoint(stage, removed_count=count, passkeys_removed=removed)
                    row = self._account_payload()
                    self.assertIs(row["twofa_security_cleanup"]["access_token_saved"], saved)
                    if stage == "logout_submitted":
                        self.assertEqual(row["access_token"], "")
                        self.assertTrue(row["token_expired"])
                if saved:
                    self._complete_cleanup(1)
                else:
                    self.assertFalse(db.complete_twofa_security_cleanup(
                        self.account_id, expected_access_token="test-access-token", removed_count=1,
                        claim_owner_id=self.owner_id, **self._cleanup_fence(),
                    ))
                self.assertIs(self._account_payload()["twofa_security_cleanup"]["access_token_saved"], saved)

    def test_failed_initial_write_does_not_commit_totp_or_cleanup(self):
        self._claim_rotation()
        before = self._account_payload()
        with closing(sqlite3.connect(self.sqlite_path)) as conn, conn:
            conn.executescript("""
                CREATE TRIGGER reject_account_update BEFORE UPDATE ON accounts
                BEGIN
                    SELECT RAISE(ABORT, 'test write failure');
                END;
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            db.update_account_2fa(
                self.account_id,
                status="active",
                totp_secret="NEWTOTPSECRET",
                security_cleanup={"status": "pending"},
                claim_owner_id=self.owner_id,
                **self._rotation_fence(),
            )
        self.assertEqual(self._account_payload(), before)
        self.assertFalse(db.has_twofa_security_cleanup_claim(self.account_id))

    def test_all_stages_are_durable_and_preserve_other_account_fields(self):
        self._start_cleanup()
        before = self._account_payload()
        stages = [
            ("pending", False, False, 0),
            ("passkey_submitted", False, False, 0),
            ("pending", False, False, 1),
            ("passkey_submitted", False, False, 1),
            ("pending", False, False, 2),
            ("passkeys_removed", True, False, 2),
            ("logout_submitted", True, False, 2),
            ("complete", True, True, 2),
        ]
        for status, removed, confirmed, count in stages:
            with self.subTest(status=status, count=count):
                if status == "complete":
                    self._complete_cleanup(count)
                else:
                    self._checkpoint(status, removed_count=count, passkeys_removed=removed)
                row = self._account_payload()
                cleanup = row.pop("twofa_security_cleanup")
                self.assertEqual(cleanup["status"], status)
                self.assertIs(cleanup["passkeys_removed"], removed)
                self.assertIs(cleanup["logout_all_confirmed"], confirmed)
                self.assertEqual(cleanup["removed_count"], count)
                self.assertTrue(cleanup["updated_at"])
                self.assertIsNone(cleanup["error"])
                self.assertIs(db.has_twofa_security_cleanup_claim(self.account_id), status != "complete")
                expected = dict(before)
                expected.pop("twofa_security_cleanup")
                if status in {"logout_submitted", "complete"}:
                    self.assertEqual(row["access_token"], "")
                    self.assertTrue(row["token_expired"])
                    self.assertIsNone(row["token_expires_at"])
                    self.assertNotEqual(row["token_generation"], before["token_generation"])
                for key, value in expected.items():
                    if key not in {
                        "updated_at", "twofa_cleanup_claim_hash", "twofa_cleanup_credential_generation",
                        "access_token", "token_expired", "token_expires_at", "token_generation",
                    }:
                        self.assertEqual(row[key], value)
                if status not in {"logout_submitted", "complete"}:
                    for key in ("access_token", "token_expired", "token_expires_at", "token_generation"):
                        self.assertEqual(row.get(key), before.get(key))

    def test_logout_checkpoint_atomically_quarantines_token_and_updates_exports(self):
        self._start_cleanup()
        self._checkpoint("passkeys_removed", passkeys_removed=True)
        before = self._account_payload()
        self._add_audit_trigger()

        self._checkpoint("logout_submitted", passkeys_removed=True)

        with closing(sqlite3.connect(self.sqlite_path)) as conn, conn:
            changes = conn.execute("SELECT payload FROM account_audit").fetchall()
        self.assertEqual(len(changes), 1)
        row = json.loads(changes[0][0])
        self.assertEqual(row, self._account_payload())
        self.assertEqual(row["twofa_security_cleanup"]["status"], "logout_submitted")
        self.assertEqual(row["access_token"], "")
        self.assertTrue(row["token_expired"])
        self.assertIsNone(row["token_expires_at"])
        self.assertNotEqual(row["token_generation"], before["token_generation"])
        self.assertTrue(db.has_twofa_security_cleanup_claim(self.account_id))
        exported = json.loads((self.root / "accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(exported[0]["access_token"], "")
        self.assertNotIn("test-access-token", (self.root / "tokens.txt").read_text(encoding="utf-8"))

    def test_updates_only_the_selected_account(self):
        other_id = db.insert_account(
            email="other@example.invalid", access_token="other-token", totp_secret="OTHERTOTP"
        )
        other_before = db.get_account(other_id)
        self._start_cleanup()
        self._reach_logout_submitted(0)
        self._complete_cleanup(0)
        self.assertEqual(db.get_account(other_id), other_before)

    def test_registration_callers_cannot_overwrite_existing_cleanup(self):
        self._start_cleanup()
        self.assertTrue(db.release_twofa_security_cleanup_claim(
            self.account_id, owner_id=self.owner_id, **self._cleanup_fence(),
        ))
        original = self._account_payload()
        self.assertFalse(db.update_account_2fa(
            email="USER@example.invalid", status="active", totp_secret="NEWTOTPSECRET"
        ))
        self.assertEqual(self._account_payload(), original)
        with self.assertRaisesRegex(RuntimeError, "owned update"):
            db.insert_account(email="user@example.invalid", access_token="new-test-token")
        self.assertEqual(self._account_payload(), original)

    def test_invalid_cleanup_is_rejected_without_mutating_any_field(self):
        self._start_cleanup()
        before = self._account_payload()
        invalid_values = [
            {"status": "success"},
            {"status": "PENDING"},
            {"status": []},
            {"status": "pending", "passkeys_removed": "false"},
            {"status": "pending", "logout_all_confirmed": 1},
            {"status": "pending", "removed_count": -1},
            {"status": "pending", "removed_count": True},
            {"status": "pending", "removed_count": "2"},
            {"status": "pending", "error": {"password": "test-password"}},
        ]
        for value in invalid_values:
            with self.subTest(value=value):
                self.assertFalse(db.update_account_2fa(
                    self.account_id,
                    status="active",
                    totp_secret="NEWTOTPSECRET",
                    security_cleanup=value,
                    claim_owner_id=self.owner_id,
                    **self._rotation_fence(),
                ))
                self.assertEqual(self._account_payload(), before)
                self.assertFalse(db.update_twofa_security_cleanup(
                    self.account_id, claim_owner_id=self.owner_id, **value, **self._cleanup_fence(),
                ))
                self.assertEqual(self._account_payload(), before)
        self.assertFalse(db.update_account_2fa(
            self.account_id, status="active", totp_secret="NEWTOTPSECRET", security_cleanup=[],
            claim_owner_id=self.owner_id, **self._rotation_fence(),
        ))
        self.assertEqual(self._account_payload(), before)
        self.assertFalse(db.update_twofa_security_cleanup(
            9999, status="pending", claim_owner_id=self.owner_id, **self._cleanup_fence(),
        ))

    def test_cleanup_error_cannot_persist_credentials_factor_ids_or_urls(self):
        sensitive = ["test-password", "NEWTOTPSECRET", "factor-secret-id", "https://example.invalid/private?token=abc"]
        error = "cleanup failed " + " ".join(sensitive) + "x" * 1000
        self._claim_rotation()
        self.assertTrue(db.update_account_2fa(
            self.account_id, status="active", totp_secret="NEWTOTPSECRET",
            security_cleanup={"status": "pending"}, claim_owner_id=self.owner_id,
            access_token="test-access-token", **self._rotation_fence(),
        ))
        self.assertTrue(db.update_twofa_security_cleanup(
            self.account_id, status="uncertain", error=error, claim_owner_id=self.owner_id,
            **self._cleanup_fence(),
        ))
        cleanup = self._account_payload()["twofa_security_cleanup"]
        self.assertTrue(cleanup["error"])
        self.assertLessEqual(len(cleanup["error"]), 500)
        for value in sensitive:
            self.assertNotIn(value, json.dumps(cleanup))
        self.assertEqual(set(cleanup), {
            "status", "passkeys_removed", "logout_all_confirmed", "removed_count", "updated_at", "error",
            "access_token_saved",
        })

    def test_claim_owner_and_confirmed_count_guard_checkpoint_mutations(self):
        self._start_cleanup(saved=False)
        other_owner = uuid.uuid4().hex
        before = self._account_payload()
        cleanup_fence = self._cleanup_fence()
        self.assertFalse(db.update_twofa_security_cleanup(
            self.account_id, status="passkey_submitted", claim_owner_id=other_owner, **cleanup_fence,
        ))
        self.assertFalse(db.save_twofa_cleanup_access_token(
            self.account_id, access_token="new-token", claim_owner_id=other_owner,
            expected_access_token="test-access-token", **cleanup_fence,
        ))
        self.assertFalse(db.release_twofa_security_cleanup_claim(
            self.account_id, owner_id=other_owner, **cleanup_fence,
        ))
        self.assertEqual(self._account_payload(), before)
        self.assertTrue(db.save_twofa_cleanup_access_token(
            self.account_id, access_token="new-token", claim_owner_id=self.owner_id,
            expected_access_token="test-access-token", **cleanup_fence,
        ))
        self._checkpoint("passkey_submitted")
        for count in (0, 2):
            with self.subTest(count=count):
                self.assertFalse(db.update_twofa_security_cleanup(
                    self.account_id, status="pending", removed_count=count,
                    claim_owner_id=self.owner_id, **cleanup_fence,
                ))
                self.assertEqual(self._account_payload()["twofa_security_cleanup"]["status"], "passkey_submitted")
        self._checkpoint("pending", removed_count=1)
        self._checkpoint("passkeys_removed", removed_count=1, passkeys_removed=True)
        self._checkpoint("logout_submitted", removed_count=1, passkeys_removed=True)
        self.assertFalse(db.complete_twofa_security_cleanup(
            self.account_id, expected_access_token="new-token", removed_count=1,
            claim_owner_id=other_owner, **cleanup_fence,
        ))
        self.assertEqual(self._account_payload()["access_token"], "")
        self.assertTrue(self._account_payload()["token_expired"])
        self._complete_cleanup(1, expected_access_token="new-token")
        self.assertFalse(db.has_twofa_security_cleanup_claim(self.account_id))

    def test_cleanup_identity_generation_and_count_fence_claims_and_mutations(self):
        self._start_cleanup()
        fence = self._cleanup_fence()
        self.assertTrue(db.release_twofa_security_cleanup_claim(
            self.account_id, owner_id=self.owner_id, **fence,
        ))
        unclaimed = self._account_payload()
        wrong_fences = (
            {**fence, "expected_email": "other@example.invalid"},
            {**fence, "expected_totp_secret": "WRONGSECRET"},
            {**fence, "expected_generation": uuid.uuid4().hex},
        )
        for wrong in wrong_fences:
            with self.subTest(claim_fence=wrong):
                self.assertIsNone(db.claim_twofa_security_cleanup(
                    self.account_id, stage="pending", owner_id=self.owner_id,
                    expected_removed_count=0, **wrong,
                ))
                self.assertEqual(self._account_payload(), unclaimed)
                self.assertFalse(db.has_twofa_security_cleanup_claim(self.account_id))
        self.assertIsNone(db.claim_twofa_security_cleanup(
            self.account_id, stage="pending", owner_id=self.owner_id, expected_removed_count=1, **fence,
        ))
        self.assertEqual(db.claim_twofa_security_cleanup(
            self.account_id, stage="pending", owner_id=self.owner_id, expected_removed_count=0, **fence,
        ), self.owner_id)
        claimed = self._account_payload()
        for wrong in wrong_fences:
            with self.subTest(mutation_fence=wrong):
                self.assertFalse(db.update_twofa_security_cleanup(
                    self.account_id, status="passkeys_removed", passkeys_removed=True,
                    claim_owner_id=self.owner_id, **wrong,
                ))
                self.assertFalse(db.save_twofa_cleanup_access_token(
                    self.account_id, access_token="new-token", expected_access_token="test-access-token",
                    claim_owner_id=self.owner_id, **wrong,
                ))
                self.assertFalse(db.release_twofa_security_cleanup_claim(
                    self.account_id, owner_id=self.owner_id, **wrong,
                ))
                self.assertEqual(self._account_payload(), claimed)
                self.assertTrue(db.has_twofa_security_cleanup_claim(self.account_id))

        self._reach_logout_submitted(0)
        submitted = self._account_payload()
        for wrong in wrong_fences:
            with self.subTest(completion_fence=wrong):
                self.assertFalse(db.complete_twofa_security_cleanup(
                    self.account_id, expected_access_token="test-access-token", removed_count=0,
                    claim_owner_id=self.owner_id, **wrong,
                ))
                self.assertEqual(self._account_payload(), submitted)
                self.assertTrue(db.has_twofa_security_cleanup_claim(self.account_id))
        self._complete_cleanup(0)

    def test_only_safe_checkpoint_claims_can_be_released(self):
        for stage in ("pending", "passkey_submitted", "passkeys_removed", "logout_submitted", "uncertain"):
            with self.subTest(stage=stage):
                self.account_id = db.insert_account(
                    email=f"{stage}@example.invalid", access_token="token",
                    totp_secret="OLDTOTPSECRET", twofa_status="active",
                )
                self._start_cleanup()
                if stage in {"passkeys_removed", "logout_submitted"}:
                    self._checkpoint("passkeys_removed", passkeys_removed=True)
                if stage in {"passkey_submitted", "logout_submitted", "uncertain"}:
                    self._checkpoint(stage, passkeys_removed=stage == "logout_submitted")
                safe = stage in {"pending", "passkeys_removed"}
                self.assertIs(db.release_twofa_security_cleanup_claim(
                    self.account_id, owner_id=self.owner_id, **self._cleanup_fence(),
                ), safe)
                self.assertIs(db.has_twofa_security_cleanup_claim(self.account_id), not safe)

    def test_history_allowlist_redacts_cleanup_and_never_promotes_failure(self):
        secret = "HISTORY-SECRET-FACTOR-ID"
        result = {
            "account_id": self.account_id,
            "email": "user@example.invalid",
            "change_status": "failed",
            "retryable": True,
            "twofa_updated": True,
            "new_totp_secret": secret,
            "access_token": secret,
            "security_cleanup": {
                "status": "complete",
                "required": True,
                "passkeys_removed": True,
                "logout_all_confirmed": True,
                "removed_count": 2,
                "error": f"{secret} https://example.invalid/path?token=abc " + "x" * 1000,
                "factor_id": secret,
                "totp_secret": secret,
                "url": "https://example.invalid/path?token=abc",
            },
        }
        batch = db.save_personal_info_change_batch("test-batch", "twofa", [result])
        entry = batch["results"][0]
        self.assertEqual(entry["change_status"], "failed")
        self.assertEqual(batch["exportable_count"], 0)
        self.assertEqual(db.get_personal_info_change_export_rows("test-batch"), [])
        self.assertIs(entry["retryable"], True)
        self.assertIs(entry["twofa_updated"], True)
        cleanup = entry["security_cleanup"]
        self.assertEqual(cleanup["status"], "complete")
        self.assertIs(cleanup["required"], True)
        self.assertIs(cleanup["passkeys_removed"], True)
        self.assertIs(cleanup["logout_all_confirmed"], True)
        self.assertEqual(cleanup["removed_count"], 2)
        self.assertTrue(cleanup["error"])
        self.assertLessEqual(len(cleanup["error"]), 500)
        self.assertNotIn(secret, json.dumps(batch))
        self.assertNotIn("https://example.invalid", json.dumps(batch))
        self.assertEqual(db.get_personal_info_change_batch("test-batch"), batch)
        self.assertEqual(self._account_payload()["totp_secret"], "OLDTOTPSECRET")
        self.assertEqual(self._account_payload()["access_token"], "test-access-token")
        self.assertEqual(self._account_payload()["codex_error"], "test-codex-error")

    def test_history_exports_cleanup_only_when_token_was_saved(self):
        self._start_cleanup()
        self._reach_logout_submitted(1)
        self._complete_cleanup(1)
        cleanup = {
            "status": "complete", "passkeys_removed": True,
            "logout_all_confirmed": True, "removed_count": 1,
        }
        for saved in (False, None, True):
            with self.subTest(saved=saved):
                entry = {
                    "account_id": self.account_id, "email": self.rotation_email,
                    "change_status": "success", "persisted": True,
                    "security_cleanup_required": True, "security_cleanup": cleanup,
                }
                if saved is not None:
                    entry["access_token_saved"] = saved
                batch_id = f"token-state-{saved}"
                batch = db.save_personal_info_change_batch(batch_id, "twofa", [entry])
                self.assertEqual(batch["exportable_count"], int(saved is True))
                self.assertEqual(len(db.get_personal_info_change_export_rows(batch_id)), int(saved is True))

    def test_history_accepts_each_stage_and_preserves_false_flags(self):
        stages = (
            "pending", "passkey_submitted", "passkeys_removed", "logout_submitted", "complete", "uncertain", "failed",
        )
        batch = db.save_personal_info_change_batch("all-stages", "twofa", [
            {
                "account_id": self.account_id,
                "change_status": "failed",
                "retryable": False,
                "twofa_updated": False,
                "security_cleanup": {"status": status, "required": False},
            }
            for status in stages
        ])
        self.assertEqual(batch["exportable_count"], 0)
        for status, entry in zip(stages, batch["results"]):
            expected_status = "uncertain" if status == "complete" else status
            self.assertEqual(entry["security_cleanup"]["status"], expected_status)
            self.assertIs(entry["security_cleanup"]["required"], False)
            self.assertIs(entry["retryable"], False)
            self.assertIs(entry["twofa_updated"], False)
        self.assertNotIn("twofa_security_cleanup", self._account_payload())

    def test_failed_cleanup_diagnostic_is_allowlisted_in_history_only(self):
        secret = "HISTORY-DIAGNOSTIC-SECRET"
        batch = db.save_personal_info_change_batch("failed-cleanup-diagnostic", "twofa", [{
            "account_id": self.account_id,
            "change_status": "partial_failure",
            "security_cleanup_required": True,
            "diagnostic": {"code": "passkey_state_unknown", "message": secret},
            "security_cleanup": {
                "status": "failed", "required": True,
                "passkeys_removed": False, "logout_all_confirmed": False,
                "removed_count": 0, "diagnostic_code": "passkey_state_unknown",
                "diagnostic": {"code": "passkey_state_unknown", "message": secret},
                "error": secret,
            },
        }])

        result = batch["results"][0]
        expected = {
            "code": "passkey_state_unknown",
            "message": "Không xác định được danh sách passkey trên trang Security.",
        }
        self.assertEqual(result["security_cleanup"]["status"], "failed")
        self.assertEqual(result["security_cleanup"]["diagnostic"], expected)
        self.assertEqual(result["diagnostic"]["message"], expected["message"])
        self.assertNotIn(secret, json.dumps(batch))
        self.assertNotIn("twofa_security_cleanup", self._account_payload())

        unknown = db.save_personal_info_change_batch("unknown-cleanup-diagnostic", "twofa", [{
            "change_status": "partial_failure",
            "diagnostic": {"code": secret, "message": secret},
            "security_cleanup": {
                "status": "failed", "diagnostic_code": secret,
                "diagnostic": {"code": secret, "message": secret},
                "error": secret,
            },
        }])
        self.assertNotIn("diagnostic", unknown["results"][0])
        self.assertNotIn("diagnostic", unknown["results"][0]["security_cleanup"])
        self.assertNotIn(secret, json.dumps(unknown))

    def test_history_sanitizer_rejects_coercible_ids_and_hostile_diagnostics(self):
        secret = "SYNTHETIC-HISTORY-SECRET"
        invalid_ids = (True, 1.9, "1", float("inf"), float("nan"))
        batch = db.save_personal_info_change_batch("invalid-history-identities", "password", [
            {
                "account_id": account_id,
                "email": {"secret": secret},
                "change_status": "success",
                "error": {"secret": secret},
                "warning": secret,
                "diagnostic": {"code": secret, "message": secret},
            }
            for account_id in invalid_ids
        ])
        for entry in batch["results"]:
            self.assertIsNone(entry["account_id"])
            self.assertEqual(entry["email"], "")
            self.assertEqual(entry["change_status"], "success")
            self.assertEqual(entry["error"], "Không thể hoàn tất thao tác; chi tiết đã được ẩn.")
            self.assertEqual(entry["warning"], "Không thể xác nhận tất cả các bước; chi tiết đã được ẩn.")
            self.assertNotIn("diagnostic", entry)
        self.assertEqual(batch["exportable_count"], 0)
        self.assertNotIn(secret, json.dumps(batch))

    def test_history_rejects_invalid_cleanup_and_boolean_values(self):
        batch = db.save_personal_info_change_batch("invalid-batch", "twofa", [
            {"change_status": "failed", "retryable": "false", "twofa_updated": 1,
             "security_cleanup": {"status": "success", "required": True}},
            {"change_status": "failed", "security_cleanup": {"status": "pending", "required": "false"}},
            {"change_status": "failed", "security_cleanup": {"status": "pending", "removed_count": -1}},
            {"change_status": "failed", "security_cleanup": {"status": "pending", "passkeys_removed": "true"}},
        ])
        for entry in batch["results"]:
            self.assertNotIn("security_cleanup", entry)
            self.assertNotIn("retryable", entry)
            self.assertNotIn("twofa_updated", entry)
        self.assertEqual(db.get_personal_info_change_batch("invalid-batch"), batch)

    def test_generated_exports_reflect_committed_account_without_leaking_cleanup_fields(self):
        self._claim_rotation()
        self.assertTrue(db.update_account_2fa(
            self.account_id,
            status="active",
            totp_secret="NEWTOTPSECRET",
            security_cleanup={"status": "pending", "factor_id": "NOT-AN-EXPORT", "access_token_saved": True},
            claim_owner_id=self.owner_id, access_token="test-access-token",
            **self._rotation_fence(),
        ))
        self._reach_logout_submitted(2)
        self._complete_cleanup(2)
        db._run_debounced_static_viewer_refresh()
        rows = json.loads((self.root / "accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["totp_secret"], "NEWTOTPSECRET")
        self.assertEqual(rows[0]["twofa_security_cleanup"]["status"], "complete")
        self.assertNotIn("NOT-AN-EXPORT", json.dumps(rows))
        self.assertEqual((self.root / "accounts.txt").read_text(encoding="utf-8"), "user@example.invalid\n")
        self.assertEqual((self.root / "tokens.txt").read_text(encoding="utf-8"), "")
        self.assertEqual(rows[0]["access_token"], "")
        self.assertTrue(rows[0]["token_expired"])
        viewer = (self.root / "viewer.html").read_text(encoding="utf-8")
        self.assertIn("NEWTOTPSECRET", viewer)
        self.assertIn("complete", viewer)
        self.assertNotIn("NOT-AN-EXPORT", viewer)


if __name__ == "__main__":
    unittest.main()

import sqlite3
import tempfile
import unittest
from contextlib import closing
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from core import app_state_db, db


class AccountEmailPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.stack = ExitStack()
        self.stack.enter_context(patch.object(db, "_ACCOUNTS_JSON", root / "accounts.json"))
        self.stack.enter_context(patch.object(db, "_LEGACY_ACCOUNTS_JSON", root / "legacy.json"))
        self.stack.enter_context(patch.object(db, "_ACCOUNTS_TXT", root / "accounts.txt"))
        self.stack.enter_context(patch.object(db, "_TOKENS_TXT", root / "tokens.txt"))
        self.stack.enter_context(patch.object(db, "_VIEWER_HTML", root / "viewer.html"))
        self.stack.enter_context(patch.object(db, "_render_static_viewer"))

    def tearDown(self):
        self.stack.close()
        self.temp_dir.cleanup()

    def test_update_account_email_rewrites_account_identity_and_copy_line(self):
        db.insert_account(
            email="old@example.com",
            access_token="access-token",
            registration_password="secret",
            totp_secret="JBSWY3DPEHPK3PXP",
        )

        self.assertTrue(db.update_account_email("old@example.com", "new@example.com"))
        self.assertIsNone(db.get_account_by_email("old@example.com"))
        account = db.get_account_by_email("new@example.com")
        self.assertEqual(account["email"], "new@example.com")
        self.assertIn("new@example.com", account["copy_line"])
        self.assertEqual(account["registration_password"], "secret")

    def test_update_account_email_rewrites_registered_email_export(self):
        db.import_codex_credential_accounts([
            {
                "email": "old@example.com",
                "registration_password": "secret",
                "totp_secret": "JBSWY3DPEHPK3PXP",
            }
        ])

        self.assertTrue(db.update_account_email("old@example.com", "new@example.com"))
        export = (Path(db._ACCOUNTS_TXT)).read_text(encoding="utf-8")
        self.assertIn("new@example.com", export)
        self.assertNotIn("old@example.com", export)

    def test_update_account_email_rejects_existing_target(self):
        db.insert_account(email="old@example.com", access_token="old-token")
        db.insert_account(email="new@example.com", access_token="new-token")

        with self.assertRaisesRegex(ValueError, "already exists"):
            db.update_account_email("old@example.com", "new@example.com")

    def test_update_account_email_unarchives_archived_account(self):
        db.insert_account(email="old@example.com", access_token="access-token")
        account_id = db.get_account_by_email("old@example.com")["id"]
        self.assertTrue(db.archive_account(account_id, True))
        self.assertTrue(db.get_account(account_id)["archived"])

        self.assertTrue(db.update_account_email("old@example.com", "new@example.com"))

        self.assertIsNone(db.get_account_by_email("old@example.com"))
        account = db.get_account_by_email("new@example.com")
        self.assertFalse(account["archived"])
        self.assertIsNone(account["archived_at"])
        self.assertEqual(account["email"], "new@example.com")

    def test_account_allocator_skips_ids_reserved_by_cleanup_claims(self):
        app_state_path = Path(self.temp_dir.name) / "app-state.sqlite3"
        with patch.object(app_state_db, "APP_STATE_DB_PATH", app_state_path):
            db._ensure_sqlite()
            with closing(db._sqlite_conn()) as conn:
                conn.execute(
                    "INSERT INTO twofa_security_cleanup_claims(account_id,owner_id,stage,claimed_at) "
                    "VALUES(?,?,?,?)",
                    (900, "synthetic-owner", "pending", "synthetic-time"),
                )
                conn.commit()
            account_id = db.insert_account(
                email="after-claim@example.com", access_token="token",
                registration_password="password",
            )

        self.assertGreater(account_id, 900)

    def test_deleted_highest_account_id_is_not_reused_by_registration_or_import(self):
        app_state_path = Path(self.temp_dir.name) / "app-state.sqlite3"
        with patch.object(app_state_db, "APP_STATE_DB_PATH", app_state_path):
            deleted_id = db.insert_account(
                email="deleted@example.com", access_token="token", registration_password="password",
            )
            self.assertTrue(db.delete_account(acc_id=deleted_id))
            replacement_id = db.insert_account(
                email="replacement@example.com", access_token="token", registration_password="password",
            )
            self.assertGreater(replacement_id, deleted_id)
            self.assertEqual(db.import_codex_credential_accounts([{
                "email": "imported@example.com",
                "registration_password": "password",
                "totp_secret": "JBSWY3DPEHPK3PXP",
            }]), (1, 0, 0))
            imported = db.get_account_by_email("imported@example.com")

        self.assertGreater(imported["id"], replacement_id)

    def test_personal_info_change_batch_accepts_password_mode(self):
        app_state_path = Path(self.temp_dir.name) / "app-state.sqlite3"
        with patch.object(app_state_db, "APP_STATE_DB_PATH", app_state_path):
            account_id = db.insert_account(
                email="changed@example.com",
                access_token="access-token",
                registration_password="password",
            )
            batch = db.save_personal_info_change_batch(
                "pw-batch-1",
                "password",
                [
                    {
                        "ok": True,
                        "account_id": account_id,
                        "email": "changed@example.com",
                        "change_status": "success",
                    },
                ],
            )
            rows = db.get_personal_info_change_export_rows("pw-batch-1")
            latest = db.get_personal_info_change_batch()

        self.assertEqual(batch["mode"], "password")
        self.assertEqual(batch["exportable_count"], 1)
        self.assertEqual([row["email"] for row in rows], ["changed@example.com"])
        self.assertEqual(latest["batch_id"], "pw-batch-1")

    def test_personal_info_change_batch_resolves_export_rows_from_persistence(self):
        app_state_path = Path(self.temp_dir.name) / "app-state.sqlite3"
        with patch.object(app_state_db, "APP_STATE_DB_PATH", app_state_path):
            account_id = db.insert_account(
                email="changed@example.com",
                access_token="access-token",
                registration_password="password",
                totp_secret="NEWSECRET",
                twofa_status="active",
            )
            self.assertTrue(db._mutate_account_row(
                acc_id=account_id,
                mutator=lambda row: row.update({
                    "twofa_security_cleanup": {
                        "status": "complete", "passkeys_removed": True,
                        "logout_all_confirmed": True,
                        "removed_count": 0,
                        "access_token_saved": True,
                    },
                }),
            ))
            batch = db.save_personal_info_change_batch(
                "batch-1",
                "twofa",
                [
                    {
                        "ok": True,
                        "account_id": account_id,
                        "email": "changed@example.com",
                        "change_status": "success",
                        "persisted": True,
                        "access_token_saved": True,
                        "security_cleanup_required": True,
                        "security_cleanup": {
                            "status": "complete", "passkeys_removed": True,
                            "logout_all_confirmed": True, "removed_count": 0,
                        },
                        "new_totp_secret": "MUST-NOT-BE-STORED",
                        "codex": {
                            "status": "failed",
                            "ok": False,
                            "reason": "Codex login failed safely",
                            "password": "MUST-NOT-BE-STORED",
                            "callback_url": "https://auth.example/callback?code=secret",
                        },
                    },
                    {
                        "ok": False,
                        "email": "failed@example.com",
                        "change_status": "failed",
                        "error": "browser failed",
                    },
                ],
            )

            rows = db.get_personal_info_change_export_rows("batch-1")

        self.assertEqual(batch["exportable_count"], 1)
        self.assertEqual([row["email"] for row in rows], ["changed@example.com"])
        self.assertNotIn("MUST-NOT-BE-STORED", str(batch))
        self.assertEqual(batch["results"][0]["codex"]["status"], "failed")
        self.assertNotIn("password", batch["results"][0]["codex"])
        self.assertNotIn("callback_url", batch["results"][0]["codex"])
        self.assertNotIn("export_account_ids", batch)

    def test_registered_email_import_commits_all_supported_sources(self):
        app_state_path = Path(self.temp_dir.name) / "app-state.sqlite3"
        records = {
            "outlook": {
                "email": "outlook-import@example.com", "password": "mailbox-password",
                "client_id": "client", "refresh_token": "refresh",
            },
            "generic_api": {
                "email": "generic-import@example.com", "code_url": "https://mail.example/otp",
            },
            "imap": {
                "email": "imap-import@example.com", "imap_password": "mailbox-password",
                "imap_server": "imap.example.com", "imap_port": 993,
            },
        }
        with patch.object(app_state_db, "APP_STATE_DB_PATH", app_state_path):
            for source, record in records.items():
                with self.subTest(source=source):
                    self.assertEqual(db.import_registered_email_accounts([record], source), (1, 0))
                    account = db.get_account_by_email(record["email"])
                    getter = {
                        "outlook": db.get_outlook_by_email,
                        "generic_api": db.get_generic_api_email_by_email,
                        "imap": db.get_imap_email_by_email,
                    }[source]
                    pool_row = getter(record["email"])
                    self.assertEqual(account["email_source"], source)
                    self.assertEqual(pool_row["status"], "used")
                    self.assertEqual(pool_row["registered_account_id"], account["id"])

    def test_registered_email_import_rolls_back_account_and_mailbox_together(self):
        app_state_path = Path(self.temp_dir.name) / "app-state.sqlite3"
        with patch.object(app_state_db, "APP_STATE_DB_PATH", app_state_path):
            db.import_outlook_accounts([{
                "email": "rollback@example.com", "password": "mailbox-password",
                "client_id": "client", "refresh_token": "refresh",
            }])
            pool_row = db.get_outlook_by_email("rollback@example.com")
            with closing(db._sqlite_conn()) as conn:
                account_next_id = db._account_next_id(conn)
                conn.execute("""
                    CREATE TRIGGER fail_registered_pool_write
                    BEFORE INSERT ON email_pool
                    WHEN NEW.source='outlook'
                    BEGIN SELECT RAISE(ABORT, 'synthetic mailbox write failure'); END
                """)
                conn.commit()

            with patch.object(db, "_schedule_static_viewer_refresh") as refresh:
                with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic mailbox write failure"):
                    db.import_registered_email_accounts([{
                        "email": "rollback@example.com", "password": "mailbox-password",
                        "client_id": "client", "refresh_token": "refresh",
                    }], "outlook")
                refresh.assert_not_called()

            self.assertIsNone(db.get_account_by_email("rollback@example.com"))
            self.assertEqual(db.get_outlook_by_email("rollback@example.com"), pool_row)
            with closing(db._sqlite_conn()) as conn:
                self.assertEqual(db._account_next_id(conn), account_next_id)
                conn.execute("DROP TRIGGER fail_registered_pool_write")
                conn.commit()

            self.assertEqual(db.import_registered_email_accounts([{
                "email": "rollback@example.com", "password": "mailbox-password",
                "client_id": "client", "refresh_token": "refresh",
            }], "outlook"), (1, 0))
            account = db.get_account_by_email("rollback@example.com")
            imported_pool = db.get_outlook_by_email("rollback@example.com")
            self.assertEqual(imported_pool["status"], "used")
            self.assertEqual(imported_pool["registered_account_id"], account["id"])

    def test_totp_only_change_invalidates_a_saved_export_revision(self):
        app_state_path = Path(self.temp_dir.name) / "app-state.sqlite3"
        with patch.object(app_state_db, "APP_STATE_DB_PATH", app_state_path):
            account_id = db.insert_account(
                email="factor@example.com", access_token="token",
                registration_password="password", totp_secret="OLDSECRET",
                twofa_status="active",
            )
            batch = db.save_personal_info_change_batch("factor-batch", "password", [{
                "account_id": account_id, "email": "factor@example.com",
                "change_status": "success",
            }])
            self.assertTrue(db._mutate_account_row(
                acc_id=account_id,
                mutator=lambda row: row.update({"totp_secret": "NEWSECRET"}),
            ))
            snapshot = db.get_personal_info_change_export_snapshot(
                "factor-batch", expected_revision=batch["export_revision"],
            )

        self.assertIsNone(snapshot)

    def test_same_count_batch_replacement_requires_the_new_revision(self):
        app_state_path = Path(self.temp_dir.name) / "app-state.sqlite3"
        with patch.object(app_state_db, "APP_STATE_DB_PATH", app_state_path):
            first_id = db.insert_account(
                email="first@example.com", access_token="first-token", registration_password="password",
            )
            second_id = db.insert_account(
                email="second@example.com", access_token="second-token", registration_password="password",
            )
            original = db.save_personal_info_change_batch("replace-me", "email", [{
                "account_id": first_id, "email": "first@example.com",
                "new_email": "first@example.com", "change_status": "success",
            }])
            replacement = db.save_personal_info_change_batch("replace-me", "email", [{
                "account_id": second_id, "email": "second@example.com",
                "new_email": "second@example.com", "change_status": "success",
            }])
            old_snapshot = db.get_personal_info_change_export_snapshot(
                "replace-me", expected_revision=original["export_revision"],
            )
            new_snapshot = db.get_personal_info_change_export_snapshot(
                "replace-me", expected_revision=replacement["export_revision"],
            )

        self.assertEqual(original["exportable_count"], replacement["exportable_count"])
        self.assertEqual(original["exportable_count"], 1)
        self.assertNotEqual(original["export_revision"], replacement["export_revision"])
        self.assertIsNone(old_snapshot)
        self.assertEqual(new_snapshot, (1, "second@example.com | password | \n"))

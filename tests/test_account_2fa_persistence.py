import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import db


class AccountTwofaPersistenceTests(unittest.TestCase):
    def test_gmail_api_url_last_otp_is_persisted_by_code_url(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            sqlite_path = root / "turb.sqlite3"
            patches = (
                patch.object(db, "_GMAIL_API_URL_EMAIL_JSON", root / "gmail.json"),
                patch.object(db, "_GMAIL_API_URL_EMAIL_TXT", root / "gmail.txt"),
                patch.object(db, "_SQLITE_PATH", sqlite_path),
                patch.object(db, "_DEFAULT_SQLITE_PATH", sqlite_path),
                patch.object(db, "_SQLITE_READY", False),
                patch.object(db, "_SQLITE_READY_PATH", None),
            )
            for item in patches:
                item.start()
                self.addCleanup(item.stop)

            self.assertEqual(
                db.import_gmail_api_url_emails([
                    {"email": "user@gmail.com", "code_url": "https://api.example/code"},
                ]),
                (1, 0),
            )
            self.assertTrue(db.record_gmail_api_url_otp("https://api.example/code", "123456"))
            self.assertEqual(
                db.get_gmail_api_url_last_otp("https://api.example/code"),
                "123456",
            )

    def test_update_account_2fa_preserves_auth_and_codex_fields(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            accounts_path = root / "accounts.json"
            accounts_path.write_text("[]\n", encoding="utf-8")
            patches = (
                patch.object(db, "_ACCOUNTS_JSON", accounts_path),
                patch.object(db, "_LEGACY_ACCOUNTS_JSON", root / "legacy.json"),
                patch.object(db, "_ACCOUNTS_TXT", root / "accounts.txt"),
                patch.object(db, "_TOKENS_TXT", root / "tokens.txt"),
                patch.object(db, "_VIEWER_HTML", root / "viewer.html"),
            )
            for item in patches:
                item.start()
                self.addCleanup(item.stop)

            account_id = db.insert_account(
                email="user@example.com",
                access_token="access-token",
                registration_password="openai-password",
                source_cdk="MAIL-CARD",
                codex_status="failed",
                twofa_status="pending",
            )
            self.assertTrue(
                db.update_account_2fa(
                    account_id,
                    status="failed",
                    error="TimeoutException: script timeout",
                )
            )
            row = db.get_account(account_id)

        self.assertEqual(row["access_token"], "access-token")
        self.assertEqual(row["registration_password"], "openai-password")
        self.assertEqual(row["source_cdk"], "MAIL-CARD")
        self.assertEqual(row["codex_status"], "failed")
        self.assertEqual(row["twofa_status"], "failed")
        self.assertEqual(row["twofa_error"], "TimeoutException: script timeout")
        self.assertIsNone(row["totp_secret"])

    def test_revoked_token_compare_and_clear_preserves_a_newer_token(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            accounts_path = root / "accounts.json"
            accounts_path.write_text("[]\\n", encoding="utf-8")
            patches = (
                patch.object(db, "_ACCOUNTS_JSON", accounts_path),
                patch.object(db, "_LEGACY_ACCOUNTS_JSON", root / "legacy.json"),
                patch.object(db, "_ACCOUNTS_TXT", root / "accounts.txt"),
                patch.object(db, "_TOKENS_TXT", root / "tokens.txt"),
                patch.object(db, "_VIEWER_HTML", root / "viewer.html"),
                patch.object(db, "_SQLITE_PATH", root / "turb.sqlite3"),
                patch.object(db, "_DEFAULT_SQLITE_PATH", root / "turb.sqlite3"),
                patch.object(db, "_SQLITE_READY", False),
                patch.object(db, "_SQLITE_READY_PATH", None),
            )
            for patcher in patches:
                patcher.start()
                self.addCleanup(patcher.stop)

            account_id = db.insert_account(
                email="user@example.com", access_token="new-token", totp_secret="NEW-TOTP",
                registration_password="new-password", codex_status="success",
            )
            self.assertFalse(db.clear_account_access_token_if_matches(account_id, expected_access_token="old-token"))
            row = db.get_account(account_id)

        self.assertEqual(row["access_token"], "new-token")
        self.assertEqual(row["totp_secret"], "NEW-TOTP")
        self.assertEqual(row["registration_password"], "new-password")
        self.assertEqual(row["codex_status"], "success")

    def test_revoked_token_compare_and_clear_clears_only_matching_token(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            accounts_path = root / "accounts.json"
            accounts_path.write_text("[]\\n", encoding="utf-8")
            patches = (
                patch.object(db, "_ACCOUNTS_JSON", accounts_path),
                patch.object(db, "_LEGACY_ACCOUNTS_JSON", root / "legacy.json"),
                patch.object(db, "_ACCOUNTS_TXT", root / "accounts.txt"),
                patch.object(db, "_TOKENS_TXT", root / "tokens.txt"),
                patch.object(db, "_VIEWER_HTML", root / "viewer.html"),
                patch.object(db, "_SQLITE_PATH", root / "turb.sqlite3"),
                patch.object(db, "_DEFAULT_SQLITE_PATH", root / "turb.sqlite3"),
                patch.object(db, "_SQLITE_READY", False),
                patch.object(db, "_SQLITE_READY_PATH", None),
            )
            for patcher in patches:
                patcher.start()
                self.addCleanup(patcher.stop)

            account_id = db.insert_account(
                email="user@example.com", access_token="revoked-token", totp_secret="NEW-TOTP",
                registration_password="new-password", codex_status="success",
            )
            self.assertTrue(db.clear_account_access_token_if_matches(account_id, expected_access_token="revoked-token"))
            row = db.get_account(account_id)
            export_rows = __import__("json").loads(accounts_path.read_text(encoding="utf-8"))
            self.assertEqual(export_rows[0]["access_token"], "")
            self.assertTrue(export_rows[0]["token_expired"])

        self.assertEqual(row["access_token"], "")
        self.assertTrue(row["token_expired"])
        self.assertIsNone(row["token_expires_at"])
        self.assertEqual(row["totp_secret"], "NEW-TOTP")
        self.assertEqual(row["registration_password"], "new-password")
        self.assertEqual(row["codex_status"], "success")

    def test_update_account_2fa_active_unarchives_archived_account(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            accounts_path = root / "accounts.json"
            accounts_path.write_text("[]\n", encoding="utf-8")
            patches = (
                patch.object(db, "_ACCOUNTS_JSON", accounts_path),
                patch.object(db, "_LEGACY_ACCOUNTS_JSON", root / "legacy.json"),
                patch.object(db, "_ACCOUNTS_TXT", root / "accounts.txt"),
                patch.object(db, "_TOKENS_TXT", root / "tokens.txt"),
                patch.object(db, "_VIEWER_HTML", root / "viewer.html"),
            )
            for item in patches:
                item.start()
                self.addCleanup(item.stop)

            account_id = db.insert_account(
                email="user@example.com",
                access_token="access-token",
                registration_password="openai-password",
                twofa_status="pending",
            )
            self.assertTrue(db.archive_account(account_id, True))
            self.assertTrue(
                db.update_account_2fa(
                    account_id,
                    status="active",
                    totp_secret="JBSWY3DPEHPK3PXP",
                )
            )
            row = db.get_account(account_id)

        self.assertFalse(row["archived"])
        self.assertIsNone(row["archived_at"])
        self.assertEqual(row["twofa_status"], "active")
        self.assertEqual(row["totp_secret"], "JBSWY3DPEHPK3PXP")

    def test_update_account_2fa_failure_keeps_archived_account(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            accounts_path = root / "accounts.json"
            accounts_path.write_text("[]\n", encoding="utf-8")
            patches = (
                patch.object(db, "_ACCOUNTS_JSON", accounts_path),
                patch.object(db, "_LEGACY_ACCOUNTS_JSON", root / "legacy.json"),
                patch.object(db, "_ACCOUNTS_TXT", root / "accounts.txt"),
                patch.object(db, "_TOKENS_TXT", root / "tokens.txt"),
                patch.object(db, "_VIEWER_HTML", root / "viewer.html"),
            )
            for item in patches:
                item.start()
                self.addCleanup(item.stop)

            account_id = db.insert_account(
                email="user@example.com",
                access_token="access-token",
                twofa_status="pending",
            )
            self.assertTrue(db.archive_account(account_id, True))
            self.assertTrue(
                db.update_account_2fa(
                    account_id,
                    status="failed",
                    error="TimeoutException: script timeout",
                )
            )
            row = db.get_account(account_id)

        self.assertTrue(row["archived"])
        self.assertTrue(row["archived_at"])
        self.assertEqual(row["twofa_status"], "failed")


if __name__ == "__main__":
    unittest.main()

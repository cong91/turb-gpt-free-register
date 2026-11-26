"""Offline regression coverage for personal-info history exports after 2FA changes.

Each test runs in a fresh interpreter with a temporary database and environment.
No project configuration is imported until the database and network guards exist.
"""
from __future__ import annotations

import functools
import http.client
import json
import os
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import tempfile
import unittest
import urllib.request
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

_TEST_FILE = Path(__file__).resolve()
_PROJECT_ROOT = _TEST_FILE.parent.parent
_CHILD = __name__ == "__main__" and len(sys.argv) >= 4 and sys.argv[1] == "--isolated"
_HEADERS = {"Origin": "http://localhost", "X-Auth-Code": "test-auth"}
_PASSWORD = "synthetic-password"
_OLD_TOTP = "SYNTHETICOLDTOTP"
_NEW_TOTP = "SYNTHETICNEWTOTP"
_TOKEN = "synthetic-access-token"
_ENDPOINTS = ("/api/accounts/personal-info/export", "/api/accounts/change-email/export")


def _isolated(test):
    @functools.wraps(test)
    def run(self):
        if _CHILD:
            return test(self)
        with tempfile.TemporaryDirectory(prefix="twofa-history-export-") as directory:
            root = Path(directory).resolve()
            self.assertFalse(root.is_relative_to(_PROJECT_ROOT))
            (root / "empty.env").write_text("", encoding="utf-8")
            keep = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PATH"}
            environment = {key: value for key, value in os.environ.items() if key.upper() in keep}
            environment.update({
                "TURB_ENV_FILE": str(root / "empty.env"),
                "HOME": str(root),
                "USERPROFILE": str(root),
                "APPDATA": str(root),
                "LOCALAPPDATA": str(root),
                "TEMP": str(root),
                "TMP": str(root),
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONNOUSERSITE": "1",
                "PYTHONUTF8": "1",
            })
            completed = subprocess.run(
                [sys.executable, "-B", "-s", str(_TEST_FILE), "--isolated", str(root), test.__name__],
                cwd=root, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=90,
                check=False,
            )
            self.assertEqual(
                completed.returncode, 0,
                f"Isolated contract {test.__name__} failed:\n{completed.stdout}{completed.stderr}",
            )
    return run


def _bootstrap(root: Path) -> None:
    import asyncio  # noqa: F401 - Windows asyncio subclasses subprocess.Popen at import.

    global _stack, _network_attempts, _database_rejections, _file_rejections, _process_attempts
    global _db, _app, _database

    root = root.resolve(strict=True)
    env_file = (root / "empty.env").resolve(strict=True)
    if root.is_relative_to(_PROJECT_ROOT) or env_file.read_bytes() != b"":
        raise RuntimeError("test bootstrap requires an empty env outside the project")
    if Path(os.environ["TURB_ENV_FILE"]).resolve() != env_file:
        raise RuntimeError("test bootstrap must use the isolated env file")
    if any(name == "config" or name.startswith("config.") for name in sys.modules):
        raise RuntimeError("project configuration was imported before isolation")

    _stack = ExitStack()
    _database = root / "turb.sqlite3"
    _network_attempts, _database_rejections, _file_rejections, _process_attempts = [], [], [], []
    real_connect = sqlite3.connect

    def isolated_connect(database, *args, **kwargs):
        try:
            target = Path(os.fsdecode(database)).resolve()
        except (TypeError, ValueError, OSError) as exc:
            _database_rejections.append("non-file database")
            raise AssertionError("non-file SQLite connections are forbidden") from exc
        if target != _database:
            _database_rejections.append(str(target))
            raise AssertionError("SQLite connection outside the temporary database")
        return real_connect(database, *args, **kwargs)

    def block_network(*_args, **_kwargs):
        _network_attempts.append("network or HTTP operation")
        raise AssertionError("network access is forbidden in this test")

    def deny_bind(sock, address):
        caller = sys._getframe(1)
        # urllib3 probes IPv6 support by attempting to bind ::1 at import.
        if (
            sock.family == socket.AF_INET6 and address == ("::1", 0)
            and caller.f_globals.get("__name__") == "urllib3.util.connection"
            and caller.f_code.co_name == "_has_ipv6"
        ):
            raise OSError("IPv6 probing is disabled in this test")
        return block_network(sock, address)

    def audit_file_access(event, args):
        if event != "open" or not isinstance(args[0], (str, bytes, os.PathLike)):
            return
        target = Path(os.fsdecode(args[0])).resolve()
        mode = args[1] if isinstance(args[1], str) else ""
        flags = args[2] if isinstance(args[2], int) else 0
        writing = any(char in mode for char in "wax+") or bool(
            flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        )
        if (writing and not target.is_relative_to(root)) or target == _PROJECT_ROOT / ".env":
            _file_rejections.append(str(target))
            raise AssertionError("file access outside the isolated test directory")

    def block_process(*_args, **_kwargs):
        _process_attempts.append("subprocess")
        raise AssertionError("subprocesses are forbidden in the isolated test")

    _stack.enter_context(patch.object(sqlite3, "connect", side_effect=isolated_connect))
    with closing(sqlite3.connect(_database)):
        pass
    for owner, name in (
        (socket.socket, "connect"), (socket.socket, "connect_ex"),
        (socket.socket, "send"), (socket.socket, "sendall"), (socket.socket, "sendto"),
        (socket.socket, "sendmsg"), (socket.socket, "listen"), (socket.socket, "accept"),
        (ssl.SSLSocket, "connect"), (ssl.SSLSocket, "connect_ex"),
        (socket, "create_connection"), (socket, "getaddrinfo"),
        (socket, "gethostbyname"), (socket, "gethostbyname_ex"),
        (http.client.HTTPConnection, "connect"), (http.client.HTTPSConnection, "connect"),
        (urllib.request, "urlopen"),
    ):
        if hasattr(owner, name):
            _stack.enter_context(patch.object(owner, name, side_effect=block_network))
    _stack.enter_context(patch.object(socket.socket, "bind", deny_bind))
    _stack.enter_context(patch.object(subprocess, "Popen", side_effect=block_process))
    sys.addaudithook(audit_file_access)

    import requests
    from curl_cffi import Curl
    from curl_cffi.aio import AsyncCurl
    from curl_cffi.requests import AsyncSession, Session

    for owner, name in (
        (requests.Session, "request"), (Session, "request"), (Session, "ws_connect"),
        (AsyncSession, "request"), (AsyncSession, "ws_connect"),
        (Curl, "perform"), (AsyncCurl, "add_handle"), (AsyncCurl, "socket_action"),
    ):
        if hasattr(owner, name):
            _stack.enter_context(patch.object(owner, name, side_effect=block_network))

    # env_loader consults app_state_db during config import.
    sys.path.insert(0, str(_PROJECT_ROOT))
    from core import app_state_db

    _stack.enter_context(patch.object(app_state_db, "APP_STATE_DB_PATH", _database))
    from core import db

    _db = db
    for name, value in {
        "_DATA_DIR": root,
        "_LEGACY_DATA_DIR": root / "legacy",
        "_LOG_DIR": root / "logs",
        "_SQLITE_PATH": _database,
        "_DEFAULT_SQLITE_PATH": _database,
        "_ACCOUNTS_JSON": root / "accounts.json",
        "_DEFAULT_ACCOUNTS_JSON": root / "accounts.json",
        "_ACCOUNTS_TXT": root / "accounts.txt",
        "_TOKENS_TXT": root / "tokens.txt",
        "_OUTLOOK_JSON": root / "outlook.json",
        "_DEFAULT_OUTLOOK_JSON": root / "outlook.json",
        "_OUTLOOK_TXT": root / "outlook.txt",
        "_GENERIC_API_EMAIL_JSON": root / "generic.json",
        "_GENERIC_API_EMAIL_TXT": root / "generic.txt",
        "_GMAIL_API_URL_EMAIL_JSON": root / "gmail.json",
        "_GMAIL_API_URL_EMAIL_TXT": root / "gmail.txt",
        "_JOBS_JSON": root / "jobs.json",
        "_DEFAULT_JOBS_JSON": root / "jobs.json",
        "_VIEWER_HTML": root / "viewer.html",
        "_DEFAULT_VIEWER_HTML": root / "viewer.html",
        "_CODEX_DIR": root / "codex_accounts",
        "_CODEX_AGENT_DIR": root / "codex_agent_accounts",
        "_LEGACY_CODEX_EXPORT_STATE": root / "legacy_codex.json",
        "_LEGACY_SQLITE": root / "legacy" / "registrations.db",
        "_LEGACY_OUTLOOK_JSON": root / "legacy" / "outlook.json",
        "_LEGACY_ACCOUNTS_JSON": root / "legacy" / "accounts.json",
        "_LEGACY_JOBS_JSON": root / "legacy" / "jobs.json",
        "_DOMAIN_EMAIL_JSON": root / "domain.json",
        "_SQLITE_READY": False,
        "_SQLITE_READY_PATH": None,
    }.items():
        _stack.enter_context(patch.object(db, name, value))
    _stack.enter_context(patch.object(db, "_schedule_static_viewer_refresh"))
    if db._active_sqlite_path().resolve() != _database:
        raise RuntimeError("account database was not redirected")

    from config import env_loader
    from webui.app import create_app

    if env_loader.env_path().resolve() != env_file:
        raise RuntimeError("project configuration did not use the isolated env")
    _app = create_app(auth_code="test-auth")
    _app.config["TESTING"] = True


def tearDownModule():
    if not _CHILD:
        return
    try:
        if _network_attempts or _database_rejections or _file_rejections or _process_attempts:
            raise AssertionError(
                "isolated test attempted forbidden access: "
                f"network={_network_attempts}, databases={_database_rejections}, "
                f"files={_file_rejections}, processes={_process_attempts}"
            )
    finally:
        _stack.close()


class TwofaHistoryExportSafetyTests(unittest.TestCase):
    def setUp(self):
        if _CHILD:
            self.client = _app.test_client()

    def _account(self, email, *, with_totp=True):
        return _db.insert_account(
            email=email, access_token=_TOKEN, registration_password=_PASSWORD,
            totp_secret=_OLD_TOTP if with_totp else None,
            twofa_status="active" if with_totp else "disabled",
        )

    def _history(self, batch_id, mode, account_id, email, *, evidence=None):
        result = {"account_id": account_id, "email": email, "change_status": "success"}
        if evidence is not None:
            result.update(evidence)
        return _db.save_personal_info_change_batch(batch_id, mode, [result])

    @staticmethod
    def _complete_evidence():
        return {
            "persisted": True,
            "access_token_saved": True,
            "security_cleanup_required": True,
            "security_cleanup": {
                "status": "complete", "passkeys_removed": True,
                "logout_all_confirmed": True, "removed_count": 0,
            },
        }

    def _begin_change(self, account_id, email, *, owner="synthetic-rotation-owner", resume=False):
        account = _db.get_account(account_id)
        generation = _db.begin_twofa_change(
            account_id, owner_id=owner, expected_email=email,
            expected_totp_secret=str(account.get("totp_secret") or ""),
            expected_generation=account.get("twofa_generation"),
            registration_password=_PASSWORD, resume_after_remote_disable=resume,
        )
        self.assertIsInstance(generation, str)
        return {
            "owner": owner,
            "generation": generation,
            "email": email,
            "old_secret": str(account.get("totp_secret") or ""),
        }

    def _persist_cleanup(self, account_id, claim, *, stage="pending", cleanup_owner="synthetic-cleanup-owner"):
        self.assertTrue(_db.update_account_2fa(
            account_id, status="active", totp_secret=_NEW_TOTP,
            security_cleanup={"status": "pending", "access_token_saved": True},
            claim_owner_id=cleanup_owner, access_token=_TOKEN,
            rotation_owner_id=claim["owner"], expected_email=claim["email"],
            expected_totp_secret=claim["old_secret"], expected_generation=claim["generation"],
        ))
        cleanup_claim = {
            "owner": cleanup_owner, "email": claim["email"],
            "totp_secret": _NEW_TOTP, "generation": claim["generation"],
        }
        if stage != "pending":
            if stage in {"passkeys_removed", "logout_submitted"}:
                self.assertTrue(_db.update_twofa_security_cleanup(
                    account_id, status="passkeys_removed", passkeys_removed=True,
                    claim_owner_id=cleanup_owner, **self._cleanup_call_fence(cleanup_claim),
                ))
            if stage in {"passkey_submitted", "logout_submitted", "uncertain"}:
                self.assertTrue(_db.update_twofa_security_cleanup(
                    account_id, status=stage, passkeys_removed=stage == "logout_submitted",
                    claim_owner_id=cleanup_owner, **self._cleanup_call_fence(cleanup_claim),
                ))
        return cleanup_claim

    def _cleanup_call_fence(self, claim):
        return {
            "expected_email": claim["email"], "expected_totp_secret": claim["totp_secret"],
            "expected_generation": claim["generation"],
        }

    def _complete_cleanup(self, account_id):
        claim = self._persist_cleanup(account_id, self._begin_change(
            account_id, _db.get_account(account_id)["email"],
        ))
        fence = self._cleanup_call_fence(claim)
        for stage in ("passkeys_removed", "logout_submitted"):
            self.assertTrue(_db.update_twofa_security_cleanup(
                account_id, status=stage, passkeys_removed=True,
                claim_owner_id=claim["owner"], **fence,
            ))
        self.assertTrue(_db.complete_twofa_security_cleanup(
            account_id, expected_access_token=_TOKEN, removed_count=0,
            claim_owner_id=claim["owner"], **fence,
        ))

    def _assert_rejected(self, batch_id):
        batch = _db.get_personal_info_change_batch(batch_id)
        status = 409 if batch["exportable_count"] else 400
        for endpoint in _ENDPOINTS:
            with self.subTest(endpoint=endpoint):
                response = self.client.post(endpoint, json={"batch_id": batch_id}, headers=_HEADERS)
                self.assertEqual(response.status_code, status, response.get_data(as_text=True))
                self.assertFalse(response.get_json()["ok"])
                for secret in (_PASSWORD, _OLD_TOTP, _NEW_TOTP, _TOKEN):
                    self.assertNotIn(secret, response.get_data(as_text=True))
        with self.subTest(boundary="resolved rows"):
            self.assertEqual(_db.get_personal_info_change_export_rows(batch_id), [])

    def _assert_exported(self, batch_id, email, totp):
        for endpoint in _ENDPOINTS:
            with self.subTest(endpoint=endpoint):
                response = self.client.post(endpoint, json={"batch_id": batch_id}, headers=_HEADERS)
                self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
                self.assertEqual(response.mimetype, "text/plain")
                self.assertEqual(response.get_data(as_text=True), f"{email} | {_PASSWORD} | {totp}\n")
                self.assertIn("no-store", response.headers["Cache-Control"])

    @_isolated
    def test_later_disabled_enrollment_failure_blocks_password_and_email_history(self):
        for mode in ("password", "email"):
            for previous_cleanup in (False, True):
                with self.subTest(mode=mode, previous_cleanup=previous_cleanup):
                    email = f"{mode}-{previous_cleanup}@example.invalid"
                    account_id = self._account(email)
                    if previous_cleanup:
                        self._complete_cleanup(account_id)
                    batch_id = f"{mode}-{previous_cleanup}"
                    batch = self._history(batch_id, mode, account_id, email)
                    self.assertEqual(batch["exportable_count"], 1)
                    self._assert_exported(batch_id, email, _NEW_TOTP if previous_cleanup else _OLD_TOTP)

                    claim = self._begin_change(account_id, email)
                    self.assertTrue(_db.update_account_2fa(
                        account_id, status="failed", totp_secret=None,
                        error="remote 2FA disabled; replacement failed: enrollment not started",
                        activation_not_submitted=True, rotation_owner_id=claim["owner"],
                        expected_email=claim["email"], expected_totp_secret=claim["old_secret"],
                        expected_generation=claim["generation"],
                    ))
                    current = _db.get_account(account_id)
                    self.assertEqual(current["twofa_status"], "failed")
                    self.assertFalse(current["totp_secret"])
                    self.assertIs(current["twofa_activation_not_submitted"], True)
                    self.assertNotIn("twofa_change_in_flight", current)
                    if previous_cleanup:
                        self.assertEqual(current["twofa_security_cleanup"]["status"], "complete")
                    else:
                        self.assertNotIn("twofa_security_cleanup", current)
                    # The persisted count is historical; the route must reject the now-unsafe row.
                    self.assertEqual(_db.get_personal_info_change_batch(batch_id)["exportable_count"], 1)
                    self._assert_rejected(batch_id)

    @_isolated
    def test_in_flight_and_unfinished_current_cleanup_block_older_history(self):
        stages = ("in-flight", "pending", "passkey_submitted", "passkeys_removed", "logout_submitted", "uncertain")
        for mode in ("password", "email"):
            for stage in stages:
                with self.subTest(mode=mode, stage=stage):
                    email = f"{mode}-{stage}@example.invalid"
                    account_id = self._account(email)
                    batch_id = f"{mode}-{stage}"
                    self.assertEqual(self._history(batch_id, mode, account_id, email)["exportable_count"], 1)
                    claim = self._begin_change(account_id, email)
                    if stage != "in-flight":
                        cleanup_claim = self._persist_cleanup(account_id, claim, stage=stage)
                        if stage in {"pending", "passkeys_removed"}:
                            self.assertTrue(_db.release_twofa_security_cleanup_claim(
                                account_id, owner_id=cleanup_claim["owner"],
                                **self._cleanup_call_fence(cleanup_claim),
                            ))
                        self.assertIs(
                            _db.has_twofa_security_cleanup_claim(account_id),
                            stage not in {"pending", "passkeys_removed"},
                        )
                        self.assertEqual(_db.get_account(account_id)["twofa_security_cleanup"]["status"], stage)
                    else:
                        self.assertIs(_db.get_account(account_id)["twofa_change_in_flight"], True)
                    self.assertEqual(_db.get_personal_info_change_batch(batch_id)["exportable_count"], 1)
                    self._assert_rejected(batch_id)

    @_isolated
    def test_pending_twofa_status_blocks_older_password_and_email_history(self):
        for mode in ("password", "email"):
            with self.subTest(mode=mode):
                email = f"pending-status-{mode}@example.invalid"
                account_id = self._account(email, with_totp=False)
                batch_id = f"pending-status-{mode}"
                self.assertEqual(self._history(batch_id, mode, account_id, email)["exportable_count"], 1)
                self.assertTrue(_db.update_account_2fa(account_id, status="pending", totp_secret=None))
                current = _db.get_account(account_id)
                self.assertEqual(current["twofa_status"], "pending")
                self.assertFalse(current["totp_secret"])
                self.assertNotIn("twofa_change_in_flight", current)
                self.assertNotIn("twofa_security_cleanup", current)
                self._assert_rejected(batch_id)

    @_isolated
    def test_cleanup_claim_blocks_history_even_with_complete_current_cleanup(self):
        for claim_location in ("both", "table-only", "payload-only"):
            with self.subTest(claim_location=claim_location):
                email = f"{claim_location}@example.invalid"
                account_id = self._account(email)
                batch_id = f"claim-{claim_location}"
                self.assertEqual(self._history(batch_id, "password", account_id, email)["exportable_count"], 1)
                self._persist_cleanup(
                    account_id, self._begin_change(account_id, email),
                    cleanup_owner="synthetic-claim-owner",
                )
                # Model a torn/stale snapshot, so cleanup itself does not mask the claim check.
                with closing(sqlite3.connect(_database)) as connection, connection:
                    payload = json.loads(connection.execute(
                        "SELECT payload FROM accounts WHERE id=?", (account_id,),
                    ).fetchone()[0])
                    payload["twofa_security_cleanup"] = {
                        "status": "complete", "passkeys_removed": True,
                        "logout_all_confirmed": True, "removed_count": 0, "access_token_saved": True,
                    }
                    if claim_location == "table-only":
                        payload.pop("twofa_cleanup_claim_hash")
                    if claim_location == "payload-only":
                        connection.execute("DELETE FROM twofa_security_cleanup_claims WHERE account_id=?", (account_id,))
                    connection.execute(
                        "UPDATE accounts SET payload=? WHERE id=?", (json.dumps(payload), account_id),
                    )
                self.assertEqual(_db.get_account(account_id)["twofa_security_cleanup"]["status"], "complete")
                self.assertTrue(_db.has_twofa_security_cleanup_claim(account_id))
                self._assert_rejected(batch_id)

    @_isolated
    def test_twofa_history_without_complete_evidence_is_not_counted_or_exported(self):
        email = "missing-evidence@example.invalid"
        account_id = self._account(email)
        self._complete_cleanup(account_id)
        complete = self._complete_evidence()
        cases = {
            "no-evidence": {},
            "no-required-marker": {key: value for key, value in complete.items() if key != "security_cleanup_required"},
            "no-cleanup": {key: value for key, value in complete.items() if key != "security_cleanup"},
            "no-token-proof": {key: value for key, value in complete.items() if key != "access_token_saved"},
            "incomplete-cleanup": {**complete, "security_cleanup": {
                "status": "complete", "passkeys_removed": True,
                "logout_all_confirmed": False, "removed_count": 0,
            }},
        }
        for name, evidence in cases.items():
            with self.subTest(evidence=name):
                batch_id = f"twofa-{name}"
                batch = self._history(batch_id, "twofa", account_id, email, evidence=evidence)
                self.assertEqual(batch["exportable_count"], 0)
                self.assertEqual(_db.get_personal_info_change_batch(batch_id)["exportable_count"], 0)
                self._assert_rejected(batch_id)

    @_isolated
    def test_twofa_history_without_current_cleanup_cannot_export(self):
        email = "missing-current-cleanup@example.invalid"
        account_id = self._account(email)
        batch_id = "missing-current-cleanup"
        self._history(batch_id, "twofa", account_id, email, evidence=self._complete_evidence())
        current = _db.get_account(account_id)
        self.assertEqual(current["twofa_status"], "active")
        self.assertEqual(current["totp_secret"], _OLD_TOTP)
        self.assertNotIn("twofa_security_cleanup", current)
        self._assert_rejected(batch_id)

    @_isolated
    def test_twofa_history_without_current_cleanup_is_not_counted(self):
        email = "uncounted-missing-cleanup@example.invalid"
        account_id = self._account(email)
        batch_id = "uncounted-missing-cleanup"
        batch = self._history(batch_id, "twofa", account_id, email, evidence=self._complete_evidence())
        self.assertNotIn("twofa_security_cleanup", _db.get_account(account_id))
        self.assertEqual(batch["exportable_count"], 0, "missing current cleanup must not count as exportable")
        self.assertEqual(_db.get_personal_info_change_batch(batch_id)["exportable_count"], 0)

    @_isolated
    def test_complete_twofa_history_and_current_cleanup_export_active_totp(self):
        email = "complete-twofa@example.invalid"
        account_id = self._account(email)
        self._complete_cleanup(account_id)
        batch_id = "complete-twofa"
        batch = self._history(batch_id, "twofa", account_id, email, evidence=self._complete_evidence())
        self.assertEqual(batch["exportable_count"], 1)
        self.assertEqual([row["id"] for row in _db.get_personal_info_change_export_rows(batch_id)], [account_id])
        self._assert_exported(batch_id, email, _NEW_TOTP)

    @_isolated
    def test_complete_cleanup_requires_current_active_totp_for_all_history_modes(self):
        for mode in ("password", "email", "twofa"):
            for status, secret in (("active", None), ("disabled", _NEW_TOTP)):
                with self.subTest(mode=mode, status=status):
                    email = f"missing-active-factor-{mode}-{status}@example.invalid"
                    account_id = self._account(email)
                    self._complete_cleanup(account_id)
                    batch_id = f"missing-active-factor-{mode}-{status}"
                    evidence = self._complete_evidence() if mode == "twofa" else None
                    self.assertEqual(self._history(batch_id, mode, account_id, email, evidence=evidence)["exportable_count"], 1)
                    # Model a corrupt externally written row; fenced writers reject this change.
                    with closing(sqlite3.connect(_database)) as connection, connection:
                        payload = json.loads(connection.execute(
                            "SELECT payload FROM accounts WHERE id=?", (account_id,),
                        ).fetchone()[0])
                        payload.update(twofa_status=status, totp_secret=secret)
                        connection.execute(
                            "UPDATE accounts SET payload=? WHERE id=?", (json.dumps(payload), account_id),
                        )
                    current = _db.get_account(account_id)
                    self.assertEqual(current["twofa_security_cleanup"]["status"], "complete")
                    self.assertEqual(current["twofa_status"], status)
                    self.assertEqual(current["totp_secret"], secret)
                    self._assert_rejected(batch_id)

    @_isolated
    def test_non_twofa_history_without_any_totp_still_exports(self):
        for mode in ("password", "email"):
            with self.subTest(mode=mode):
                email = f"never-twofa-{mode}@example.invalid"
                account_id = self._account(email, with_totp=False)
                batch_id = f"never-twofa-{mode}"
                batch = self._history(batch_id, mode, account_id, email)
                current = _db.get_account(account_id)
                self.assertEqual(current["twofa_status"], "disabled")
                self.assertFalse(current["totp_secret"])
                self.assertNotIn("twofa_security_cleanup", current)
                self.assertEqual(batch["exportable_count"], 1)
                self.assertEqual([row["id"] for row in _db.get_personal_info_change_export_rows(batch_id)], [account_id])
                self._assert_exported(batch_id, email, "")

    @_isolated
    def test_mixed_safe_and_unsafe_history_rejects_the_entire_download(self):
        safe_email = "mixed-safe@example.invalid"
        safe_id = self._account(safe_email, with_totp=False)
        unsafe_id = self._account("mixed-unsafe@example.invalid")
        batch_id = "mixed-batch"
        batch = _db.save_personal_info_change_batch(batch_id, "password", [
            {"account_id": safe_id, "email": safe_email, "change_status": "success"},
            {"account_id": unsafe_id, "email": "mixed-unsafe@example.invalid", "change_status": "success"},
        ])
        self.assertEqual(batch["exportable_count"], 2)
        self._begin_change(unsafe_id, "mixed-unsafe@example.invalid")
        self.assertEqual([row["id"] for row in _db.get_personal_info_change_export_rows(batch_id)], [safe_id])
        for endpoint in _ENDPOINTS:
            with self.subTest(endpoint=endpoint):
                response = self.client.post(endpoint, json={"batch_id": batch_id}, headers=_HEADERS)
                self.assertEqual(response.status_code, 409, response.get_json())
                self.assertFalse(response.get_json()["ok"])
                self.assertNotIn(safe_email, response.get_data(as_text=True))
                self.assertNotIn(_PASSWORD, response.get_data(as_text=True))

    @_isolated
    def test_account_that_becomes_eligible_does_not_expand_frozen_export_set(self):
        eligible_email = "frozen-safe@example.invalid"
        eligible_id = self._account(eligible_email, with_totp=False)
        blocked_email = "frozen-blocked@example.invalid"
        blocked_id = self._account(blocked_email)

        def set_factor_state(status, secret):
            with closing(sqlite3.connect(_database)) as connection, connection:
                stored = connection.execute(
                    "SELECT payload FROM accounts WHERE id=?", (blocked_id,),
                ).fetchone()
                payload = json.loads(stored[0])
                payload["twofa_status"] = status
                payload["totp_secret"] = secret
                connection.execute(
                    "UPDATE accounts SET status=?, payload=? WHERE id=?",
                    (status, json.dumps(payload), blocked_id),
                )

        set_factor_state("failed", None)
        batch_id = "frozen-export-set"
        batch = _db.save_personal_info_change_batch(batch_id, "password", [
            {"account_id": eligible_id, "email": eligible_email, "change_status": "success"},
            {"account_id": blocked_id, "email": blocked_email, "change_status": "success"},
        ])
        self.assertEqual(batch["exportable_count"], 1)

        set_factor_state("disabled", None)

        self.assertEqual(
            [row["id"] for row in _db.get_personal_info_change_export_rows(batch_id)],
            [eligible_id],
        )
        self._assert_exported(batch_id, eligible_email, "")

    @_isolated
    def test_claim_started_while_export_content_is_built_waits_for_export_snapshot(self):
        email = "snapshot-lock@example.invalid"
        account_id = self._account(email, with_totp=False)
        batch_id = "snapshot-lock"
        batch = self._history(batch_id, "password", account_id, email)
        original_line = _db.account_line
        line_started = threading.Event()
        allow_line = threading.Event()
        claim_started = threading.Event()
        claim_done = threading.Event()
        errors = []
        output = []

        def slow_line(row, format_name=None):
            line_started.set()
            if not allow_line.wait(timeout=5):
                raise TimeoutError("export line gate timed out")
            return original_line(row, format_name)

        def build_export():
            try:
                output.append(store.export_snapshot(batch_id, expected_revision=batch["export_revision"]))
            except Exception as exc:  # pragma: no cover - reported in the main thread.
                errors.append(exc)

        claim_state = {"expected_generation": _db.get_account(account_id).get("twofa_generation")}

        def claim_account():
            try:
                claim_started.set()
                claim_state["value"] = _db.claim_twofa_change(
                    email=email,
                    owner_id="snapshot-claim-owner",
                    expected_account_id=account_id,
                    expected_totp_secret="",
                    expected_generation=claim_state["expected_generation"],
                    registration_password=_PASSWORD,
                )
            except Exception as exc:  # pragma: no cover - reported in the main thread.
                errors.append(exc)
            finally:
                claim_done.set()

        with patch.object(_db, "account_line", side_effect=slow_line):
            store = _db._personal_info_change_store()
            store._account_line = slow_line
            export_thread = threading.Thread(target=build_export)
            export_thread.start()
            self.assertTrue(line_started.wait(timeout=5), "export never reached line assembly")
            claim_thread = threading.Thread(target=claim_account)
            claim_thread.start()
            self.assertTrue(claim_started.wait(timeout=5))
            self.assertFalse(claim_done.wait(timeout=0.1), "claim passed the export writer lock")
            allow_line.set()
            export_thread.join(timeout=5)
            claim_thread.join(timeout=5)

        self.assertFalse(export_thread.is_alive())
        self.assertFalse(claim_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(output, [(1, f"{email} | {_PASSWORD} | \n")])
        self.assertTrue(claim_state.get("value"))
        self.assertTrue(_db.release_twofa_change(
            account_id,
            owner_id="snapshot-claim-owner",
            expected_email=email,
            expected_totp_secret="",
            expected_generation=claim_state["value"]["generation"],
        ))

    @_isolated
    def test_export_requires_authentication_and_same_origin(self):
        email = "authenticated-export@example.invalid"
        account_id = self._account(email, with_totp=False)
        batch_id = "authenticated-export"
        self._history(batch_id, "password", account_id, email)
        for endpoint in _ENDPOINTS:
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.client.post(endpoint, json={"batch_id": batch_id}).status_code, 401)
                response = self.client.post(
                    endpoint, json={"batch_id": batch_id},
                    headers={"Origin": "https://attacker.invalid", "X-Auth-Code": "test-auth"},
                )
                self.assertEqual(response.status_code, 403)
                self.assertNotIn(_PASSWORD, response.get_data(as_text=True))
        self._assert_exported(batch_id, email, "")


if __name__ == "__main__":
    if _CHILD:
        _bootstrap(Path(sys.argv[2]))
        unittest.main(argv=[sys.argv[0], f"TwofaHistoryExportSafetyTests.{sys.argv[3]}", "-v"])
    else:
        unittest.main()

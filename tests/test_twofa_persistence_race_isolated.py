"""Isolated SQLite contracts for owner-fenced 2FA persistence.

The parent imports no project modules. Children guard files, SQLite, networking,
and native curl before importing the project; only this script's workers run.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from contextlib import closing
from pathlib import Path

FILE = Path(__file__).resolve()
PROJECT = FILE.parent.parent
CHILD = len(sys.argv) > 2 and sys.argv[1] in {"--contract", "--worker"}


def _environment(root: Path) -> dict[str, str]:
    keep = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PATH"}
    env = {key: value for key, value in os.environ.items() if key.upper() in keep}
    env.update({"TURB_ENV_FILE": str(root / "empty.env"), "HOME": str(root), "USERPROFILE": str(root),
                "APPDATA": str(root), "LOCALAPPDATA": str(root), "TEMP": str(root), "TMP": str(root),
                "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "PYTHONUTF8": "1"})
    return env


def _bootstrap(root: Path):
    root = root.resolve(strict=True)
    if root.is_relative_to(PROJECT) or (root / "empty.env").read_bytes() != b"":
        raise RuntimeError("requires an empty environment outside the project")
    if Path(os.environ["TURB_ENV_FILE"]).resolve() != root / "empty.env":
        raise RuntimeError("incorrect environment file")
    if any(name == "config" or name.startswith("config.") or name == "core" or name.startswith("core.")
           for name in sys.modules):
        raise RuntimeError("project imported before guards")
    database = root / "turb.sqlite3"
    violations = []
    real_connect = sqlite3.connect
    real_popen = subprocess.Popen

    def deny(*_args, **_kwargs):
        violations.append("network")
        raise AssertionError("network forbidden")

    def bind(sock, address):
        caller = sys._getframe(1)
        if (sock.family == socket.AF_INET6 and address == ("::1", 0)
            and caller.f_globals.get("__name__") == "urllib3.util.connection"
            and caller.f_code.co_name == "_has_ipv6"):
            raise OSError("IPv6 probing disabled")
        return deny(sock, address)

    def guarded_connect(path, *args, **kwargs):
        try:
            target = Path(os.fsdecode(path)).resolve()
        except (TypeError, ValueError, OSError) as exc:
            violations.append("database")
            raise AssertionError("only temporary database allowed") from exc
        if target != database:
            violations.append("database")
            raise AssertionError("only temporary database allowed")
        conn = real_connect(path, *args, **kwargs)
        def authorize(operation, *_args):
            if operation in {sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH}:
                violations.append("attach")
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        conn.set_authorizer(authorize)
        return conn

    def audit(event, args):
        if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
            target = Path(os.fsdecode(args[0])).resolve()
            mode = args[1] if isinstance(args[1], str) else ""
            flags = args[2] if isinstance(args[2], int) else 0
            writing = any(char in mode for char in "wax+") or bool(
                flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            if (writing and not target.is_relative_to(root)) or target == PROJECT / ".env":
                violations.append("file")
                raise AssertionError("file outside temporary directory")

    class GuardedPopen(real_popen):
        def __init__(self, *args, **kwargs):
            argv = args[0] if args else kwargs.get("args")
            if not (isinstance(argv, list) and len(argv) == 6 and Path(argv[0]).resolve() == Path(sys.executable).resolve()
                    and argv[1:4] == ["-B", str(FILE), "--worker"] and Path(argv[4]).resolve() == root
                    and Path(kwargs.get("cwd", "")).resolve() == root and kwargs.get("env") == _environment(root)):
                violations.append("process")
                raise AssertionError("external subprocess forbidden")
            super().__init__(*args, **kwargs)

    sqlite3.connect = guarded_connect
    for owner, name in ((socket.socket, "connect"), (socket.socket, "connect_ex"), (socket.socket, "send"),
                        (socket.socket, "sendall"), (socket.socket, "sendto"), (socket.socket, "sendmsg"),
                        (socket.socket, "listen"), (socket.socket, "accept"), (ssl.SSLSocket, "connect"),
                        (ssl.SSLSocket, "connect_ex"), (socket, "create_connection"), (socket, "getaddrinfo"),
                        (socket, "gethostbyname"), (socket, "gethostbyname_ex"),
                        (http.client.HTTPConnection, "connect"), (http.client.HTTPSConnection, "connect"),
                        (urllib.request, "urlopen")):
        if hasattr(owner, name):
            setattr(owner, name, deny)
    socket.socket.bind = bind
    subprocess.Popen = GuardedPopen
    sys.addaudithook(audit)
    import requests
    from curl_cffi import Curl
    from curl_cffi.aio import AsyncCurl
    from curl_cffi.requests import AsyncSession, Session
    for owner, name in ((requests.Session, "request"), (Session, "request"), (Session, "ws_connect"),
                        (AsyncSession, "request"), (AsyncSession, "ws_connect"), (Curl, "perform"),
                        (AsyncCurl, "add_handle"), (AsyncCurl, "socket_action")):
        if hasattr(owner, name):
            setattr(owner, name, deny)
    sys.path.insert(0, str(PROJECT))
    from core import app_state_db
    app_state_db.APP_STATE_DB_PATH = database
    from core import db
    for name, value in {
        "_DATA_DIR": root, "_LOG_DIR": root / "logs", "_SQLITE_PATH": database, "_DEFAULT_SQLITE_PATH": database,
        "_ACCOUNTS_JSON": root / "accounts.json", "_DEFAULT_ACCOUNTS_JSON": root / "accounts.json",
        "_ACCOUNTS_TXT": root / "accounts.txt", "_TOKENS_TXT": root / "tokens.txt",
        "_OUTLOOK_JSON": root / "outlook.json", "_DEFAULT_OUTLOOK_JSON": root / "outlook.json",
        "_OUTLOOK_TXT": root / "outlook.txt", "_GENERIC_API_EMAIL_JSON": root / "generic.json",
        "_GENERIC_API_EMAIL_TXT": root / "generic.txt", "_GMAIL_API_URL_EMAIL_JSON": root / "gmail.json",
        "_GMAIL_API_URL_EMAIL_TXT": root / "gmail.txt", "_JOBS_JSON": root / "jobs.json",
        "_DEFAULT_JOBS_JSON": root / "jobs.json", "_VIEWER_HTML": root / "viewer.html",
        "_CODEX_DIR": root / "codex", "_CODEX_AGENT_DIR": root / "agent", "_DOMAIN_EMAIL_JSON": root / "domain.json",
        "_LEGACY_SQLITE": root / "legacy.db", "_LEGACY_ACCOUNTS_JSON": root / "old_accounts.json",
        "_LEGACY_OUTLOOK_JSON": root / "old_outlook.json", "_LEGACY_JOBS_JSON": root / "old_jobs.json",
        "_LEGACY_CODEX_EXPORT_STATE": root / "old_codex.json", "_SQLITE_READY": False, "_SQLITE_READY_PATH": None,
    }.items():
        setattr(db, name, value)
    db._schedule_static_viewer_refresh = lambda *_args, **_kwargs: None
    if db._active_sqlite_path().resolve() != database:
        raise RuntimeError("SQLite isolation failed")
    return db, violations


class IsolatedTwofaPersistenceTests(unittest.TestCase):
    def test_guarded_contracts(self):
        with tempfile.TemporaryDirectory(prefix="twofa-persistence-") as folder:
            root = Path(folder).resolve()
            self.assertFalse(root.is_relative_to(PROJECT))
            (root / "empty.env").write_text("", encoding="utf-8")
            result = subprocess.run([sys.executable, "-B", str(FILE), "--contract", str(root)],
                                    cwd=root, env=_environment(root), capture_output=True, text=True,
                                    encoding="utf-8", timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


def _claim(db, account_id, email="one@example.invalid", owner="owner", secret="OLD", generation=None):
    return db.claim_twofa_change(email=email, owner_id=owner, expected_account_id=account_id,
                                 expected_totp_secret=secret, expected_generation=generation,
                                 registration_password="password")


def _contracts(root: Path):
    db, violations = _bootstrap(root)
    for path in (PROJECT / "core" / "db.py", PROJECT / "core" / "twofa_persistence.py",
                 PROJECT / "core" / "browser_twofa_change.py", PROJECT / "core" / "twofa_change_cleanup.py"):
        compile(path.read_bytes(), str(path), "exec")
    account_id = db.insert_account(email="one@example.invalid", access_token="old-token",
                                   registration_password="password", totp_secret="OLD", twofa_status="active")
    snapshot = db._load_accounts()
    claim = _claim(db, account_id)
    assert claim and claim["account_id"] == account_id
    snapshot[0]["note"] = "stale"
    try:
        db._save_accounts(snapshot)
    except RuntimeError:
        pass
    else:
        raise AssertionError("stale snapshot overwrote claim")
    gen = claim["generation"]
    assert not db.release_twofa_change(account_id, owner_id="other", expected_email="one@example.invalid",
                                       expected_totp_secret="OLD", expected_generation=gen)
    assert db.update_account_2fa(account_id, status="active", totp_secret="NEW", registration_password="password",
                                  rotation_owner_id="owner", expected_email="one@example.invalid",
                                  expected_totp_secret="OLD", expected_generation=gen,
                                  claim_owner_id="cleanup", access_token="browser-token",
                                  security_cleanup={"status": "pending", "access_token_saved": True})
    assert not db.update_account_2fa(account_id, status="failed", totp_secret=None)
    assert not db.update_account_login_credentials(account_id, password="password", totp_secret="OLD")
    old_token_snapshot = {"token_generation": None}
    for stage in ("passkeys_removed", "logout_submitted"):
        assert db.update_twofa_security_cleanup(account_id, status=stage, passkeys_removed=True,
                                                claim_owner_id="cleanup", expected_email="one@example.invalid",
                                                expected_totp_secret="NEW", expected_generation=gen)
    row = db.get_account(account_id)
    assert row["access_token"] == "" and row["token_expired"] is True
    assert not db.update_account_access_token(account_id, access_token="stale", expected_email="one@example.invalid",
                                              expected_token_generation=old_token_snapshot["token_generation"])
    assert db.complete_twofa_security_cleanup(account_id, expected_access_token="browser-token", removed_count=0,
                                              claim_owner_id="cleanup", expected_email="one@example.invalid",
                                              expected_totp_secret="NEW", expected_generation=gen)
    assert not db.update_account_2fa(account_id, status="failed", totp_secret=None)
    assert db.get_account(account_id)["totp_secret"] == "NEW"
    token_snapshot = db.get_account_token_snapshot(account_id, expected_email="one@example.invalid")
    assert token_snapshot is not None
    assert db.update_account_access_token(account_id, access_token="fresh", expected_email="one@example.invalid",
                                          expected_token_generation=token_snapshot["token_generation"])
    assert not db.update_account_access_token(account_id, access_token="stale", expected_email="one@example.invalid",
                                              expected_token_generation=token_snapshot["token_generation"])
    missing_id = db.insert_account(email="plain@example.invalid", access_token="token", twofa_status="disabled")
    batch = db.save_personal_info_change_batch("plain", "password", [
        {"account_id": missing_id, "email": "plain@example.invalid", "change_status": "success"}])
    assert batch["exportable_count"] == 1 and len(db.get_personal_info_change_export_rows("plain")) == 1
    assert db.update_account_2fa(missing_id, status="pending", totp_secret=None)
    assert db.get_personal_info_change_export_rows("plain") == []
    incomplete = db.save_personal_info_change_batch("missing", "twofa", [{
        "account_id": missing_id, "change_status": "success", "persisted": True, "access_token_saved": True,
        "security_cleanup_required": True, "security_cleanup": {"status": "complete", "passkeys_removed": True,
                                                                  "logout_all_confirmed": True, "removed_count": 0}}])
    assert incomplete["exportable_count"] == 0
    # Competing processes both observed a missing email; exactly one may create and claim it.
    workers = [subprocess.Popen([sys.executable, "-B", str(FILE), "--worker", str(root), str(index)],
                                cwd=root, env=_environment(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8") for index in range(2)]
    results = []
    for worker in workers:
        stdout, stderr = worker.communicate(timeout=30)
        assert worker.returncode == 0, stderr
        results.append(json.loads(stdout))
    assert sum(bool(result) for result in results) == 1, results
    _credential_contracts(db, root)
    with closing(sqlite3.connect(root / "turb.sqlite3")) as conn:
        assert conn.execute("SELECT count(*) FROM accounts WHERE email=? COLLATE NOCASE", ("race@example.invalid",)).fetchone()[0] == 1
    assert not violations, violations


def _credential_contracts(db, root: Path):
    from core import twofa_change_cleanup, twofa_persistence

    email, password, old_totp = "credential-user@example.invalid", "synthetic-password-value", "SYNTHETICTOTP"
    account_id = db.insert_account(email=email, access_token="token", registration_password=password,
                                   totp_secret=old_totp, twofa_status="active",
                                   extra={"registration_password": password})
    initial = db.get_account(account_id)["credential_generation"]
    assert len(initial) == 32 and int(initial, 16) >= 0
    assert db.update_account_note(account_id, "metadata only")
    assert db.get_account(account_id)["credential_generation"] == initial
    assert db.update_account_password(account_id, password=password)
    assert db.get_account(account_id)["credential_generation"] == initial
    for invalid in ([], {}, None, 1):
        assert not db.update_account_2fa(account_id, status="active", totp_secret="NEW",
                                         security_cleanup={"status": invalid})

    original_hash = twofa_persistence._owner_hash
    hashed_inputs = []
    def trace_owner_hash(value):
        hashed_inputs.append(value)
        return original_hash(value)
    twofa_persistence._owner_hash = trace_owner_hash
    try:
        claim = db.claim_twofa_change(email=email, owner_id="owner-fixture", expected_account_id=account_id,
                                      expected_totp_secret=old_totp, expected_generation=None,
                                      registration_password=password)
        assert claim
        generation = claim["generation"]
        row = db.get_account(account_id)
        assert row["credential_generation"] == initial
        assert row["twofa_change_credential_generation"] == initial
        assert db.update_account_2fa(account_id, status="active", totp_secret="FRESH-TOTP",
                                      registration_password=password, rotation_owner_id="owner-fixture",
                                      expected_email=email, expected_totp_secret=old_totp,
                                      expected_generation=generation, claim_owner_id="cleanup-fixture",
                                      access_token="token", security_cleanup={"status": "pending"})
        row = db.get_account(account_id)
        assert row["twofa_cleanup_credential_generation"] == initial
        markers = {key: value for key, value in row.items()
                   if key.endswith("_hash") or key.endswith("_generation")}
        assert "twofa_change_password_hash" not in row and "twofa_cleanup_password_hash" not in row
        for value in markers.values():
            assert isinstance(value, str)
            assert not any(secret in value for secret in (email, password, old_totp, "FRESH-TOTP"))
            for secret in (email, password, old_totp, "FRESH-TOTP", generation + "\0" + password):
                assert value != hashlib.sha256(secret.encode()).hexdigest()
        assert set(hashed_inputs) <= {"owner-fixture", "cleanup-fixture"}, hashed_inputs
        worker = subprocess.Popen([sys.executable, "-B", str(FILE), "--worker", str(root), "password-change"],
                                  cwd=root, env=_environment(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, encoding="utf-8")
        stdout, stderr = worker.communicate(timeout=30)
        assert worker.returncode == 0 and json.loads(stdout), stderr
        changed = db.get_account(account_id)
        assert changed["registration_password"] == "concurrent-new-password"
        assert changed["credential_generation"] != initial
        assert changed["twofa_cleanup_credential_generation"] == initial
        calls = []
        previous_identity = twofa_change_cleanup.ensure_browser_identity
        twofa_change_cleanup.ensure_browser_identity = lambda *_a, **_kw: calls.append("identity")
        try:
            result = twofa_change_cleanup.run_cleanup(
                object(), account_id=account_id, email=email, password=password, totp_secret="FRESH-TOTP",
                access_token="token", stage="pending", claim_owner_id="cleanup-fixture", generation=generation,
                cleanup_runner=lambda *_a, **_kw: calls.append("click"))
        finally:
            twofa_change_cleanup.ensure_browser_identity = previous_identity
        assert result["status"] == "uncertain" and result["retryable"] is False and not calls
        assert not db.update_twofa_security_cleanup(account_id, status="passkeys_removed", passkeys_removed=True,
                                                     claim_owner_id="cleanup-fixture", expected_email=email,
                                                     expected_totp_secret="FRESH-TOTP", expected_generation=generation)
        assert db.get_account(account_id)["registration_password"] == "concurrent-new-password"
    finally:
        twofa_persistence._owner_hash = original_hash

    fallback_id = db.insert_account(email="fallback@example.invalid", access_token="", twofa_status="disabled")
    rows = db._load_accounts()
    fallback = next(row for row in rows if row["id"] == fallback_id)
    fallback.pop("registration_password", None)
    fallback["extra_json"] = json.dumps({"registration_password": "fallback-one", "note": "before"})
    db._save_collection("accounts", rows, replace_existing=False)
    before = db.get_account(fallback_id)["credential_generation"]
    rows = db._load_accounts()
    fallback = next(row for row in rows if row["id"] == fallback_id)
    fallback["extra_json"] = json.dumps({"registration_password": "fallback-one", "note": "after"})
    db._save_collection("accounts", rows, replace_existing=False)
    assert db.get_account(fallback_id)["credential_generation"] == before
    rows = db._load_accounts()
    fallback = next(row for row in rows if row["id"] == fallback_id)
    fallback["extra_json"] = json.dumps({"registration_password": "fallback-two", "note": "after"})
    db._save_collection("accounts", rows, replace_existing=False)
    assert db.get_account(fallback_id)["credential_generation"] != before

    upsert_id = db.insert_account(email="upsert@example.invalid", access_token="",
                                  registration_password="first-password", twofa_status="disabled")
    old_revision = db.get_account(upsert_id)["credential_generation"]
    assert db.insert_account(email="upsert@example.invalid", access_token="",
                             registration_password="first-password", twofa_status="disabled") == upsert_id
    assert db.get_account(upsert_id)["credential_generation"] == old_revision
    assert db.insert_account(email="upsert@example.invalid", access_token="",
                             registration_password="second-password", twofa_status="disabled") == upsert_id
    assert db.get_account(upsert_id)["credential_generation"] != old_revision
    old_revision = db.get_account(upsert_id)["credential_generation"]
    assert db.update_account_login_credentials(upsert_id, password="third-password", totp_secret="SETUP-TOTP")
    assert db.get_account(upsert_id)["credential_generation"] != old_revision

    rotating = db.insert_account(email="rotation-conflict@example.invalid", access_token="token",
                                 registration_password="password", totp_secret="OLD", twofa_status="active")
    change = _claim(db, rotating, email="rotation-conflict@example.invalid")
    assert change
    assert db.update_account_password(rotating, password="changed-during-rotation")
    assert not db.update_account_2fa(rotating, status="active", totp_secret="REMOTE-NEW",
                                      registration_password="password", rotation_owner_id="owner",
                                      expected_email="rotation-conflict@example.invalid", expected_totp_secret="OLD",
                                      expected_generation=change["generation"], claim_owner_id="cleanup",
                                      access_token="token", security_cleanup={"status": "pending"})
    row = db.get_account(rotating)
    assert row["registration_password"] == "changed-during-rotation"
    assert row["totp_secret"] == "OLD" and row["twofa_change_in_flight"] is True


def _worker(root: Path, owner: str):
    db, violations = _bootstrap(root)
    if owner == "password-change":
        account = db.get_account_by_email("credential-user@example.invalid")
        result = db.update_account_password(account["id"], password="concurrent-new-password")
    else:
        result = db.claim_twofa_change(email="race@example.invalid", owner_id=owner, expected_account_id=None,
                                       expected_totp_secret="OLD", expected_generation=None, registration_password="password")
    assert not violations, violations
    print(json.dumps(bool(result)))


if __name__ == "__main__":
    if CHILD and sys.argv[1] == "--contract":
        _contracts(Path(sys.argv[2]))
    elif CHILD and sys.argv[1] == "--worker":
        _worker(Path(sys.argv[2]), sys.argv[3])
    else:
        unittest.main()

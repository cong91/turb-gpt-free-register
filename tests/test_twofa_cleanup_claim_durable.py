"""Offline, process-isolated contracts for durable two-factor cleanup claims.

The public tests start fresh interpreters; project modules are never imported in
this runner process. Each child guards SQLite and networking before importing
config or core, and uses only synthetic accounts in a temporary directory.
"""
from __future__ import annotations

import inspect
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType

app_state_db = ModuleType("_unbootstrapped_app_state_db")
db = ModuleType("_unbootstrapped_db")
_TEST_FILE = Path(__file__).resolve()
_PROJECT_ROOT = _TEST_FILE.parent.parent
_BOOTSTRAP_VARIABLE = "TWOFA_CLAIM_TEST_CHILD_ROOT"
_TIMEOUT = 60
_WORKER_TIMEOUT = 15
_CHILD_CONTRACT = __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "--contract"
_network_attempts: list[str] = []
_database_rejections: list[str] = []
_file_rejections: list[str] = []
_process_rejections: list[str] = []
_EMAIL = "owner@example.invalid"
_OTHER_EMAIL = "other@example.invalid"
_OLD_TOKEN = "synthetic-old-token"
_NEW_TOKEN = "synthetic-new-token"
_OLD_SECRET = "SYNTHETICOLDTOTP"
_NEW_SECRET = "SYNTHETICNEWTOTP"


def _child_environment(root: Path) -> dict[str, str]:
    # Preserve only OS/process-launch necessities, never the caller's API keys,
    # proxy settings, Python path, or project-specific configuration.
    keep = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PATH", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"}
    env = {key: value for key, value in os.environ.items() if key.upper() in keep}
    env.update({
        _BOOTSTRAP_VARIABLE: str(root),
        "TURB_ENV_FILE": str(root / "empty.env"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONUTF8": "1",
        "HOME": str(root),
        "USERPROFILE": str(root),
        "APPDATA": str(root),
        "LOCALAPPDATA": str(root),
        "TEMP": str(root),
        "TMP": str(root),
    })
    return env


def _block_network(*_args, **_kwargs):
    stack = inspect.stack()
    _network_attempts.append(" -> ".join(f"{frame.filename}:{frame.lineno}:{frame.function}" for frame in stack[1:7]))
    raise AssertionError("network access is forbidden in durable cleanup tests")


def _deny_bind(sock, address):
    caller = sys._getframe(1)
    # urllib3 probes IPv6 at import by binding ::1. Refuse the probe without
    # opening a socket; its normal OSError fallback marks IPv6 unavailable.
    if (
        sock.family == socket.AF_INET6 and address == ("::1", 0)
        and caller.f_globals.get("__name__") == "urllib3.util.connection"
        and caller.f_code.co_name == "_has_ipv6"
    ):
        raise OSError("IPv6 capability probing is disabled in offline tests")
    return _block_network(sock, address)


def _bootstrap_child(root: Path) -> None:
    """Establish all guards before importing any project configuration."""
    import asyncio  # noqa: F401 - Windows asyncio subclasses subprocess.Popen at import.

    global app_state_db, db

    root = root.resolve(strict=True)
    env_file = (root / "empty.env").resolve(strict=True)
    if Path(os.environ["TURB_ENV_FILE"]).resolve() != env_file:
        raise RuntimeError("test environment must use the isolated env file")
    if root.is_relative_to(_PROJECT_ROOT):
        raise RuntimeError("test directory must be outside the project")
    database = root / "turb.sqlite3"
    real_connect = sqlite3.connect

    def isolated_connect(path, *args, **kwargs):
        try:
            target = Path(os.fsdecode(path)).resolve()
        except (TypeError, ValueError, OSError) as exc:
            _database_rejections.append("non-file")
            raise AssertionError("non-file SQLite connection is forbidden") from exc
        if target != database:
            _database_rejections.append("outside isolated database")
            raise AssertionError("SQLite connection outside the isolated test database")
        return real_connect(path, *args, **kwargs)

    def audit_file_access(event, args):
        if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
            target = Path(os.fsdecode(args[0])).resolve()
            mode = args[1] if isinstance(args[1], str) else ""
            flags = args[2] if isinstance(args[2], int) else 0
            writing = any(char in mode for char in "wax+") or bool(
                flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
            )
            project_data = target.is_relative_to(_PROJECT_ROOT) and (
                target.suffix not in {".py", ".pyc", ".pyd", ".dll", ".so"}
                or target.name.startswith(".env")
            )
            if (writing and not target.is_relative_to(root)) or project_data:
                _file_rejections.append("outside isolated file access")
                raise AssertionError("file access outside the isolated test directory")

    def guarded_popen(*args, **kwargs):
        argv = args[0] if args else kwargs.get("args")
        valid_worker = (
            isinstance(argv, (tuple, list)) and len(argv) == 6
            and Path(argv[0]).resolve() == Path(sys.executable).resolve()
            and argv[1:4] == ["-B", str(_TEST_FILE), "--claim"]
            and Path(kwargs.get("cwd", "")).resolve() == root
            and kwargs.get("env") == _child_environment(root)
        )
        if not valid_worker:
            _process_rejections.append("unapproved process")
            raise AssertionError("only guarded claim workers may be launched")
        return real_popen(*args, **kwargs)

    sqlite3.connect = isolated_connect
    socket.socket.connect = _block_network
    socket.socket.connect_ex = _block_network
    socket.socket.bind = _deny_bind
    socket.socket.listen = _block_network
    socket.socket.send = _block_network
    socket.socket.sendall = _block_network
    socket.socket.sendto = _block_network
    if hasattr(socket.socket, "sendmsg"):
        socket.socket.sendmsg = _block_network
    socket.create_connection = _block_network
    socket.getaddrinfo = _block_network
    socket.gethostbyname = _block_network
    socket.gethostbyname_ex = _block_network
    sys.addaudithook(audit_file_access)
    real_popen = subprocess.Popen
    subprocess.Popen = guarded_popen

    # curl_cffi uses native sockets, bypassing socket.socket's Python methods.
    from curl_cffi import Curl
    from curl_cffi.aio import AsyncCurl
    from curl_cffi.requests import AsyncSession, Session

    Curl.perform = _block_network
    AsyncCurl.socket_action = _block_network
    Session.request = _block_network
    Session.ws_connect = _block_network
    AsyncSession.request = _block_network
    AsyncSession.ws_connect = _block_network

    # env_loader reads app_state_db during config's import, so redirect that
    # module before any other core module can transitively import config.
    sys.path.insert(0, str(_PROJECT_ROOT))
    from core import app_state_db

    app_state_db.APP_STATE_DB_PATH = database
    from core import db

    isolated_paths = {
        "_DATA_DIR": root,
        "_LEGACY_DATA_DIR": root / "legacy",
        "_LOG_DIR": root / "logs",
        "_SQLITE_PATH": database,
        "_DEFAULT_SQLITE_PATH": database,
        "_ACCOUNTS_JSON": root / "accounts.json",
        "_ACCOUNTS_TXT": root / "accounts.txt",
        "_TOKENS_TXT": root / "tokens.txt",
        "_OUTLOOK_JSON": root / "outlook.json",
        "_OUTLOOK_TXT": root / "outlook.txt",
        "_GENERIC_API_EMAIL_JSON": root / "generic.json",
        "_GENERIC_API_EMAIL_TXT": root / "generic.txt",
        "_GMAIL_API_URL_EMAIL_JSON": root / "gmail.json",
        "_GMAIL_API_URL_EMAIL_TXT": root / "gmail.txt",
        "_JOBS_JSON": root / "jobs.json",
        "_VIEWER_HTML": root / "viewer.html",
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
    }
    for name, value in isolated_paths.items():
        setattr(db, name, value)

    if db._active_sqlite_path().resolve() != database:
        raise RuntimeError("project database was not redirected to the test directory")


def _start_child(root: Path, *args: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-B", str(_TEST_FILE), *args],
        cwd=str(root),
        env=_child_environment(root),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


class TwofaCleanupClaimDurableTests(unittest.TestCase):
    """Run each contract in its own guarded interpreter and SQLite database."""

    def _run_contract(self, method: str) -> None:
        with tempfile.TemporaryDirectory(prefix="twofa-claim-") as directory:
            root = Path(directory).resolve()
            self.assertFalse(root.is_relative_to(_PROJECT_ROOT), "temporary directory must be outside the project")
            (root / "empty.env").write_text("", encoding="utf-8")
            child = _start_child(root, "--contract", method)
            try:
                stdout, stderr = child.communicate(timeout=_TIMEOUT)
            except subprocess.TimeoutExpired:
                child.kill()
                stdout, stderr = child.communicate()
                self.fail(f"isolated contract timed out: {method}\n{stdout}\n{stderr}")
            self.assertEqual(child.returncode, 0, f"{method}\n{stdout}\n{stderr}")


class _DurableClaimContracts(unittest.TestCase if _CHILD_CONTRACT else object):
    """Executed only by the isolated child, not by unittest discovery."""

    def setUp(self):
        self.root = Path(os.environ[_BOOTSTRAP_VARIABLE]).resolve()
        self.sqlite_path = self.root / "turb.sqlite3"
        self.addCleanup(self._assert_no_forbidden_access)
        self.account_id = self._insert_account(_EMAIL)
        self._rotation_owner = "synthetic-rotation-owner"
        self._cleanup_owner = "owner"
        self._generations = {self.account_id: self._seed_pending(self.account_id)}

    def _assert_no_forbidden_access(self):
        self.assertEqual(_network_attempts, [], "an offline test attempted network access")
        self.assertEqual(_database_rejections, [], "an offline test attempted to open an unapproved database")
        self.assertEqual(_file_rejections, [], "an offline test attempted unapproved file access")
        self.assertEqual(_process_rejections, [], "an offline test attempted to launch an unapproved process")

    def _insert_account(self, email: str) -> int:
        return db.insert_account(
            email=email,
            access_token=_OLD_TOKEN,
            registration_password="synthetic-password",
            totp_secret=_OLD_SECRET,
            twofa_status="active",
        )

    def _seed_pending(self, account_id: int) -> str:
        account = db.get_account(account_id)
        generation = db.begin_twofa_change(
            account_id,
            owner_id=self._rotation_owner,
            expected_email=account["email"],
            expected_totp_secret=account.get("totp_secret") or "",
            expected_generation=account.get("twofa_generation"),
            registration_password="synthetic-password",
        )
        self.assertIsInstance(generation, str)
        self.assertTrue(db.update_account_2fa(
            account_id,
            status="active",
            totp_secret=_NEW_SECRET,
            security_cleanup={"status": "pending", "removed_count": 0, "access_token_saved": True},
            access_token=_OLD_TOKEN,
            rotation_owner_id=self._rotation_owner,
            expected_email=account["email"], expected_totp_secret=account.get("totp_secret") or "",
            expected_generation=generation, claim_owner_id=self._cleanup_owner,
        ))
        self.assertTrue(db.release_twofa_security_cleanup_claim(
            account_id, owner_id=self._cleanup_owner,
            expected_email=account["email"], expected_totp_secret=_NEW_SECRET,
            expected_generation=generation,
        ))
        return generation

    def _cleanup_fence(self, *, email: str = _EMAIL, secret: str = _NEW_SECRET,
                       generation: str | None = None) -> dict[str, object]:
        return {
            "expected_email": email,
            "expected_totp_secret": secret,
            "expected_generation": self._generations[self.account_id] if generation is None else generation,
        }

    def _claim(self, account_id: int | None = None, owner: str = "owner") -> str:
        account_id = self.account_id if account_id is None else account_id
        account = db.get_account(account_id)
        self.assertEqual(db.claim_twofa_security_cleanup(
            account_id, stage="pending", owner_id=owner,
            expected_email=account["email"], expected_totp_secret=_NEW_SECRET,
            expected_generation=self._generations[account_id], expected_removed_count=0,
        ), owner)
        return owner

    def _checkpoint(self, stage: str, *, owner: str = "owner", count: int = 0,
                    removed: bool = False, confirmed: bool = False) -> bool:
        return db.update_twofa_security_cleanup(
            self.account_id,
            status=stage,
            passkeys_removed=removed,
            logout_all_confirmed=confirmed,
            removed_count=count,
            claim_owner_id=owner,
            **self._cleanup_fence(),
        )

    def _save_token(self, *, owner: str = "owner", access_token: str = _NEW_TOKEN,
                    expected_access_token: str = _OLD_TOKEN, email: str = _EMAIL,
                    secret: str = _NEW_SECRET, generation: str | None = None) -> bool:
        return db.save_twofa_cleanup_access_token(
            self.account_id, access_token=access_token, claim_owner_id=owner,
            expected_access_token=expected_access_token,
            **self._cleanup_fence(email=email, secret=secret, generation=generation),
        )

    def _release_claim(self, owner: str = "owner", *, email: str = _EMAIL,
                       secret: str = _NEW_SECRET, generation: str | None = None) -> bool:
        return db.release_twofa_security_cleanup_claim(
            self.account_id, owner_id=owner, **self._cleanup_fence(
                email=email, secret=secret, generation=generation,
            ),
        )

    def _complete(self, *, owner: str = "owner", expected_access_token: str = _OLD_TOKEN,
                  count: int = 0, email: str = _EMAIL, secret: str = _NEW_SECRET,
                  generation: str | None = None) -> bool:
        return db.complete_twofa_security_cleanup(
            self.account_id, expected_access_token=expected_access_token,
            removed_count=count, claim_owner_id=owner,
            **self._cleanup_fence(email=email, secret=secret, generation=generation),
        )

    def _state(self):
        return db.get_account(self.account_id), db.has_twofa_security_cleanup_claim(self.account_id)


def _isolated_contract(method: str, contracts):
    def run(self):
        self._run_contract(method)

    run.__name__ = method
    run.__doc__ = getattr(contracts, method).__doc__
    return run


def _claim_worker(account_id: int, owner: str) -> None:
    account = db.get_account(account_id)
    print("ready", flush=True)
    if sys.stdin.readline().strip() != "go":
        raise RuntimeError("claim barrier was not released")
    result = db.claim_twofa_security_cleanup(
        account_id, stage="pending", owner_id=owner, expected_email=account["email"],
        expected_totp_secret=account["totp_secret"], expected_generation=account["twofa_generation"],
        expected_removed_count=account["twofa_security_cleanup"]["removed_count"],
    )
    if _network_attempts or _database_rejections or _file_rejections or _process_rejections:
        raise AssertionError("claim worker attempted forbidden access")
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in {"--contract", "--claim"}:
        root = Path(os.environ[_BOOTSTRAP_VARIABLE])
        _bootstrap_child(root)
        if sys.argv[1] == "--claim":
            _claim_worker(int(sys.argv[2]), sys.argv[3])
        else:
            sys.modules["tests.test_twofa_cleanup_claim_durable"] = sys.modules[__name__]
            from tests.test_twofa_cleanup_claim_orchestration import (
                _DurableClaimOrchestrationContracts,
            )
            from tests.test_twofa_cleanup_claim_ownership import (
                _DurableClaimOwnershipContracts,
            )

            contract_classes = (_DurableClaimOwnershipContracts, _DurableClaimOrchestrationContracts)
            matches = [cls for cls in contract_classes if sys.argv[2] in cls.__dict__]
            if len(matches) != 1:
                raise RuntimeError(f"unknown or duplicate durable claim contract: {sys.argv[2]}")
            suite = unittest.TestSuite([matches[0](sys.argv[2])])
            result = unittest.TextTestRunner(verbosity=2).run(suite)
            sys.exit(0 if result.wasSuccessful() else 1)
    else:
        sys.path.insert(0, str(_PROJECT_ROOT))
        sys.modules["tests.test_twofa_cleanup_claim_durable"] = sys.modules[__name__]
        unittest.main(module=None, defaultTest=[
            "tests.test_twofa_cleanup_claim_ownership.TwofaCleanupClaimOwnershipTests",
            "tests.test_twofa_cleanup_claim_orchestration.TwofaCleanupClaimOrchestrationTests",
        ])

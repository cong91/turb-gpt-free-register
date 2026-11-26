"""Isolate concurrent 2FA regression workers before any project import.

Only the temporary SQLite database and synthetic exports are writable.  Every
child gets a minimal process environment, an empty bootstrap env file, and
network, SQLite, file and subprocess guards.  The test module owns all test
orchestration and assertions; this module only provides the sandbox.
"""
from __future__ import annotations

import os
import queue
import socket
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ROOT_VARIABLE = "TWOFA_CONCURRENT_TEST_ROOT"
WORKER_TIMEOUT = 25


def child_environment(root: Path) -> dict[str, str]:
    """Keep only Windows process necessities and the isolated test paths."""
    allowed = {"SYSTEMROOT", "WINDIR"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env.update({
        ROOT_VARIABLE: str(root),
        "TURB_ENV_FILE": str(root / "empty.env"),
        "HOME": str(root),
        "USERPROFILE": str(root),
        "APPDATA": str(root),
        "LOCALAPPDATA": str(root),
        "TEMP": str(root),
        "TMP": str(root),
    })
    return env


def launch(test_file: Path, root: Path, *arguments: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-I", "-B", "-X", "utf8", str(test_file), *arguments],
        cwd=str(root),
        env=child_environment(root),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


class LineWorker:
    """Exchange bounded line-based barrier messages with one child process."""

    def __init__(self, process: subprocess.Popen[str]):
        self.process = process
        self._lines: queue.Queue[str | None] = queue.Queue()

        def read_lines() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                self._lines.put(line)
            self._lines.put(None)

        self._reader = threading.Thread(target=read_lines, daemon=True)
        self._reader.start()

    def receive(self) -> str:
        try:
            line = self._lines.get(timeout=WORKER_TIMEOUT)
        except queue.Empty as exc:
            raise AssertionError("isolated worker did not reach its barrier") from exc
        if line is None:
            assert self.process.stderr is not None
            error = self.process.stderr.read()
            raise AssertionError(f"isolated worker exited before its barrier: {error}")
        return line.rstrip("\r\n")

    def send(self, line: str) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()

    def finish(self) -> tuple[int, str]:
        try:
            self.process.wait(timeout=WORKER_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            self.kill()
            raise AssertionError("isolated worker did not exit") from exc
        self._reader.join(WORKER_TIMEOUT)
        assert self.process.stderr is not None
        return self.process.returncode, self.process.stderr.read()

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=WORKER_TIMEOUT)
        self._reader.join(WORKER_TIMEOUT)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream is not None:
                stream.close()


def bootstrap(test_file: Path) -> tuple[Any, Any, list[str]]:
    """Install guards first, then redirect config and database imports."""
    root = Path(os.environ[ROOT_VARIABLE]).resolve(strict=True)
    test_file = test_file.resolve(strict=True)
    env_file = (root / "empty.env").resolve(strict=True)
    if root.is_relative_to(PROJECT_ROOT):
        raise RuntimeError("temporary root must be outside the repository")
    if Path.cwd().resolve() != root or Path(os.environ["TURB_ENV_FILE"]).resolve() != env_file:
        raise RuntimeError("child must use the temporary root and empty env file")
    if env_file.read_bytes():
        raise RuntimeError("bootstrap env file must be empty")
    if dict(os.environ) != child_environment(root):
        raise RuntimeError("child inherited an unexpected environment variable")

    database = root / "turb.sqlite3"
    violations: list[str] = []
    real_connect = sqlite3.connect
    real_popen = subprocess.Popen
    launching = threading.local()

    def reject(kind: str) -> None:
        violations.append(kind)
        raise AssertionError(f"forbidden access in 2FA concurrency test: {kind}")

    def allowed_database(path: object) -> bool:
        try:
            return Path(os.fsdecode(path)).resolve() == database
        except (TypeError, ValueError, OSError):
            return False

    def isolated_connect(path: object, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        if not allowed_database(path):
            reject("SQLite outside temporary root")
        return real_connect(path, *args, **kwargs)

    def block_network(*_args: Any, **_kwargs: Any) -> None:
        reject("network")

    def deny_bind(sock: socket.socket, address: object) -> None:
        caller = sys._getframe(1)
        # urllib3 checks IPv6 support at import; refuse without opening a port.
        if (
            sock.family == socket.AF_INET6 and address == ("::1", 0)
            and caller.f_globals.get("__name__") == "urllib3.util.connection"
            and caller.f_code.co_name == "_has_ipv6"
        ):
            raise OSError("IPv6 probing disabled in offline tests")
        reject("network")

    def guarded_popen(args: Any, *positional: Any, **kwargs: Any) -> subprocess.Popen:
        expected_prefix = [sys.executable, "-I", "-B", "-X", "utf8", str(test_file), "--worker"]
        valid = (
            isinstance(args, list) and args[:len(expected_prefix)] == expected_prefix
            and len(args) >= len(expected_prefix) + 1
            and Path(kwargs.get("cwd", "")).resolve() == root
            and kwargs.get("env") == child_environment(root)
        )
        if not valid:
            reject("subprocess")
        launching.allowed = True
        try:
            return real_popen(args, *positional, **kwargs)
        finally:
            launching.allowed = False

    def audit(event: str, args: tuple[Any, ...]) -> None:
        if event == "sqlite3.connect" and not allowed_database(args[0]):
            reject("SQLite outside temporary root")
        if event in {"socket.connect", "socket.bind", "socket.getaddrinfo", "socket.gethostbyname"}:
            reject("network")
        if event == "subprocess.Popen" and not getattr(launching, "allowed", False):
            reject("subprocess")
        if event in {"os.system", "os.posix_spawn", "os.spawn", "os.exec", "pty.spawn"}:
            reject("subprocess")
        if event != "open" or not isinstance(args[0], (str, bytes, os.PathLike)):
            return
        target = Path(os.fsdecode(args[0])).resolve()
        if target.is_relative_to(root):
            return
        mode = args[1] if isinstance(args[1], str) else ""
        flags = args[2] if isinstance(args[2], int) else 0
        writing = any(char in mode for char in "wax+") or bool(
            flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        )
        runtime_file = target.name.casefold().startswith(".env") or (
            target.is_relative_to(PROJECT_ROOT)
            and target.suffix.casefold() not in {".py", ".pyc", ".pyd", ".dll", ".so"}
        )
        if writing or runtime_file:
            reject("file outside temporary root")

    sqlite3.connect = isolated_connect
    socket.socket.connect = block_network
    socket.socket.connect_ex = block_network
    socket.socket.bind = deny_bind
    socket.socket.listen = block_network
    socket.socket.send = block_network
    socket.socket.sendall = block_network
    socket.socket.sendto = block_network
    if hasattr(socket.socket, "sendmsg"):
        socket.socket.sendmsg = block_network
    socket.create_connection = block_network
    socket.getaddrinfo = block_network
    socket.gethostbyname = block_network
    socket.gethostbyname_ex = block_network
    subprocess.Popen = guarded_popen
    sys.addaudithook(audit)

    # curl_cffi's native transport does not pass through socket.socket methods.
    from curl_cffi import Curl
    from curl_cffi.aio import AsyncCurl
    from curl_cffi.requests import AsyncSession, Session

    Curl.perform = block_network
    AsyncCurl.socket_action = block_network
    Session.request = block_network
    Session.ws_connect = block_network
    AsyncSession.request = block_network
    AsyncSession.ws_connect = block_network

    sys.path.insert(0, str(PROJECT_ROOT))
    from core import app_state_db

    # config.env_loader consults app_state_db during the next import.
    app_state_db.APP_STATE_DB_PATH = database
    from core import db

    paths = {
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
    for name, value in paths.items():
        setattr(db, name, value)
    if db._active_sqlite_path().resolve() != database:
        raise RuntimeError("account database was not redirected")
    return db, app_state_db, violations

"""Offline contracts for safe Roxy profile-manager open diagnostics.

The parent imports only stdlib and the sandbox; each contract imports project
code in a fresh child after the sandbox has installed its access guards.
"""
from __future__ import annotations

import io
import json
import logging
import re
import subprocess
import sys
import tempfile
import traceback
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_TEST_FILE = Path(__file__).resolve()
_TEST_DIR = str(_TEST_FILE.parent)
if _TEST_DIR not in sys.path:
    sys.path.insert(0, _TEST_DIR)

import twofa_concurrency_sandbox as sandbox

_IS_CONTRACT_CHILD = len(sys.argv) >= 3 and sys.argv[1] == "--contract"
roxybrowser_client = None
roxy_profile_manager_client = None

_SENTINEL = "ROXY_MANAGER_OPEN_PRIVATE_SENTINEL"
_FAKE_RESPONSE_URL = "https://response.invalid/private?fixture=fake"
_FAKE_API_BASE = "http://roxy-test.invalid"
_PROFILE_ID = "fixture-profile"
_DEBUGGER_ADDRESS = "127.0.0.1:9222"


class _FakeResponse:
    def __init__(self, payload):
        self.status_code = 200
        self.text = json.dumps(payload)
        self._payload = payload

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, responses):
        self.headers = {}
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, *, params, json, timeout):
        self.calls.append((method, url, params, json, timeout))
        if not self.responses:
            raise AssertionError("unexpected extra HTTP request")
        return self.responses.pop(0)


@contextmanager
def _capture_logs(logger):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root_handlers, root_level = root.handlers[:], root.level
    logger_handlers, logger_level, propagate = logger.handlers[:], logger.level, logger.propagate
    root.handlers = [handler]
    root.setLevel(logging.DEBUG)
    logger.handlers = []
    logger.setLevel(logging.DEBUG)
    logger.propagate = True
    try:
        yield stream
    finally:
        root.handlers, root.level = root_handlers, root_level
        logger.handlers, logger.level, logger.propagate = logger_handlers, logger_level, propagate
        handler.close()


class _RoxyProfileManagerOpenSafetyContracts:
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        config = SimpleNamespace(
            ROXY_API_BASE=_FAKE_API_BASE,
            ROXY_API_TOKEN="fixture-token",
            ROXY_WORKSPACE_ID="7",
            ROXY_API_RETRIES=2,
            ROXY_API_RETRY_DELAY=1,
            ROXY_SELENIUM_TIMEOUT=10,
        )
        stack.enter_context(patch.object(roxybrowser_client, "_cfg", config))
        stack.enter_context(patch.object(roxy_profile_manager_client, "_roxy_cfg", config))
        self.sleep = stack.enter_context(patch.object(roxybrowser_client.time, "sleep"))

    def _manager(self, responses):
        session = _FakeSession(responses)
        with patch.object(roxybrowser_client.requests, "Session", return_value=session):
            client = roxybrowser_client.RoxyBrowserClient()
        return roxy_profile_manager_client.RoxyProfileManagerClient(client), session

    def _assert_transport(self, session, *, attempts, headless):
        self.assertEqual(len(session.calls), attempts)
        for method, url, params, body, timeout in session.calls:
            self.assertEqual(method, "POST")
            self.assertTrue(url == f"{_FAKE_API_BASE}/browser/open", "wrong open endpoint")
            self.assertIsNone(params)
            self.assertEqual(body, {
                "workspaceId": 7,
                "dirId": _PROFILE_ID,
                "args": [],
                "forceOpen": True,
                "headless": headless,
            })
            self.assertEqual(timeout, 10)

    def _assert_private(self, text, surface):
        self.assertFalse(
            any(value in text for value in (_SENTINEL, _FAKE_RESPONSE_URL)),
            f"open {surface} exposed private response data",
        )

    def test_api_rejection_is_structured_and_private_with_open_operation(self):
        payload = {
            "code": 101,
            "msg": f"temporarily unavailable {_SENTINEL} {_FAKE_RESPONSE_URL}",
            "data": {"diagnostic": _SENTINEL, "endpoint": _FAKE_RESPONSE_URL},
        }
        manager, session = self._manager([_FakeResponse(payload), _FakeResponse(payload)])

        with (
            patch.object(manager.client, "request", wraps=manager.client.request) as request,
            _capture_logs(roxybrowser_client.logger) as log_stream,
        ):
            try:
                manager.open_profile(_PROFILE_ID, headless=True)
            except Exception as exc:
                error = exc
                error_text = str(exc)
                traceback_text = traceback.format_exc()
            else:
                self.fail("a rejected open response must raise an exception")

        logs = log_stream.getvalue()
        with self.subTest(contract="open operation"):
            request.assert_called_once()
            self.assertEqual(request.call_args.args[:2], ("POST", "/browser/open"))
            self.assertEqual(
                request.call_args.kwargs.get("operation"),
                "open",
                "profile-manager open must select sanitized open handling",
            )
        with self.subTest(contract="structured error"):
            self.assertTrue(
                isinstance(error, roxybrowser_client.RoxyOpenError),
                f"expected RoxyOpenError, got {type(error).__name__}",
            )
            self.assertEqual(error.kind, "api_rejected")
            self.assertEqual(error.http_status, 200)
            self.assertEqual(error.api_code, 101)
            self.assertIs(error.retryable, True)
            self.assertIs(error.registration_retryable, False)
        for surface, text in (("exception", error_text), ("traceback", traceback_text), ("log", logs)):
            with self.subTest(surface=surface):
                self._assert_private(text, surface)
        with self.subTest(contract="real HTTP boundary and retry"):
            self.assertIn("WARNING", logs, "a retry warning should have been captured")
            self._assert_transport(session, attempts=2, headless=True)
            self.sleep.assert_called_once_with(1.0)

    def test_successful_open_returns_safe_debugger_details(self):
        payload = {
            "code": 0,
            "data": {"debuggerAddress": _DEBUGGER_ADDRESS, "pid": "4321"},
        }
        manager, session = self._manager([_FakeResponse(payload)])

        with _capture_logs(roxybrowser_client.logger) as log_stream:
            opened = manager.open_profile(_PROFILE_ID)

        self.assertIsInstance(opened, roxy_profile_manager_client.RoxyProfileOpenResult)
        self.assertEqual(opened.to_dict(), {
            "dir_id": _PROFILE_ID,
            "debugger_address": _DEBUGGER_ADDRESS,
            "pid": 4321,
        })
        self._assert_transport(session, attempts=1, headless=False)
        self.sleep.assert_not_called()
        self.assertTrue(log_stream.getvalue(), "open logs should have been captured")
        self.assertFalse(
            _DEBUGGER_ADDRESS in log_stream.getvalue(),
            "open logs must not expose debugger details",
        )


_CONTRACTS = (
    "test_api_rejection_is_structured_and_private_with_open_operation",
    "test_successful_open_returns_safe_debugger_details",
)


def _safe_child_output(text):
    text = text.replace(_SENTINEL, "[sentinel redacted]")
    return re.sub(r"(?i)\b(?:https?|wss?)://[^\s\"'<>]+", "[URL redacted]", text)


def _run_isolated_contract(test_case, method):
    with tempfile.TemporaryDirectory(prefix="roxy-manager-open-") as directory:
        root = Path(directory).resolve()
        if root.is_relative_to(sandbox.PROJECT_ROOT):
            test_case.fail("isolated contract root must be outside the repository")
        (root / "empty.env").write_text("", encoding="utf-8")
        process = sandbox.launch(_TEST_FILE, root, "--contract", method)
        try:
            stdout, stderr = process.communicate(timeout=3 * sandbox.WORKER_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            test_case.fail(f"isolated contract timed out: {method}")
        output = _safe_child_output(stdout + stderr)
        test_case.assertEqual(process.returncode, 0, f"{method}\n{output}")


def _isolated_method(method):
    def run(self):
        _run_isolated_contract(self, method)

    run.__name__ = method
    return run


if _IS_CONTRACT_CHILD:
    class RoxyProfileManagerOpenSafetyTests(_RoxyProfileManagerOpenSafetyContracts, unittest.TestCase):
        pass
else:
    class RoxyProfileManagerOpenSafetyTests(unittest.TestCase):
        pass

    for _method in _CONTRACTS:
        setattr(RoxyProfileManagerOpenSafetyTests, _method, _isolated_method(_method))


def _run_child_contract(method):
    global roxybrowser_client, roxy_profile_manager_client

    if method not in _CONTRACTS:
        raise ValueError("unknown isolated contract")
    _db, _app_state_db, violations = sandbox.bootstrap(_TEST_FILE)
    from core import roxy_profile_manager_client as manager_client
    from core import roxybrowser_client as browser_client

    roxybrowser_client = browser_client
    roxy_profile_manager_client = manager_client
    result = unittest.TextTestRunner(verbosity=2).run(
        unittest.TestSuite([RoxyProfileManagerOpenSafetyTests(method)])
    )
    if violations:
        print(f"forbidden sandbox access: {violations}", file=sys.stderr)
    return 0 if result.wasSuccessful() and not violations else 1


if __name__ == "__main__":
    if _IS_CONTRACT_CHILD:
        raise SystemExit(_run_child_contract(sys.argv[2]))
    unittest.main()

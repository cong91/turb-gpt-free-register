"""Offline regressions for Roxy open diagnostics and failed-open cleanup.

The parent process imports only standard-library test code and the subprocess
sandbox. Every contract runs in a fresh child after access guards are installed.
"""
from __future__ import annotations

import logging
import subprocess
import sys
import tempfile
import traceback
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

_TEST_FILE = Path(__file__).resolve()
_TEST_DIR = str(_TEST_FILE.parent)
if _TEST_DIR not in sys.path:
    sys.path.insert(0, _TEST_DIR)

import twofa_concurrency_sandbox as sandbox

_IS_CONTRACT_CHILD = len(sys.argv) >= 2 and sys.argv[1] == "--contract"
roxybrowser_client = None
browser_profile_adapters = None
browser_selenium_adapter = None


_SENTINEL = "ROXY_OPEN_DIAGNOSTIC_SENTINEL"
_AUTHENTICATED_URL = "https://fake-user:fake-password@roxy.invalid/devtools/browser/authenticated"
_WS_ENDPOINT = "ws://fake-user:fake-password@roxy.invalid/devtools/browser/fake"

_TRANSIENT_REGISTRATION_MARKERS = (
    "vui long thu lai",
    "vui lòng thử lại",
    "please try again",
    "password page submit failed",
    "密码页提交失败",
    "未进入邮箱验证码页",
    "未进入密码页",
    "access token 超时",
    "accesstoken 超时",
    "access token timeout",
    "accesstoken timeout",
    "waiting for new otp",
    "等待新 otp",
    "等待邮箱验证码超时",
    "找不到可点击的重新发送验证码按钮",
)
_TERMINAL_REGISTRATION_MARKERS = (
    "account deactivated",
    "account disabled",
    "account locked",
    "password incorrect",
    "invalid password",
    "code=602",
    "provider error code=602",
    "checkout_blocked",
    "checkout blocked",
    "out_of_stock",
    "out of stock",
    "sold out",
    "insufficient stock",
    "stock unavailable",
    "request blocked by security policy",
)


class _FakeResponse:
    def __init__(self, payload, *, status_code=200, text=None):
        self._payload = payload
        self.status_code = status_code
        self.text = str(payload) if text is None else text

    def json(self):
        return self._payload


@contextmanager
def _capture_records(logger):
    records = []

    class _Handler(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = _Handler()
    previous_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


class _RoxyOpenDiagnosticsContracts:
    def setUp(self):
        self.config = patch.object(
            roxybrowser_client,
            "_cfg",
            SimpleNamespace(
                ROXY_API_RETRIES=1,
                ROXY_API_RETRY_DELAY=1,
                ROXY_SELENIUM_TIMEOUT=10,
                ROXY_OPEN_PATH="/browser/open",
                ROXY_OPEN_METHOD="POST",
                ROXY_OPEN_EXTRA_PARAMS={},
                ROXY_WORKSPACE_ID="1",
                ROXY_OPEN_HEADLESS=True,
                ROXY_KEEP_BROWSER_OPEN=False,
            ),
        )
        self.config.start()
        self.addCleanup(self.config.stop)
        self.sleep = patch.object(roxybrowser_client.time, "sleep")
        self.sleep_mock = self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def _client(self, responses):
        session = Mock()
        session.headers = {}
        session.request.side_effect = responses
        with patch.object(roxybrowser_client.requests, "Session", return_value=session):
            client = roxybrowser_client.RoxyBrowserClient(
                api_base="http://127.0.0.1:50100", token="fake-token"
            )
        return client, session

    def _assert_open_error(
        self, error, kind, *, http_status, api_code, retryable, registration_retryable=False
    ):
        error_type = getattr(roxybrowser_client, "RoxyOpenError", None)
        self.assertIsNotNone(error_type, "RoxyOpenError must be provided by the client")
        self.assertIsInstance(error, error_type)
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(error.kind, kind)
        self.assertEqual(error.http_status, http_status)
        self.assertEqual(error.api_code, api_code)
        self.assertIs(error.retryable, retryable)
        self.assertIs(error.registration_retryable, registration_retryable)

    def _assert_private(self, error, records):
        log_text = "\n".join(record.getMessage() for record in records)
        error_text = "".join(traceback.format_exception(error)) if isinstance(error, BaseException) else str(error)
        secrets = (_SENTINEL, _AUTHENTICATED_URL, _WS_ENDPOINT, "fake-user", "fake-password")
        for secret in secrets:
            self.assertNotIn(secret, error_text)
            self.assertNotIn(secret, log_text)

    def test_http_rejection_has_status_and_sanitized_diagnostic(self):
        client, session = self._client([
            _FakeResponse(
                {"code": 7001, "message": f"{_SENTINEL} {_AUTHENTICATED_URL}"},
                status_code=503,
                text=f"{_SENTINEL} {_AUTHENTICATED_URL}",
            ),
        ])

        with _capture_records(roxybrowser_client.logger) as records:
            with self.assertRaises(RuntimeError) as raised:
                client.request(
                    "POST", "/browser/open", json_body={"dirId": "profile-1"}, operation="open"
                )

        self._assert_private(raised.exception, records)
        self._assert_open_error(
            raised.exception, "http_rejected", http_status=503, api_code=7001, retryable=True
        )
        session.request.assert_called_once()
        self.sleep_mock.assert_not_called()

    def test_http_503_code_101_retains_retry_classification(self):
        from core.registration_retry_policy import should_auto_retry_registration_failure

        text = f"please try again {_SENTINEL} {_AUTHENTICATED_URL}"
        client, session = self._client([
            _FakeResponse({"code": 101, "msg": text}, status_code=503, text=text),
        ])
        original_error = f"Roxy API 请求失败 POST /browser/open HTTP 503: {text[:500]}"
        expected_registration_retry = should_auto_retry_registration_failure(
            original_error, email_source="outlook", retry_attempt=0, max_attempts=1
        )
        self.assertTrue(expected_registration_retry)

        with _capture_records(roxybrowser_client.logger) as records:
            with self.assertRaises(RuntimeError) as raised:
                client.request(
                    "POST", "/browser/open", json_body={"dirId": "profile-1"}, operation="open"
                )

        self._assert_private(raised.exception, records)
        self._assert_open_error(
            raised.exception, "http_rejected", http_status=503, api_code=101,
            retryable=True, registration_retryable=expected_registration_retry,
        )
        session.request.assert_called_once()
        self.sleep_mock.assert_not_called()

    def test_api_code_101_without_transient_marker_does_not_retry(self):
        roxybrowser_client._cfg.ROXY_API_RETRIES = 2
        client, session = self._client([
            _FakeResponse({"code": 101, "msg": f"profile rejected {_SENTINEL} {_AUTHENTICATED_URL}"}),
            _FakeResponse({"code": 0, "data": {"debuggerAddress": "127.0.0.1:9222"}}),
        ])

        with _capture_records(roxybrowser_client.logger) as records:
            with self.assertRaises(RuntimeError) as raised:
                client.request(
                    "POST", "/browser/open", json_body={"dirId": "profile-1"}, operation="open"
                )

        self._assert_private(raised.exception, records)
        self._assert_open_error(
            raised.exception,
            "api_rejected",
            http_status=200,
            api_code=101,
            retryable=False,
            registration_retryable=False,
        )
        session.request.assert_called_once()
        self.sleep_mock.assert_not_called()

    def test_api_code_101_with_temporary_message_retries(self):
        roxybrowser_client._cfg.ROXY_API_RETRIES = 2
        client, session = self._client([
            _FakeResponse({
                "code": 101,
                "msg": f"temporarily unavailable; please try again {_SENTINEL} {_AUTHENTICATED_URL}",
            }),
            _FakeResponse({"code": 0, "data": {"debuggerAddress": "127.0.0.1:9222"}}),
        ])

        with _capture_records(roxybrowser_client.logger) as records:
            result = client.request(
                "POST", "/browser/open", json_body={"dirId": "profile-1"}, operation="open"
            )

        self.assertEqual(result["data"]["debuggerAddress"], "127.0.0.1:9222")
        self.assertEqual(session.request.call_count, 2)
        self.sleep_mock.assert_called_once_with(1.0)
        self._assert_private("", records)

    def test_malformed_negative_api_code_is_sanitized(self):
        client, session = self._client([
            _FakeResponse({
                "code": "--101",
                "msg": f"malformed code {_SENTINEL} {_AUTHENTICATED_URL}",
            }),
        ])

        with _capture_records(roxybrowser_client.logger) as records:
            with self.assertRaises(RuntimeError) as raised:
                client.request(
                    "POST", "/browser/open", json_body={"dirId": "profile-1"}, operation="open"
                )

        self._assert_private(raised.exception, records)
        self._assert_open_error(
            raised.exception,
            "api_rejected",
            http_status=200,
            api_code=None,
            retryable=False,
            registration_retryable=False,
        )
        session.request.assert_called_once()
        self.sleep_mock.assert_not_called()

    def test_api_rejection_has_code_and_sanitized_diagnostic(self):
        client, session = self._client([
            _FakeResponse({
                "code": 4103,
                "msg": f"{_SENTINEL} {_AUTHENTICATED_URL}",
                "data": {"endpoint": _AUTHENTICATED_URL},
            }),
        ])

        with _capture_records(roxybrowser_client.logger) as records:
            with self.assertRaises(RuntimeError) as raised:
                client.request(
                    "POST", "/browser/open", json_body={"dirId": "profile-1"}, operation="open"
                )

        self._assert_private(raised.exception, records)
        self._assert_open_error(
            raised.exception, "api_rejected", http_status=200, api_code=4103, retryable=False
        )
        session.request.assert_called_once()
        self.sleep_mock.assert_not_called()

    def test_open_transport_failure_is_sanitized(self):
        error = roxybrowser_client.requests.ConnectionError(
            f"connection failed {_SENTINEL} {_AUTHENTICATED_URL}"
        )
        client, session = self._client([error])

        with _capture_records(roxybrowser_client.logger) as records:
            with self.assertRaises(RuntimeError) as raised:
                client.request(
                    "POST", "/browser/open", json_body={"dirId": "profile-1"}, operation="open"
                )

        self._assert_private(raised.exception, records)
        self._assert_open_error(
            raised.exception, "transport_connection", http_status=None, api_code=None, retryable=True
        )
        session.request.assert_called_once()

    def test_templated_open_path_uses_sanitized_errors(self):
        roxybrowser_client._cfg.ROXY_OPEN_PATH = "/browser/{profile_id}/open"
        client, session = self._client([
            _FakeResponse({"code": 101, "msg": f"{_SENTINEL} {_AUTHENTICATED_URL}"}),
        ])

        with _capture_records(roxybrowser_client.logger) as records:
            with self.assertRaises(RuntimeError) as raised:
                client.request("POST", "/browser/profile-1/open", operation="open")

        self._assert_private(raised.exception, records)
        self._assert_open_error(
            raised.exception, "api_rejected", http_status=200, api_code=101, retryable=False
        )
        session.request.assert_called_once()

    def test_repeated_profile_id_template_uses_sanitized_errors(self):
        roxybrowser_client._cfg.ROXY_OPEN_PATH = "/browser/{profile_id}/open/{profile_id}"
        client, session = self._client([
            _FakeResponse({"code": 102, "msg": f"{_SENTINEL} {_AUTHENTICATED_URL}"}),
        ])

        with _capture_records(roxybrowser_client.logger) as records:
            with self.assertRaises(RuntimeError) as raised:
                client.request("POST", "/browser/profile-1/open/profile-1", operation="open")

        self._assert_private(raised.exception, records)
        self._assert_open_error(
            raised.exception, "api_rejected", http_status=200, api_code=102, retryable=False
        )
        session.request.assert_called_once()

    def test_create_path_is_not_treated_as_open_template(self):
        roxybrowser_client._cfg.ROXY_OPEN_PATH = "/browser/{profile_id}"
        client, session = self._client([
            _FakeResponse({"code": 103, "msg": "profile creation rejected"}),
        ])

        with self.assertRaises(RuntimeError) as raised:
            client.request("POST", "/browser/create")

        self.assertNotIsInstance(raised.exception, roxybrowser_client.RoxyOpenError)
        self.assertIn("profile creation rejected", str(raised.exception))
        self.assertNotIn(_SENTINEL, str(raised.exception))
        session.request.assert_called_once()

    def test_roxy_error_infra_and_registration_retry_classification(self):
        from core import registration_retry_policy, registration_service

        for api_code, registration_retryable in ((102, True), (101, True)):
            with self.subTest(api_code=api_code):
                client, session = self._client([
                    _FakeResponse({
                        "code": api_code,
                        "msg": f"please try again {_SENTINEL} {_AUTHENTICATED_URL}",
                    }),
                ])

                with _capture_records(roxybrowser_client.logger) as records:
                    with self.assertRaises(RuntimeError) as raised:
                        client.request(
                            "POST",
                            "/browser/open",
                            json_body={"dirId": "profile-1"},
                            operation="open",
                        )

                self._assert_private(raised.exception, records)
                self._assert_open_error(
                    raised.exception,
                    "api_rejected",
                    http_status=200,
                    api_code=api_code,
                    retryable=False,
                    registration_retryable=registration_retryable,
                )
                error_text = f"{type(raised.exception).__name__}: {raised.exception}"
                self.assertTrue(registration_service._is_proxy_infra_failure(error_text))
                self.assertIs(
                    registration_retry_policy.should_auto_retry_registration_failure(
                        error_text,
                        email_source="outlook",
                        retry_attempt=0,
                        max_attempts=1,
                    ),
                    registration_retryable,
                )
                session.request.assert_called_once()

    def test_registration_retry_policy_matches_original_errors_after_sanitizing(self):
        from core.registration_retry_policy import should_auto_retry_registration_failure

        cases = [
            (marker, True) for marker in _TRANSIENT_REGISTRATION_MARKERS
        ] + [
            (f"{marker}; please try again", False) for marker in _TERMINAL_REGISTRATION_MARKERS
        ] + [("profile rejected", False)]
        policy_args = {"email_source": "outlook", "retry_attempt": 0, "max_attempts": 1}
        for response_kind in ("api", "http"):
            for message, expected in cases:
                with self.subTest(response_kind=response_kind, message=message):
                    private_message = f"{message} {_SENTINEL} {_AUTHENTICATED_URL}"
                    if response_kind == "api":
                        response = _FakeResponse({"code": 101, "msg": private_message})
                        original_error = f"Roxy API 返回失败 POST /browser/open: {private_message}"
                        status, kind = 200, "api_rejected"
                    else:
                        response = _FakeResponse(
                            {"code": 101, "msg": private_message},
                            status_code=400, text=private_message,
                        )
                        original_error = (
                            f"Roxy API 请求失败 POST /browser/open HTTP 400: {private_message[:500]}"
                        )
                        status, kind = 400, "http_rejected"
                    self.assertIs(
                        should_auto_retry_registration_failure(original_error, **policy_args), expected
                    )
                    client, session = self._client([response])

                    with _capture_records(roxybrowser_client.logger) as records:
                        with self.assertRaises(RuntimeError) as raised:
                            client.request(
                                "POST", "/browser/open",
                                json_body={"dirId": "profile-1"}, operation="open",
                            )

                    self._assert_private(raised.exception, records)
                    self.assertIsInstance(raised.exception, roxybrowser_client.RoxyOpenError)
                    self.assertEqual(raised.exception.kind, kind)
                    self.assertEqual(raised.exception.http_status, status)
                    self.assertEqual(raised.exception.api_code, 101)
                    sanitized_error = f"{type(raised.exception).__name__}: {raised.exception}"
                    sanitized_retry = should_auto_retry_registration_failure(sanitized_error, **policy_args)
                    self.assertEqual(
                        (raised.exception.registration_retryable, sanitized_retry), (expected, expected)
                    )
                    session.request.assert_called_once()

    def test_roxy_registration_retry_classification_uses_truncated_business_error(self):
        from core.registration_retry_policy import should_auto_retry_registration_failure

        policy_args = {"email_source": "outlook", "retry_attempt": 0, "max_attempts": 1}
        cases = (
            (
                "terminal marker after truncation preserves transient retry",
                f"please try again {'x' * 900} account disabled",
                True,
            ),
            (
                "transient marker after truncation does not retry",
                f"{'x' * 900} please try again",
                False,
            ),
        )
        for case, message, expected in cases:
            with self.subTest(case=case):
                original_exception = RuntimeError(
                    f"Roxy API 返回失败 POST /browser/open: {message}"
                )
                truncated_outcome = (
                    f"{type(original_exception).__name__}: {str(original_exception)[:800]}"
                )
                self.assertIs(
                    should_auto_retry_registration_failure(truncated_outcome, **policy_args),
                    expected,
                )

                client, session = self._client([_FakeResponse({"code": 101, "msg": message})])
                with self.assertRaises(RuntimeError) as raised:
                    client.request(
                        "POST", "/browser/open", json_body={"dirId": "profile-1"}, operation="open"
                    )

                roxy_outcome = (
                    f"{type(raised.exception).__name__}: {str(raised.exception)[:800]}"
                )
                roxy_retry = should_auto_retry_registration_failure(roxy_outcome, **policy_args)
                self.assertEqual(
                    (raised.exception.registration_retryable, roxy_retry),
                    (expected, expected),
                )
                session.request.assert_called_once()

    def test_http_registration_policy_only_sees_original_500_character_body(self):
        from core.registration_retry_policy import should_auto_retry_registration_failure

        body = f"{_SENTINEL} {_AUTHENTICATED_URL}".ljust(500, "x") + " please try again"
        original_error = f"Roxy API 请求失败 POST /browser/open HTTP 400: {body[:500]}"
        policy_args = {"email_source": "outlook", "retry_attempt": 0, "max_attempts": 1}
        self.assertFalse(should_auto_retry_registration_failure(original_error, **policy_args))
        client, session = self._client([
            _FakeResponse({"code": 101, "msg": body}, status_code=400, text=body),
        ])

        with _capture_records(roxybrowser_client.logger) as records:
            with self.assertRaises(RuntimeError) as raised:
                client.request(
                    "POST", "/browser/open", json_body={"dirId": "profile-1"}, operation="open"
                )

        self._assert_private(raised.exception, records)
        self._assert_open_error(
            raised.exception, "http_rejected", http_status=400, api_code=101, retryable=False
        )
        sanitized_error = f"{type(raised.exception).__name__}: {raised.exception}"
        self.assertFalse(should_auto_retry_registration_failure(sanitized_error, **policy_args))
        session.request.assert_called_once()

    def test_http_400_temporary_body_is_retryable_after_sanitizing(self):
        text = f"temporarily unavailable {_SENTINEL} {_AUTHENTICATED_URL}"
        client, session = self._client([
            _FakeResponse({"code": 101, "msg": text}, status_code=400, text=text),
        ])

        with _capture_records(roxybrowser_client.logger) as records:
            with self.assertRaises(RuntimeError) as raised:
                client.request(
                    "POST", "/browser/open", json_body={"dirId": "profile-1"}, operation="open"
                )

        self._assert_private(raised.exception, records)
        self._assert_open_error(
            raised.exception, "http_rejected", http_status=400, api_code=101, retryable=True
        )
        session.request.assert_called_once()
        self.sleep_mock.assert_not_called()

    def test_http_400_temporary_body_retries_without_leaking_response(self):
        roxybrowser_client._cfg.ROXY_API_RETRIES = 2
        text = f"temporarily unavailable {_SENTINEL} {_AUTHENTICATED_URL}"
        client, session = self._client([
            _FakeResponse({"code": 101, "msg": text}, status_code=400, text=text),
            _FakeResponse({"code": 0, "data": {"debuggerAddress": "127.0.0.1:9222"}}),
        ])

        with _capture_records(roxybrowser_client.logger) as records:
            result = client.request(
                "POST", "/browser/open", json_body={"dirId": "profile-1"}, operation="open"
            )

        self.assertEqual(result["data"]["debuggerAddress"], "127.0.0.1:9222")
        self.assertEqual(session.request.call_count, 2)
        self.sleep_mock.assert_called_once_with(1.0)
        self._assert_private("", records)

    def test_temporary_provider_rejection_retries_without_leaking_response(self):
        roxybrowser_client._cfg.ROXY_API_RETRIES = 2
        client, session = self._client([
            _FakeResponse({"code": 1, "msg": f"temporarily unavailable {_SENTINEL} {_AUTHENTICATED_URL}"}),
            _FakeResponse({"code": 0, "data": {"debuggerAddress": "127.0.0.1:9222"}}),
        ])

        with _capture_records(roxybrowser_client.logger) as records:
            result = client.request(
                "POST", "/browser/open", json_body={"dirId": "profile-1"}, operation="open"
            )

        self.assertEqual(result["data"]["debuggerAddress"], "127.0.0.1:9222")
        self.assertEqual(session.request.call_count, 2)
        self.sleep_mock.assert_called_once_with(1.0)
        self._assert_private("", records)

    def test_open_profile_passes_operation_context_for_get_and_post(self):
        roxybrowser_client._cfg.ROXY_OPEN_PATH = "/profiles/{profile_id}/launch"
        for method in ("GET", "POST"):
            with self.subTest(method=method):
                roxybrowser_client._cfg.ROXY_OPEN_METHOD = method
                client, session = self._client([
                    _FakeResponse({"code": 101, "msg": f"{_SENTINEL} {_AUTHENTICATED_URL}"}),
                ])

                with (
                    patch.object(roxybrowser_client, "_apply_data_saver_open_args"),
                    _capture_records(roxybrowser_client.logger) as records,
                    self.assertRaises(RuntimeError) as raised,
                ):
                    client._open_profile_by_id("profile-1", created_by_run=False)

                self._assert_private(raised.exception, records)
                self._assert_open_error(
                    raised.exception, "api_rejected", http_status=200, api_code=101, retryable=False
                )
                session.request.assert_called_once()
                args, kwargs = session.request.call_args
                self.assertEqual(args[0], method)
                self.assertTrue(args[1].endswith("/profiles/profile-1/launch"))
                sent = kwargs["params"] if method == "GET" else kwargs["json"]
                self.assertEqual(sent["dirId"], "profile-1")
                self.assertIsNone(kwargs["json"] if method == "GET" else kwargs["params"])

    def test_missing_control_endpoint_does_not_expose_response(self):
        client, _ = self._client([])
        payload = {
            "code": 0,
            "data": {"status": "opened", "diagnostic": _SENTINEL, "url": _AUTHENTICATED_URL},
        }

        with (
            patch.object(client, "request", return_value=payload),
            patch.object(roxybrowser_client, "_apply_data_saver_open_args"),
            _capture_records(roxybrowser_client.logger) as records,
            self.assertRaises(RuntimeError) as raised,
        ):
            client._open_profile_by_id("profile-1", created_by_run=False)

        self._assert_private(raised.exception, records)
        self._assert_open_error(
            raised.exception, "missing_endpoint", http_status=None, api_code=None, retryable=False
        )

    def test_ws_only_response_does_not_expose_payload_or_endpoint(self):
        client, _ = self._client([])
        payload = {"code": 0, "data": {"debuggerWsUrl": _WS_ENDPOINT, "diagnostic": _SENTINEL}}

        with (
            patch.object(client, "request", return_value=payload),
            patch.object(roxybrowser_client, "_apply_data_saver_open_args"),
            _capture_records(roxybrowser_client.logger) as records,
            self.assertRaises(RuntimeError) as raised,
        ):
            client._open_profile_by_id("profile-1", created_by_run=False)

        self._assert_private(raised.exception, records)
        self._assert_open_error(
            raised.exception, "ws_only", http_status=None, api_code=None, retryable=False
        )

    def test_successful_open_returns_control_endpoint_without_logging_it(self):
        client, _ = self._client([])
        payload = {
            "code": 0,
            "data": {"webdriverUrl": _AUTHENTICATED_URL, "diagnostic": _SENTINEL},
        }

        with (
            patch.object(client, "request", return_value=payload),
            patch.object(roxybrowser_client, "_apply_data_saver_open_args"),
            _capture_records(roxybrowser_client.logger) as records,
        ):
            opened = client._open_profile_by_id("profile-1", created_by_run=True)

        self.assertEqual(opened.profile_id, "profile-1")
        self.assertEqual(opened.webdriver_url, _AUTHENTICATED_URL)
        self.assertIs(opened.raw, payload)
        self.assertTrue(opened.created_by_run)
        self._assert_private("", records)


class _RoxyOpenAdapterCleanupContracts:
    def setUp(self):
        self.opened = roxybrowser_client.RoxyOpenResult("profile-1", {}, created_by_run=True)
        self.client = Mock()
        self.client.open_profile.return_value = self.opened
        self.driver = Mock()
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(
            patch.object(roxybrowser_client, "RoxyBrowserClient", return_value=self.client)
        )
        self.build = self.patches.enter_context(
            patch.object(browser_selenium_adapter, "build_selenium_driver", return_value=self.driver)
        )
        self.patches.enter_context(patch.object(browser_selenium_adapter, "center_browser_window"))
        config = SimpleNamespace(
            ROXY_SELENIUM_TIMEOUT=47,
            ROXY_SCRIPT_TIMEOUT=11,
            ROXY_KEEP_BROWSER_OPEN=False,
        )
        self.driver_config = config
        self.patches.enter_context(patch("config.roxybrowser", config))

    def test_driver_build_failure_cleans_created_profile(self):
        original_error = RuntimeError("driver build failed")
        self.build.side_effect = original_error

        with self.assertRaises(RuntimeError) as raised:
            browser_profile_adapters._open_roxy()

        self.assertIs(raised.exception, original_error)
        self.client.cleanup_profile.assert_called_once_with(self.opened)

    def test_driver_build_failure_keeps_owned_browser_when_configured(self):
        self.driver_config.ROXY_KEEP_BROWSER_OPEN = True
        original_error = RuntimeError("driver build failed")
        self.build.side_effect = original_error

        with self.assertRaises(RuntimeError) as raised:
            browser_profile_adapters._open_roxy()

        self.assertIs(raised.exception, original_error)
        self.driver.quit.assert_not_called()
        self.client.cleanup_profile.assert_not_called()

    def test_timeout_setup_failures_quit_driver_and_cleanup_once(self):
        for method in ("set_page_load_timeout", "set_script_timeout"):
            with self.subTest(method=method):
                self.driver.reset_mock()
                self.client.cleanup_profile.reset_mock()
                original_error = RuntimeError(f"{method} failed")
                getattr(self.driver, method).side_effect = original_error
                try:
                    with self.assertRaises(RuntimeError) as raised:
                        browser_profile_adapters._open_roxy()
                finally:
                    getattr(self.driver, method).side_effect = None

                self.assertIs(raised.exception, original_error)
                self.driver.quit.assert_called_once_with()
                self.client.cleanup_profile.assert_called_once_with(self.opened)

    def test_cleanup_failure_does_not_mask_original_open_error(self):
        original_error = RuntimeError("driver build failed")
        self.build.side_effect = original_error
        self.client.cleanup_profile.side_effect = RuntimeError("cleanup failed")

        with self.assertRaises(RuntimeError) as raised:
            browser_profile_adapters._open_roxy()

        self.assertIs(raised.exception, original_error)
        self.client.cleanup_profile.assert_called_once_with(self.opened)


_DIAGNOSTIC_CONTRACTS = (
    "test_http_rejection_has_status_and_sanitized_diagnostic",
    "test_http_503_code_101_retains_retry_classification",
    "test_api_code_101_without_transient_marker_does_not_retry",
    "test_api_code_101_with_temporary_message_retries",
    "test_api_rejection_has_code_and_sanitized_diagnostic",
    "test_malformed_negative_api_code_is_sanitized",
    "test_open_transport_failure_is_sanitized",
    "test_templated_open_path_uses_sanitized_errors",
    "test_repeated_profile_id_template_uses_sanitized_errors",
    "test_create_path_is_not_treated_as_open_template",
    "test_roxy_error_infra_and_registration_retry_classification",
    "test_roxy_registration_retry_classification_uses_truncated_business_error",
    "test_registration_retry_policy_matches_original_errors_after_sanitizing",
    "test_http_registration_policy_only_sees_original_500_character_body",
    "test_http_400_temporary_body_is_retryable_after_sanitizing",
    "test_http_400_temporary_body_retries_without_leaking_response",
    "test_temporary_provider_rejection_retries_without_leaking_response",
    "test_open_profile_passes_operation_context_for_get_and_post",
    "test_missing_control_endpoint_does_not_expose_response",
    "test_ws_only_response_does_not_expose_payload_or_endpoint",
    "test_successful_open_returns_control_endpoint_without_logging_it",
)
_ADAPTER_CLEANUP_CONTRACTS = (
    "test_driver_build_failure_cleans_created_profile",
    "test_driver_build_failure_keeps_owned_browser_when_configured",
    "test_timeout_setup_failures_quit_driver_and_cleanup_once",
    "test_cleanup_failure_does_not_mask_original_open_error",
)


def _run_isolated_contract(test_case: unittest.TestCase, method: str) -> None:
    with tempfile.TemporaryDirectory(prefix="roxy-open-diagnostics-") as directory:
        root = Path(directory).resolve()
        if root.is_relative_to(sandbox.PROJECT_ROOT):
            test_case.fail("isolated contract root must be outside the repository")
        (root / "empty.env").write_text("", encoding="utf-8")
        process = sandbox.launch(_TEST_FILE, root, "--contract", method)
        try:
            stdout, stderr = process.communicate(timeout=3 * sandbox.WORKER_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
            test_case.fail(f"isolated contract timed out: {method}\n{stdout}\n{stderr}")
        test_case.assertEqual(process.returncode, 0, f"{method}\n{stdout}\n{stderr}")


def _isolated_method(method: str):
    def run(self):
        _run_isolated_contract(self, method)

    run.__name__ = method
    return run


if _IS_CONTRACT_CHILD:
    class RoxyOpenDiagnosticsTests(_RoxyOpenDiagnosticsContracts, unittest.TestCase):
        pass


    class RoxyOpenAdapterCleanupTests(_RoxyOpenAdapterCleanupContracts, unittest.TestCase):
        pass
else:
    class RoxyOpenDiagnosticsTests(unittest.TestCase):
        pass


    class RoxyOpenAdapterCleanupTests(unittest.TestCase):
        pass


    for _method in _DIAGNOSTIC_CONTRACTS:
        setattr(RoxyOpenDiagnosticsTests, _method, _isolated_method(_method))
    for _method in _ADAPTER_CLEANUP_CONTRACTS:
        setattr(RoxyOpenAdapterCleanupTests, _method, _isolated_method(_method))


def _run_child_contract(method: str) -> int:
    global roxybrowser_client, browser_profile_adapters, browser_selenium_adapter

    _db, _app_state_db, violations = sandbox.bootstrap(_TEST_FILE)
    from core import browser_profile_adapters as profile_adapters
    from core import browser_selenium_adapter as selenium_adapter
    from core import roxybrowser_client as roxy_client

    roxybrowser_client = roxy_client
    browser_profile_adapters = profile_adapters
    browser_selenium_adapter = selenium_adapter
    if method in _DIAGNOSTIC_CONTRACTS:
        test_case = RoxyOpenDiagnosticsTests(method)
    elif method in _ADAPTER_CLEANUP_CONTRACTS:
        test_case = RoxyOpenAdapterCleanupTests(method)
    else:
        raise ValueError(f"unknown isolated contract: {method}")

    result = unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite([test_case]))
    if violations:
        print(f"forbidden sandbox access: {violations}", file=sys.stderr)
    return 0 if result.wasSuccessful() and not violations else 1


if __name__ == "__main__":
    if _IS_CONTRACT_CHILD:
        raise SystemExit(_run_child_contract(sys.argv[2]))
    unittest.main()

import sqlite3
import unittest
from unittest.mock import Mock, call, patch
from urllib.parse import parse_qs, urlparse

from config import email as email_config
from config import twofa as twofa_config
from core.browser_transport import BrowserPageTransport, _ScriptResponse
from core.chatgpt_session_auth import (
    _follow_reauth,
    _is_reauth_retryable_error,
    _trigger_reauth,
)
from core.gmail_api_url_client import GmailApiUrlError
from core.twofa_setup import setup_2fa

EXPECTED_TWOFA_OTP_MAX_WAIT = int(getattr(twofa_config, "TWOFA_OTP_MAX_WAIT", 90) or 90)


class AccountExportTwofaTransportTests(unittest.TestCase):
    def setUp(self):
        def block_access(*_args, **_kwargs):
            self.fail("Unexpected SQLite or network access in offline 2FA test")

        for target in (
            "socket.socket.connect",
            "socket.socket.connect_ex",
            "socket.socket.sendto",
            "socket.getaddrinfo",
            "requests.sessions.Session.request",
            "curl_cffi.requests.Session.request",
            "curl_cffi.requests.AsyncSession.request",
            "curl_cffi.Curl.perform",
            "curl_cffi.AsyncCurl.add_handle",
        ):
            patcher = patch(target, side_effect=block_access)
            guard = patcher.start()
            self.addCleanup(patcher.stop)
            self.addCleanup(guard.assert_not_called)
        sqlite_guard = patch.object(sqlite3, "connect", side_effect=block_access)
        sqlite_mock = sqlite_guard.start()
        self.addCleanup(sqlite_guard.stop)
        self.addCleanup(sqlite_mock.assert_not_called)
        email_service = patch.object(email_config, "USE_EMAIL_SERVICE", True)
        email_service.start()
        self.addCleanup(email_service.stop)

    def test_rate_limit_reauth_error_is_retryable(self):
        self.assertTrue(_is_reauth_retryable_error(RuntimeError("HTTP 429: rate_limit_exceeded")))

    def test_reauth_script_timeout_is_retryable(self):
        from selenium.common.exceptions import TimeoutException

        self.assertTrue(
            _is_reauth_retryable_error(
                TimeoutException("Message: script timeout\n  (Session info: chrome=153.0.8010.27)")
            )
        )

    @patch("core.twofa_setup.human_delay")
    @patch("core.twofa_setup._activate_totp")
    @patch(
        "core.twofa_setup._enroll_totp",
        side_effect=[RuntimeError('HTTP 500: {"detail":"Request timeout"}'), ("SECRET", "session-id")],
    )
    @patch("core.twofa_setup.fetch_session", return_value={"accessToken": "home-token"})
    @patch("core.twofa_setup._open_twofa_action")
    def test_setup_2fa_retries_transient_enroll_timeout(
        self,
        open_action,
        fetch_session,
        enroll_totp,
        activate_totp,
        _human_delay,
    ):
        secret = setup_2fa(Mock(), "user@example.com")

        self.assertEqual(secret, "SECRET")
        self.assertEqual(enroll_totp.call_count, 2)
        activate_totp.assert_called_once_with(
            enroll_totp.call_args.args[0],
            "home-token",
            "SECRET",
            "session-id",
        )
        open_action.assert_called_once()
        fetch_session.assert_called_once()

    @patch("core.twofa_setup.human_delay")
    @patch("core.twofa_setup._activate_totp")
    @patch("core.twofa_setup._enroll_totp", side_effect=RuntimeError("HTTP 401: unauthorized"))
    @patch("core.twofa_setup.fetch_session", return_value={"accessToken": "home-token"})
    @patch("core.twofa_setup._open_twofa_action")
    def test_setup_2fa_does_not_retry_non_transient_enroll_error(
        self,
        _open_action,
        _fetch_session,
        enroll_totp,
        activate_totp,
        _human_delay,
    ):
        with self.assertRaisesRegex(RuntimeError, "HTTP 401"):
            setup_2fa(Mock(), "user@example.com")

        enroll_totp.assert_called_once()
        activate_totp.assert_not_called()

    @patch("core.twofa_setup.human_delay")
    @patch(
        "core.twofa_setup._activate_totp",
        side_effect=RuntimeError('HTTP 500: {"detail":"Request timeout"}'),
    )
    @patch("core.twofa_setup._enroll_totp", return_value=("SECRET", "session-id"))
    @patch("core.twofa_setup.fetch_session", return_value={"accessToken": "home-token"})
    @patch("core.twofa_setup._open_twofa_action")
    def test_setup_2fa_does_not_retry_transient_activate_timeout(
        self,
        _open_action,
        _fetch_session,
        _enroll_totp,
        activate_totp,
        _human_delay,
    ):
        with self.assertRaisesRegex(RuntimeError, "2FA activate failed"):
            setup_2fa(Mock(), "user@example.com")

        activate_totp.assert_called_once()

    @patch("core.twofa_setup._activate_totp")
    @patch("core.twofa_setup._enroll_totp", return_value=("SECRET", "session-id"))
    @patch("core.twofa_setup.fetch_session", return_value={"accessToken": "home-token"})
    @patch("core.twofa_setup._open_twofa_action")
    @patch("core.twofa_setup.human_delay")
    @patch("core.chatgpt_bootstrap.authenticated_bootstrap")
    def test_setup_twofa_wraps_raw_cloak_driver_before_navigation(
        self, bootstrap, _human_delay, open_action, fetch, enroll, activate,
    ):
        class RawCloakDriver:
            def __init__(self):
                self.execute_async_script = Mock()
                self.get_cookie = Mock(return_value={"value": "device"})

        driver = RawCloakDriver()
        self.assertEqual(setup_2fa(driver, "user@example.com", access_token="stored-token"), "SECRET")

        for operation in (bootstrap, open_action, enroll, activate):
            self.assertIsInstance(operation.call_args.args[0], BrowserPageTransport)
            self.assertIs(operation.call_args.args[0].driver, driver)
        fetch.assert_not_called()

    def test_setup_with_reauth_does_not_fall_back_to_the_existing_session(self):
        transport = Mock()
        error = RuntimeError("HTTP 401: recent_auth_required")

        with (
            patch("core.email_provider.snapshot_verification_code", return_value=None),
            patch("core.twofa_setup._trigger_reauth", side_effect=error) as trigger,
            patch("core.twofa_setup.human_delay"),
            patch("core.twofa_setup._open_twofa_action") as open_action,
            patch("core.twofa_setup.fetch_session") as fetch_session,
            patch("core.twofa_setup._enroll_totp") as enroll,
            self.assertRaises(RuntimeError) as raised,
        ):
            setup_2fa(transport, "user@example.com", reauth=True, retry_enroll=False)

        self.assertIs(raised.exception, error)
        trigger.assert_called_once_with(transport, "user@example.com")
        open_action.assert_not_called()
        fetch_session.assert_not_called()
        enroll.assert_not_called()
    def test_reauth_uses_password_reauth_route_to_trigger_new_otp(self):
        transport = Mock()
        transport.device_id = "device-id"
        transport.get_nextauth_headers.return_value = {}
        csrf_response = Mock()
        csrf_response.json.return_value = {"csrfToken": "csrf-token"}
        auth_response = Mock()
        auth_response.json.return_value = {"url": "https://auth.openai.com/api/accounts/authorize?state=state"}
        transport.get.return_value = csrf_response
        transport.post.return_value = auth_response

        auth_url = _trigger_reauth(transport, "user@example.com")

        self.assertIn("auth.openai.com", auth_url)
        signin_url = transport.post.call_args.args[0]
        query = parse_qs(urlparse(signin_url).query)
        self.assertEqual(query.get("connection"), ["password"])
        self.assertEqual(query.get("reauth"), ["password"])
        self.assertEqual(query.get("login_hint"), ["user@example.com"])
        self.assertNotIn("prompt", query)
        self.assertNotIn("screen_hint", query)

    def test_reauth_reports_non_json_csrf_response_context(self):
        transport = Mock()
        transport.get_nextauth_headers.return_value = {}
        csrf_response = Mock(status_code=200, url="https://chatgpt.com/api/auth/csrf")
        csrf_response.json.side_effect = ValueError("empty response")
        transport.get.return_value = csrf_response

        with self.assertRaisesRegex(RuntimeError, "re-auth CSRF response is not JSON") as raised:
            _trigger_reauth(transport, "user@example.com")

        self.assertIn("status=200", str(raised.exception))
        self.assertIn("api/auth/csrf", str(raised.exception))
        self.assertNotIn("empty response", str(raised.exception))

    def test_reauth_rejects_password_page_before_waiting_for_otp(self):
        transport = Mock()
        transport.get_auth_navigate_headers.return_value = {}
        response = Mock(url="https://auth.openai.com/log-in/password")
        transport.get.return_value = response

        with self.assertRaisesRegex(RuntimeError, "email-verification"):
            _follow_reauth(transport, "https://auth.openai.com/api/accounts/authorize?state=state")

    def test_reauth_does_not_resend_email_otp_after_authorize_redirect(self):
        transport = Mock()
        transport.get_auth_navigate_headers.return_value = {}
        response = Mock(url="https://auth.openai.com/email-verification")
        transport.get.return_value = response

        with (
            patch("core.chatgpt_session_auth.time"),
            patch("core.openai_auth.send_email_otp") as send_email_otp,
        ):
            final_url = _follow_reauth(
                transport,
                "https://auth.openai.com/api/accounts/authorize?state=state",
            )

        self.assertEqual(final_url, "https://auth.openai.com/email-verification")
        send_email_otp.assert_not_called()

    def test_reauth_snapshots_stale_otp_and_acknowledges_only_validated_code(self):
        transport = Mock()
        events = []

        def snapshot(email, *, stage):
            events.append(("snapshot", email, stage))
            return "111111"

        def validate(_session, code):
            events.append(("validate", code))
            return "continue-url"

        def acknowledge(email, code, *, stage):
            events.append(("acknowledge", email, code, stage))

        with (
            patch("core.twofa_setup.time", Mock(time=Mock(return_value=100.0))),
            patch("core.twofa_setup.human_delay"),
            patch("core.twofa_setup._trigger_reauth", return_value="auth-url"),
            patch("core.twofa_setup._follow_reauth"),
            patch("core.twofa_setup._validate_reauth_otp", side_effect=validate),
            patch("core.twofa_setup._exchange_new_token", return_value="reauth-token"),
            patch("core.twofa_setup._enroll_totp", return_value=("SECRET", "session-id")),
            patch("core.twofa_setup._activate_totp"),
            patch("core.email_provider.snapshot_verification_code", side_effect=snapshot),
            patch("core.email_provider.wait_for_otp", return_value="222222") as wait_for_otp,
            patch("core.email_provider.acknowledge_verification_code", side_effect=acknowledge),
        ):
            secret = setup_2fa(transport, "user@example.com", reauth=True)

        self.assertEqual(secret, "SECRET")
        wait_for_otp.assert_called_once_with(
            "user@example.com",
            after_ts=100.0,
            before_code="111111",
            max_wait=EXPECTED_TWOFA_OTP_MAX_WAIT,
            stage="twofa_reauth_email_otp",
        )
        self.assertEqual(
            events,
            [
                ("snapshot", "user@example.com", "twofa_reauth_request"),
                ("validate", "222222"),
                ("acknowledge", "user@example.com", "222222", "twofa_reauth_email_otp"),
            ],
        )

    def test_reauth_does_not_acknowledge_rejected_otp(self):
        transport = Mock()
        with (
            patch("core.twofa_setup.time", Mock(time=Mock(return_value=100.0))),
            patch("core.twofa_setup.human_delay"),
            patch("core.twofa_setup._trigger_reauth", return_value="auth-url"),
            patch("core.twofa_setup._follow_reauth"),
            patch("core.twofa_setup._validate_reauth_otp", side_effect=RuntimeError("rejected")),
            patch("core.twofa_setup._exchange_new_token") as exchange_token,
            patch("core.twofa_setup._enroll_totp") as enroll_totp,
            patch("core.email_provider.snapshot_verification_code", return_value=None),
            patch("core.email_provider.wait_for_otp", return_value="111111"),
            patch("core.email_provider.acknowledge_verification_code") as acknowledge,
            self.assertRaisesRegex(RuntimeError, "rejected"),
        ):
            setup_2fa(transport, "user@example.com", reauth=True)

        acknowledge.assert_not_called()
        exchange_token.assert_not_called()
        enroll_totp.assert_not_called()

    def test_wrong_reauth_otp_logs_in_again_and_fetches_fresh_code(self):
        transport = Mock()
        with (
            patch("core.twofa_setup.time", Mock(time=Mock(side_effect=[100.0, 200.0]))),
            patch("core.twofa_setup.human_delay"),
            patch("core.twofa_setup.time.sleep"),
            patch("core.twofa_setup._trigger_reauth", side_effect=["first-auth-url", "second-auth-url"]) as trigger_reauth,
            patch("core.twofa_setup._follow_reauth") as follow_reauth,
            patch(
                "core.twofa_setup._validate_reauth_otp",
                side_effect=[
                    RuntimeError('HTTP 401: {"code":"wrong_email_otp_code"}'),
                    "continue-url",
                ],
            ) as validate_otp,
            patch("core.twofa_setup._exchange_new_token", return_value="reauth-token") as exchange_token,
            patch("core.twofa_setup._enroll_totp", return_value=("SECRET", "session-id")) as enroll_totp,
            patch("core.twofa_setup._activate_totp") as activate_totp,
            patch("core.email_provider.snapshot_verification_code", return_value=None) as snapshot,
            patch("core.email_provider.wait_for_otp", side_effect=["111111", "222222"]) as wait_for_otp,
            patch("core.email_provider.acknowledge_verification_code") as acknowledge,
            patch("core.openai_auth.send_email_otp") as resend_otp,
        ):
            secret = setup_2fa(transport, "user@example.com", reauth=True)

        self.assertEqual(secret, "SECRET")
        self.assertEqual(
            trigger_reauth.call_args_list,
            [
                call(transport, "user@example.com"),
                call(transport, "user@example.com"),
            ],
        )
        self.assertEqual(
            follow_reauth.call_args_list,
            [call(transport, "first-auth-url"), call(transport, "second-auth-url")],
        )
        self.assertEqual(
            wait_for_otp.call_args_list,
            [
                call(
                    "user@example.com",
                    after_ts=100.0,
                    before_code=None,
                    max_wait=EXPECTED_TWOFA_OTP_MAX_WAIT,
                    stage="twofa_reauth_email_otp",
                ),
                call(
                    "user@example.com",
                    after_ts=200.0,
                    before_code="111111",
                    max_wait=EXPECTED_TWOFA_OTP_MAX_WAIT,
                    stage="twofa_reauth_email_otp",
                ),
            ],
        )
        self.assertEqual(
            validate_otp.call_args_list,
            [call(transport, "111111"), call(transport, "222222")],
        )
        self.assertEqual(
            snapshot.call_args_list,
            [call("user@example.com", stage="twofa_reauth_request")] * 2,
        )
        acknowledge.assert_called_once_with(
            "user@example.com", "222222", stage="twofa_reauth_email_otp"
        )
        resend_otp.assert_called_once_with(
            transport,
            referer="https://auth.openai.com/email-verification",
        )
        transport.navigate.assert_called_once_with("https://chatgpt.com/")
        exchange_token.assert_called_once_with(transport, "continue-url")
        enroll_totp.assert_called_once_with(transport, "reauth-token")
        activate_totp.assert_called_once_with(transport, "reauth-token", "SECRET", "session-id")

    def test_invalid_auth_step_reauth_logs_in_again_and_fetches_fresh_code(self):
        transport = Mock()
        with (
            patch("core.twofa_setup.time", Mock(time=Mock(side_effect=[100.0, 200.0]))),
            patch("core.twofa_setup.human_delay"),
            patch("core.twofa_setup.time.sleep"),
            patch("core.twofa_setup._trigger_reauth", side_effect=["first-auth-url", "second-auth-url"]) as trigger_reauth,
            patch("core.twofa_setup._follow_reauth"),
            patch(
                "core.twofa_setup._validate_reauth_otp",
                side_effect=[
                    RuntimeError('HTTP 400: {"code":"invalid_auth_step"}'),
                    "continue-url",
                ],
            ) as validate_otp,
            patch("core.twofa_setup._exchange_new_token", return_value="reauth-token") as exchange_token,
            patch("core.twofa_setup._enroll_totp", return_value=("SECRET", "session-id")) as enroll_totp,
            patch("core.twofa_setup._activate_totp") as activate_totp,
            patch("core.email_provider.snapshot_verification_code", return_value=None),
            patch("core.email_provider.wait_for_otp", side_effect=["111111", "222222"]) as wait_for_otp,
            patch("core.email_provider.acknowledge_verification_code"),
            patch("core.openai_auth.send_email_otp"),
        ):
            secret = setup_2fa(transport, "user@example.com", reauth=True)

        self.assertEqual(secret, "SECRET")
        self.assertEqual(trigger_reauth.call_count, 2)
        self.assertEqual(
            wait_for_otp.call_args_list,
            [
                call(
                    "user@example.com",
                    after_ts=100.0,
                    before_code=None,
                    max_wait=EXPECTED_TWOFA_OTP_MAX_WAIT,
                    stage="twofa_reauth_email_otp",
                ),
                call(
                    "user@example.com",
                    after_ts=200.0,
                    before_code="111111",
                    max_wait=EXPECTED_TWOFA_OTP_MAX_WAIT,
                    stage="twofa_reauth_email_otp",
                ),
            ],
        )
        self.assertEqual(validate_otp.call_args_list, [call(transport, "111111"), call(transport, "222222")])
        exchange_token.assert_called_once_with(transport, "continue-url")
        enroll_totp.assert_called_once_with(transport, "reauth-token")
        activate_totp.assert_called_once_with(transport, "reauth-token", "SECRET", "session-id")

    def test_reauth_retries_once_on_selenium_script_timeout(self):
        from selenium.common.exceptions import TimeoutException

        transport = Mock()
        with (
            patch("core.twofa_setup.time", Mock(time=Mock(side_effect=[100.0, 200.0]))),
            patch("core.twofa_setup.human_delay"),
            patch("core.twofa_setup.time.sleep"),
            patch(
                "core.twofa_setup._trigger_reauth",
                side_effect=[TimeoutException("Message: script timeout"), "second-auth-url"],
            ) as trigger_reauth,
            patch("core.twofa_setup._follow_reauth"),
            patch("core.twofa_setup._validate_reauth_otp", return_value="continue-url") as validate_otp,
            patch("core.twofa_setup._exchange_new_token", return_value="reauth-token") as exchange_token,
            patch("core.twofa_setup._enroll_totp", return_value=("SECRET", "session-id")) as enroll_totp,
            patch("core.twofa_setup._activate_totp") as activate_totp,
            patch("core.email_provider.snapshot_verification_code", return_value=None),
            patch("core.email_provider.wait_for_otp", return_value="222222") as wait_for_otp,
            patch("core.email_provider.acknowledge_verification_code"),
            patch("core.openai_auth.send_email_otp"),
        ):
            secret = setup_2fa(transport, "user@example.com", reauth=True)

        self.assertEqual(secret, "SECRET")
        self.assertEqual(trigger_reauth.call_count, 2)
        self.assertEqual(
            wait_for_otp.call_args_list,
            [
                call(
                    "user@example.com",
                    after_ts=200.0,
                    before_code=None,
                    max_wait=EXPECTED_TWOFA_OTP_MAX_WAIT,
                    stage="twofa_reauth_email_otp",
                ),
            ],
        )
        self.assertEqual(validate_otp.call_args_list, [call(transport, "222222")])
        exchange_token.assert_called_once_with(transport, "continue-url")
        enroll_totp.assert_called_once_with(transport, "reauth-token")
        activate_totp.assert_called_once_with(transport, "reauth-token", "SECRET", "session-id")

    def test_reauth_retries_when_provider_does_not_publish_a_new_otp(self):
        transport = Mock()
        with (
            patch("core.twofa_setup.time", Mock(time=Mock(side_effect=[100.0, 200.0]))),
            patch("core.twofa_setup.human_delay"),
            patch("core.twofa_setup.time.sleep"),
            patch("core.twofa_setup._trigger_reauth", side_effect=["first-auth-url", "second-auth-url"]) as trigger_reauth,
            patch("core.twofa_setup._follow_reauth") as follow_reauth,
            patch("core.twofa_setup._validate_reauth_otp", return_value="continue-url") as validate_otp,
            patch("core.twofa_setup._exchange_new_token", return_value="reauth-token"),
            patch("core.twofa_setup._enroll_totp", return_value=("SECRET", "session-id")),
            patch("core.twofa_setup._activate_totp"),
            patch("core.email_provider.snapshot_verification_code", return_value=None),
            patch(
                "core.email_provider.wait_for_otp",
                side_effect=[
                    GmailApiUrlError("Timeout after 60s waiting for new OTP"),
                    "222222",
                ],
            ) as wait_for_otp,
            patch("core.email_provider.acknowledge_verification_code"),
            patch("core.openai_auth.send_email_otp"),
        ):
            secret = setup_2fa(transport, "user@example.com", reauth=True)

        self.assertEqual(secret, "SECRET")
        self.assertEqual(trigger_reauth.call_count, 2)
        self.assertEqual(
            follow_reauth.call_args_list,
            [call(transport, "first-auth-url"), call(transport, "second-auth-url")],
        )
        self.assertEqual(
            wait_for_otp.call_args_list,
            [
                call(
                    "user@example.com",
                    after_ts=100.0,
                    before_code=None,
                    max_wait=EXPECTED_TWOFA_OTP_MAX_WAIT,
                    stage="twofa_reauth_email_otp",
                ),
                call(
                    "user@example.com",
                    after_ts=200.0,
                    before_code=None,
                    max_wait=EXPECTED_TWOFA_OTP_MAX_WAIT,
                    stage="twofa_reauth_email_otp",
                ),
            ],
        )
        validate_otp.assert_called_once_with(transport, "222222")

    def test_reauth_rate_limit_uses_long_exponential_backoff(self):
        transport = Mock()
        rate_limit_error = RuntimeError(
            "re-auth rate_limit_exceeded: OpenAI 限制了认证请求频率: "
            "https://auth.openai.com/error?errorCode=rate_limit_exceeded"
        )
        with (
            patch("core.twofa_setup.time", Mock(time=Mock(side_effect=[100.0, 200.0, 300.0]))),
            patch("core.twofa_setup.human_delay") as human_delay,
            patch("core.twofa_setup._trigger_reauth", side_effect=["first-url", "second-url", "third-url"]),
            patch("core.twofa_setup._follow_reauth", side_effect=[rate_limit_error, rate_limit_error, "email-url"]),
            patch("core.twofa_setup._validate_reauth_otp", return_value="continue-url"),
            patch("core.twofa_setup._exchange_new_token", return_value="reauth-token"),
            patch("core.twofa_setup._enroll_totp", return_value=("SECRET", "session-id")),
            patch("core.twofa_setup._activate_totp"),
            patch("core.email_provider.wait_for_otp", return_value="333333"),
            patch("core.email_provider.snapshot_verification_code", return_value=None),
            patch("core.email_provider.acknowledge_verification_code"),
            patch("core.openai_auth.send_email_otp"),
        ):
            secret = setup_2fa(transport, "user@example.com", reauth=True)

        self.assertEqual(secret, "SECRET")
        retry_backoffs = [
            (call.kwargs["minimum"], call.kwargs["maximum"])
            for call in human_delay.call_args_list
            if call.kwargs.get("minimum") is not None
        ]
        self.assertEqual(retry_backoffs, [(15.0, 18.75), (30.0, 37.5)])

    @patch("core.twofa_setup.human_delay")
    @patch("core.twofa_setup._activate_totp")
    @patch("core.twofa_setup._enroll_totp", return_value=("SECRET", "session-id"))
    @patch("core.twofa_setup._exchange_new_token", return_value="reauth-token")
    @patch("core.twofa_setup._validate_reauth_otp", return_value="continue-url")
    @patch("core.twofa_setup._follow_reauth")
    @patch("core.twofa_setup._trigger_reauth", return_value="auth-url")
    @patch("core.email_provider.snapshot_verification_code", return_value=None)
    @patch("core.email_provider.acknowledge_verification_code")
    @patch("core.email_provider.wait_for_otp", return_value="123456")
    def test_saved_account_twofa_retry_uses_email_reauth(
        self,
        wait_for_otp,
        _acknowledge,
        _snapshot,
        trigger_reauth,
        follow_reauth,
        validate_otp,
        exchange_token,
        enroll_totp,
        activate_totp,
        _human_delay,
    ):
        transport = Mock()

        secret = setup_2fa(transport, "user@example.com", reauth=True)

        self.assertEqual(secret, "SECRET")
        trigger_reauth.assert_called_once_with(transport, "user@example.com")
        follow_reauth.assert_called_once_with(transport, "auth-url")
        wait_for_otp.assert_called_once()
        validate_otp.assert_called_once_with(transport, "123456")
        exchange_token.assert_called_once_with(transport, "continue-url")
        enroll_totp.assert_called_once_with(transport, "reauth-token")
        activate_totp.assert_called_once_with(transport, "reauth-token", "SECRET", "session-id")

    @patch("core.twofa_setup.human_delay")
    @patch("core.twofa_setup._activate_totp")
    @patch("core.twofa_setup._enroll_totp", return_value=("SECRET", "session-id"))
    @patch("core.twofa_setup.fetch_session", return_value={"accessToken": "home-token"})
    @patch("core.email_provider.wait_for_otp")
    def test_setup_2fa_uses_home_action_without_email_reauth(
        self,
        wait_for_otp,
        fetch_session,
        enroll_totp,
        activate_totp,
        _human_delay,
    ):
        transport = Mock()
        events = []
        transport.navigate.side_effect = lambda *_args, **_kwargs: events.append("action")
        fetch_session.side_effect = lambda *_args: events.append("home_session") or {"accessToken": "home-token"}
        enroll_totp.side_effect = lambda *_args: events.append("enroll") or ("SECRET", "session-id")
        activate_totp.side_effect = lambda *_args: events.append("activate")

        secret = setup_2fa(transport, "user@example.com")

        self.assertEqual(secret, "SECRET")
        self.assertEqual(events, ["action", "home_session", "enroll", "activate"])
        transport.navigate.assert_called_once_with(
            "https://chatgpt.com/?action=enable&factor=totp",
            referer="https://chatgpt.com/",
        )
        fetch_session.assert_called_once_with(transport)
        enroll_totp.assert_called_once_with(transport, "home-token")
        activate_totp.assert_called_once_with(
            transport,
            "home-token",
            "SECRET",
            "session-id",
        )
        wait_for_otp.assert_not_called()

    @patch("core.chatgpt_bootstrap.authenticated_bootstrap")
    @patch("core.twofa_setup._open_twofa_action")
    @patch("core.twofa_setup.fetch_session")
    @patch("core.twofa_setup._enroll_totp", return_value=("SECRET", "session-id"))
    @patch("core.twofa_setup._activate_totp")
    @patch("core.twofa_setup.human_delay")
    def test_setup_2fa_uses_explicit_token_without_fetching_stale_session(
        self,
        _human_delay,
        activate_totp,
        enroll_totp,
        fetch_session,
        open_action,
        bootstrap,
    ):
        for bootstrap_error in (None, RuntimeError("optional bootstrap failed")):
            with self.subTest(bootstrap_error=bootstrap_error):
                transport = Mock()
                bootstrap.side_effect = bootstrap_error
                for operation in (bootstrap, open_action, fetch_session, enroll_totp, activate_totp):
                    operation.reset_mock()

                secret = setup_2fa(transport, "user@example.com", access_token="oauth-token")

                self.assertEqual(secret, "SECRET")
                bootstrap.assert_called_once_with(transport, "oauth-token", strict=False, include_plan_check=False)
                open_action.assert_called_once_with(transport)
                fetch_session.assert_not_called()
                enroll_totp.assert_called_once_with(transport, "oauth-token")
                activate_totp.assert_called_once_with(transport, "oauth-token", "SECRET", "session-id")

    @patch("core.twofa_setup.human_delay")
    @patch("core.twofa_setup._activate_totp")
    @patch("core.twofa_setup._enroll_totp", return_value=("SECRET", "session-id"))
    @patch("core.twofa_setup.fetch_session", return_value={"accessToken": "home-token"})
    def test_setup_2fa_opens_home_action_for_protocol_session(
        self,
        fetch_session,
        enroll_totp,
        activate_totp,
        _human_delay,
    ):
        response = Mock()

        class ProtocolSession:
            device_id = "device-id"

            def get_chatgpt_navigate_headers(self, referer="https://chatgpt.com/"):
                return {"referer": referer}

            def get(self, url, **kwargs):
                self.request = (url, kwargs)
                return response

        session = ProtocolSession()

        secret = setup_2fa(session, "user@example.com")

        self.assertEqual(secret, "SECRET")
        self.assertEqual(
            session.request,
            (
                "https://chatgpt.com/?action=enable&factor=totp",
                {
                    "headers": {"referer": "https://chatgpt.com/"},
                    "allow_redirects": True,
                },
            ),
        )
        response.raise_for_status.assert_called_once_with()
        fetch_session.assert_called_once_with(session)
        enroll_totp.assert_called_once_with(session, "home-token")
        activate_totp.assert_called_once_with(
            session,
            "home-token",
            "SECRET",
            "session-id",
        )

    @patch("core.twofa_setup._open_twofa_action")
    @patch("core.twofa_setup.fetch_session", return_value={"accessToken": "home-token"})
    @patch("core.twofa_setup._enroll_totp", return_value=("SECRET", "session-id"))
    @patch("core.twofa_setup._activate_totp")
    @patch("core.twofa_setup.human_delay")
    def test_setup_2fa_without_reauth_uses_home_action(
        self,
        _human_delay,
        _activate,
        _enroll,
        fetch_session,
        open_action,
    ):
        transport = Mock()

        setup_2fa(transport, "user@example.com")

        open_action.assert_called_once_with(transport)
        fetch_session.assert_called_once_with(transport)

    def test_browser_request_sets_and_restores_script_timeout(self):
        driver = Mock()
        driver.current_url = "https://chatgpt.com/"
        driver.script_timeout = 47
        driver.execute_async_script.return_value = {
            "status": 200,
            "url": "https://chatgpt.com/api/test",
            "text": "{\"ok\":true}",
            "json": {"ok": True},
        }

        response = BrowserPageTransport(driver).get("https://chatgpt.com/api/test")

        self.assertIsInstance(response, _ScriptResponse)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(driver.set_script_timeout.call_args_list[0].args, (47,))
        self.assertEqual(driver.set_script_timeout.call_args_list[-1].args, (47,))

    def test_browser_request_propagates_script_timeout(self):
        driver = Mock()
        driver.current_url = "https://chatgpt.com/"
        driver.script_timeout = 47
        driver.execute_async_script.side_effect = RuntimeError("script timeout")

        with self.assertRaisesRegex(RuntimeError, "script timeout"):
            BrowserPageTransport(driver).get("https://chatgpt.com/api/test")

        self.assertEqual(driver.set_script_timeout.call_args_list[-1].args, (47,))

    def test_browser_request_falls_back_to_configured_script_timeout(self):
        from config import roxybrowser

        driver = Mock(spec=["current_url", "set_script_timeout", "execute_async_script"])
        driver.current_url = "https://chatgpt.com/"
        driver.execute_async_script.return_value = {
            "status": 200,
            "url": "https://chatgpt.com/api/test",
            "text": "{\"ok\":true}",
            "json": {"ok": True},
        }

        response = BrowserPageTransport(driver).get("https://chatgpt.com/api/test")

        self.assertIsInstance(response, _ScriptResponse)
        self.assertEqual(response.status_code, 200)
        expected_timeout = int(getattr(roxybrowser, "ROXY_SCRIPT_TIMEOUT", 90) or 90)
        self.assertEqual(driver.set_script_timeout.call_args_list, [call(expected_timeout)])
        script = driver.execute_async_script.call_args.args[0]
        self.assertIn("AbortController", script)
        self.assertIn("setTimeout", script)


if __name__ == "__main__":
    unittest.main()

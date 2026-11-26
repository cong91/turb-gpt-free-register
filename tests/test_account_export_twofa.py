import unittest
from unittest.mock import Mock, call, patch

from core.browser_transport import _ScriptResponse
from core.chatgpt_session_auth import reauth_login_after_session_timeout


class SessionReauthRecoveryTests(unittest.TestCase):
    def test_retryable_csrf_failure_restarts_auth_and_navigates_the_callback(self):
        email = "user@example.invalid"
        csrf_url = "https://chatgpt.com/api/auth/csrf"
        auth_url = "https://auth.openai.com/authorize?state=fixture"
        otp_url = "https://auth.openai.com/email-verification"
        callback_url = "https://chatgpt.com/api/auth/callback/openai?code=fixture"
        session = Mock(device_id="device")
        session.get_nextauth_headers.return_value = {}
        session.get_auth_navigate_headers.return_value = {}
        session.get_auth_headers.return_value = {}
        session.get.side_effect = [
            TimeoutError("CSRF request timed out"),
            _ScriptResponse({"status": 200, "url": csrf_url, "json": {"csrfToken": "csrf-fixture"}}),
            _ScriptResponse({"status": 200, "url": otp_url}),
        ]
        session.post.side_effect = [
            _ScriptResponse({"status": 200, "json": {"url": auth_url}}),
            _ScriptResponse({"status": 200, "json": {"continue_url": callback_url}}),
        ]

        with (
            patch("core.chatgpt_session_auth.time", Mock(time=Mock(side_effect=[100.0, 200.0]))),
            patch("core.chatgpt_session_auth.human_delay"),
            patch("core.email_provider.snapshot_verification_code", return_value=None),
            patch("core.email_provider.wait_for_otp", return_value="123456") as wait_for_otp,
            patch("core.email_provider.acknowledge_verification_code") as acknowledge,
            patch("core.openai_auth.send_email_otp") as resend,
        ):
            reauth_login_after_session_timeout(session, email)

        self.assertEqual([request.args[0] for request in session.get.call_args_list], [csrf_url, csrf_url, auth_url])
        self.assertEqual(session.navigate.call_args_list, [call("https://chatgpt.com/"), call(callback_url)])
        resend.assert_called_once_with(session, referer=otp_url)
        wait_for_otp.assert_called_once_with(
            email, after_ts=200.0, before_code=None, stage="registration_reauth_email_otp",
        )
        acknowledge.assert_called_once_with(email, "123456", stage="registration_reauth_email_otp")

    def test_reauth_stops_on_non_retryable_csrf_responses(self):
        csrf_url = "https://chatgpt.com/api/auth/csrf"
        for status in (400, 403):
            with self.subTest(status=status):
                session = Mock()
                session.get.return_value = _ScriptResponse({"status": status, "url": csrf_url})
                with (
                    patch("core.email_provider.snapshot_verification_code", return_value=None),
                    patch("core.email_provider.wait_for_otp") as wait_for_otp,
                    self.assertRaisesRegex(RuntimeError, f"HTTP {status}"),
                ):
                    reauth_login_after_session_timeout(session, "user@example.invalid")

                self.assertEqual([request.args[0] for request in session.get.call_args_list], [csrf_url])
                session.post.assert_not_called()
                session.navigate.assert_not_called()
                wait_for_otp.assert_not_called()


if __name__ == "__main__":
    unittest.main()

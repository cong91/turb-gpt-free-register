import unittest
from contextlib import contextmanager, nullcontext
from unittest.mock import Mock, patch

from core import account_security, browser_twofa_change, browser_twofa_login


class TwofaChangeEmailVerificationTests(unittest.TestCase):
    @patch.object(account_security, "_require_browser_token_identity", return_value="expired-token")
    def test_required_email_code_stops_profile_restarts(self, _identity):
        item = account_security.TwofaChangeInput(
            "user@example.com", "test-password", "test-totp-secret"
        )
        driver = Mock(current_url="https://chatgpt.com/auth/login")
        profile = Mock(driver=driver, provider="cloak")
        release_route = Mock()

        @contextmanager
        def direct_route(*_args, **_kwargs):
            try:
                yield None, "direct"
            finally:
                release_route()

        with (
            patch.object(
                browser_twofa_change.db,
                "get_account_by_email",
                return_value={"id": 42, "access_token": "expired-token"},
            ),
            patch.object(browser_twofa_change.db, "update_account_2fa") as save_factor,
            patch.object(browser_twofa_change.db, "claim_twofa_change", return_value={
                "account_id": 42, "created": False, "generation": "email-generation", "access_token": "expired-token",
            }),
            patch.object(browser_twofa_change.db, "release_twofa_change", return_value=True),
            patch.object(
                browser_twofa_change,
                "preferred_account_proxy",
                side_effect=direct_route,
            ) as acquire_route,
            patch.object(
                browser_twofa_change, "open_browser_profile", return_value=profile
            ) as open_profile,
            patch.object(
                account_security,
                "deactivate_2fa_in_page",
                side_effect=account_security._MfaAuthRejectedError(
                    "2FA factor lookup failed HTTP 401", disable_submitted=False,
                ),
            ) as stored_token_check,
            patch.object(account_security, "setup_2fa_in_page") as enroll,
            patch.object(
                account_security, "_oauth_login_and_get_access_token"
            ) as oauth,
            patch.object(browser_twofa_login, "_safe_get"),
            patch.object(browser_twofa_login, "human_delay"),
            patch.object(browser_twofa_login, "_page_warmup"),
            patch.object(browser_twofa_login, "_maybe_accept"),
            patch.object(browser_twofa_login, "_wait_for_browser_challenge"),
            patch.object(browser_twofa_login, "_has_access_token", return_value=False),
            patch.object(
                browser_twofa_login, "is_login_code_entry", return_value=False
            ),
            patch.object(
                browser_twofa_login, "_submit_email_and_wait_next", return_value="otp"
            ) as submit_email,
            patch.object(
                browser_twofa_login, "_login_factor_state", return_value="email_otp"
            ),
            patch.object(
                browser_twofa_login, "choose_login_password", return_value=False
            ) as choose,
            patch.object(browser_twofa_login, "wait_for_otp") as read_mail,
            patch.object(
                browser_twofa_login, "_submit_existing_account_totp"
            ) as submit_totp,
        ):
            result = browser_twofa_change.run_twofa_change(item)

        open_profile.assert_called_once_with()
        acquire_route.assert_called_once()
        profile.close.assert_called_once_with()
        profile.cleanup.assert_called_once_with()
        release_route.assert_called_once_with()
        stored_token_check.assert_called_once_with(driver, access_token="expired-token")
        submit_email.assert_called_once_with(
            driver, item.email, attempts=3, allow_login_password=True
        )
        choose.assert_called_once_with(driver)
        for action in (enroll, save_factor, oauth, read_mail, submit_totp):
            action.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertFalse(result["remote_disabled"])
        self.assertIs(result["retryable"], False)
        self.assertIn("mã xác minh email", result["error"])

    def test_direct_verify_email_requires_email_code_not_authenticator(self):
        url = "https://auth.openai.com/verify-email/?fixture=1"
        driver = Mock(current_url=url)
        driver.execute_script.return_value = {
            "url": url,
            "inputs": [{"name": "code", "autocomplete": "one-time-code"}],
        }
        with (
            patch.object(browser_twofa_login, "_safe_get"),
            patch.object(browser_twofa_login, "human_delay"),
            patch.object(browser_twofa_login, "_page_warmup"),
            patch.object(browser_twofa_login, "_maybe_accept"),
            patch.object(browser_twofa_login, "_wait_for_browser_challenge"),
            patch.object(browser_twofa_login, "_has_access_token", return_value=False),
            patch.object(browser_twofa_login, "choose_login_password", return_value=False),
            patch.object(browser_twofa_login, "_finish_existing_account_totp") as totp,
            patch.object(browser_twofa_login, "wait_for_otp") as read_mail,
            self.assertRaises(browser_twofa_login.LoginEmailOtpRequiredError),
        ):
            browser_twofa_login._login_existing_account(
                driver, "user@example.com", "test-password", totp_secret="test-authenticator"
            )

        totp.assert_not_called()
        read_mail.assert_not_called()

    def test_required_email_code_preserves_captured_factor_before_remote_disable(self):
        item = account_security.TwofaChangeInput(
            "user@example.com", "test-password", "test-totp-secret"
        )
        profile = Mock(driver=Mock(), provider="cloak")
        with (
            patch.object(browser_twofa_change.db, "get_account_by_email", return_value=None),
            patch.object(browser_twofa_change.db, "claim_twofa_change", return_value={
                "account_id": 42, "created": True, "generation": "email-generation", "access_token": "",
            }) as claim,
            patch.object(browser_twofa_change.db, "insert_account") as insert,
            patch.object(browser_twofa_change.db, "update_account_2fa") as update,
            patch.object(browser_twofa_change.db, "release_twofa_change", return_value=True) as release,
            patch.object(browser_twofa_change, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
            patch.object(browser_twofa_change, "open_browser_profile", return_value=profile) as open_profile,
            patch.object(account_security, "_require_browser_token_identity", return_value=""),
            patch.object(
                account_security,
                "_login_existing_account",
                side_effect=browser_twofa_login.LoginEmailOtpRequiredError(),
            ),
        ):
            result = browser_twofa_change.run_twofa_change(item)

        self.assertFalse(result["remote_disabled"])
        self.assertIs(result["retryable"], False)
        self.assertNotIn("totp_secret", result)
        self.assertNotIn("test-totp-secret", repr(result))
        open_profile.assert_called_once_with()
        # The durable claim creates the row and captures the factor, so no
        # separate pre-mutation insert is needed to preserve it.
        self.assertEqual(claim.call_args.kwargs["expected_totp_secret"], item.current_totp_secret)
        self.assertIs(claim.call_args.kwargs["resume_after_remote_disable"], False)
        insert.assert_not_called()
        update.assert_not_called()
        release.assert_called_once()
        self.assertEqual(release.call_args.kwargs["expected_generation"], "email-generation")
        self.assertIn("xác minh email", release.call_args.kwargs["failure_error"])

    def test_recognizes_required_email_code_after_authenticator(self):
        with (
            patch.object(
                browser_twofa_login,
                "_submit_existing_account_totp",
                return_value="email_otp",
            ),
            patch.object(
                browser_twofa_login, "_fetch_session_after_workspace"
            ) as fetch_session,
            self.assertRaises(browser_twofa_login.LoginEmailOtpRequiredError),
        ):
            browser_twofa_login._finish_existing_account_totp(
                Mock(), "user@example.com", 120, "test-totp-secret"
            )

        fetch_session.assert_not_called()

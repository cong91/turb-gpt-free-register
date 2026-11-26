import unittest
from contextlib import ExitStack, nullcontext
from unittest.mock import Mock, patch

from core import account_security, browser_twofa_change, browser_twofa_login
from core.browser_chatgpt_session import EmptyChatGPTSessionError


class BrowserLoginSessionConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.driver = Mock(current_url="https://auth.openai.com/mfa-challenge")
        self.driver.execute_script.side_effect = lambda _script: {
            "url": self.driver.current_url,
            "body": "",
            "inputs": [],
        }
        self.landing_url = "https://chatgpt.com/"
        patches = ExitStack()
        self.addCleanup(patches.close)
        for name in ("_clear_otp_inputs", "_type_otp", "human_delay"):
            patches.enter_context(patch.object(browser_twofa_login, name))
        patches.enter_context(
            patch.object(browser_twofa_login, "_click_continue", side_effect=self._land)
        )
        patches.enter_context(
            patch.object(browser_twofa_login, "_has_access_token", return_value=False)
        )
        self.read_session = patches.enter_context(
            patch.object(browser_twofa_login, "_fetch_chatgpt_session")
        )
        self.generate_code = patches.enter_context(
            patch(
                "core.codex_login_credentials.generate_totp_code", return_value="246810"
            )
        )

    def _land(self, driver):
        driver.current_url = self.landing_url

    def _finish(self):
        return browser_twofa_login._finish_existing_account_totp(
            self.driver, "user@example.com", 20, "fixture-factor"
        )

    def test_confirms_session_after_authenticator_redirect_to_chatgpt(self):
        self.read_session.return_value = {"accessToken": "fixture-session"}

        self.assertEqual(self._finish(), self.read_session.return_value)

        self.read_session.assert_called_once_with(self.driver, timeout=20)
        self.generate_code.assert_called_once_with("fixture-factor", previous_code=None)

    def test_chatgpt_redirect_without_session_is_not_login_success(self):
        self.read_session.return_value = {}

        with self.assertRaisesRegex(RuntimeError, "未建立 session"):
            self._finish()

        self.read_session.assert_called_once_with(self.driver, timeout=20)
        self.generate_code.assert_called_once()

    def test_untrusted_redirect_does_not_trigger_session_confirmation(self):
        for url in (
            "https://chatgpt.com.example/",
            "https://chatgpt.com@outside.example/",
            "http://chatgpt.com/",
            "https://chatgpt.com:8443/",
        ):
            with self.subTest(url=url):
                self.landing_url = url
                with self.assertRaisesRegex(RuntimeError, "state=untrusted"):
                    self._finish()

        self.read_session.assert_not_called()


class BrowserPasswordSessionConfirmationTests(unittest.TestCase):
    def test_waits_for_session_after_password_without_requesting_email_otp(self):
        for landing in ("https://chatgpt.com/", "https://chatgpt.com/api/auth/callback/openai"):
            with self.subTest(landing=landing), ExitStack() as patches:
                driver = Mock(current_url="https://auth.openai.com/log-in")
                for name in ("_safe_get", "_page_warmup", "_maybe_accept", "_wait_for_browser_challenge", "human_delay"):
                    patches.enter_context(patch.object(browser_twofa_login, name))
                patches.enter_context(patch.object(browser_twofa_login, "_has_access_token", return_value=False))
                patches.enter_context(patch.object(browser_twofa_login, "is_login_code_entry", return_value=False))
                patches.enter_context(patch.object(browser_twofa_login, "_submit_email_and_wait_next", return_value="login_password"))

                def submit_password(current_driver, _password, *, destination=landing):
                    current_driver.current_url = destination
                    return browser_twofa_login._password_submit_state(current_driver)

                patches.enter_context(patch.object(browser_twofa_login, "_login_password", side_effect=submit_password))
                session = {"accessToken": "fixture-session"}
                read_session = patches.enter_context(patch.object(browser_twofa_login, "_fetch_chatgpt_session", return_value=session))
                wait_for_otp = patches.enter_context(patch.object(browser_twofa_login, "wait_for_otp"))

                result = browser_twofa_login._login_existing_account(
                    driver, "user@example.com", "fixture-password", totp_secret="fixture-factor"
                )

                self.assertEqual(result, session)
                read_session.assert_called_once_with(driver, timeout=120)
                wait_for_otp.assert_not_called()

    def test_empty_session_stops_twofa_change_without_oauth_or_profile_restart(self):
        item = account_security.TwofaChangeInput("user@example.com", "fixture-password", "fixture-factor")
        driver = Mock(current_url="https://chatgpt.com/")
        profile = Mock(driver=driver, provider="cloak")
        with (
            patch.object(browser_twofa_change.db, "get_account_by_email", return_value={
                "id": 42, "email": item.email, "access_token": "stored-token",
                "totp_secret": item.current_totp_secret, "twofa_status": "active",
                "registration_password": item.password,
            }),
            patch.object(browser_twofa_change.db, "claim_twofa_change", return_value={
                "account_id": 42, "created": False, "generation": "test-generation",
                "access_token": "stored-token", "token_generation": "test-token-generation",
            }) as claim_change,
            patch.object(browser_twofa_change.db, "release_twofa_change", return_value=True) as release_change,
            patch.object(account_security, "_require_browser_token_identity", return_value=None),
            patch.object(browser_twofa_change.db, "update_account_2fa") as write_factor,
            patch.object(browser_twofa_change, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
            patch.object(browser_twofa_change, "open_browser_profile", return_value=profile) as open_profile,
            patch.object(account_security, "_login_existing_account", side_effect=EmptyChatGPTSessionError(
                "等待 /api/auth/session accessToken 超时：state=empty, refreshed=True"
            )) as login,
            patch.object(account_security, "_oauth_login_and_get_access_token") as oauth,
            patch.object(account_security, "deactivate_2fa_in_page") as disable,
            patch.object(account_security, "setup_2fa_in_page") as enroll,
        ):
            result = browser_twofa_change.run_twofa_change(item)

        self.assertFalse(result["ok"])
        self.assertIs(result["retryable"], False)
        self.assertEqual(result["error"], "ChatGPT browser login failed")
        self.assertEqual(result["diagnostic_code"], "chatgpt_browser_login_failed")
        claim_change.assert_called_once()
        release_change.assert_called_once_with(
            42, owner_id=claim_change.call_args.kwargs["owner_id"],
            expected_email=item.email, expected_totp_secret=item.current_totp_secret,
            expected_generation="test-generation",
            failure_error=None,
        )
        for action in (oauth, disable, enroll, write_factor):
            action.assert_not_called()
        open_profile.assert_called_once_with()
        login.assert_called_once()
        profile.close.assert_called_once_with()
        profile.cleanup.assert_called_once_with()

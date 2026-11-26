import unittest
from contextlib import ExitStack
from unittest.mock import ANY, Mock, call, patch

from core import (
    browser_credential_login,
    browser_email_entry,
    browser_login_password_choice,
    browser_page_actions,
    email_change,
    live_check_browser,
)
from core.browser_login_password_choice import LoginPasswordChoiceError

_LOGIN_URL = "https://chatgpt.com/auth/login"
_CODE_URL = "https://auth.openai.com/log-in/otp"
_MFA_URL = "https://auth.openai.com/mfa-challenge/totp"
_APP_URL = "https://chatgpt.com/"
_CODE_INPUT = {"autocomplete": "one-time-code"}


def _show_page(driver, url, *inputs):
    driver.current_url = url
    driver.execute_script.return_value = {"url": url, "body": "", "inputs": list(inputs)}


class EmailChangePasswordChoiceTests(unittest.TestCase):
    def setUp(self):
        self.driver = Mock()
        self.password_input = Mock()
        self.driver.find_elements.return_value = [self.password_input]
        self.item = email_change.EmailChangeInput(
            old_email="old@example.com",
            password="test-password",
            totp_secret="test-authenticator",
            new_email="new@example.com",
            code_url="https://mail.example/otp/1",
        )
        self.steps = Mock()
        stack = ExitStack()
        self.addCleanup(stack.close)
        for module, name in (
            (browser_page_actions, "_maybe_accept"),
            (browser_email_entry, "_type_email_address"),
            (browser_email_entry, "_submit_email_step"),
            (browser_login_password_choice, "choose_login_password"),
            (browser_credential_login, "_human_type_text"),
            (browser_credential_login, "_click_continue"),
            (browser_credential_login, "_clear_otp_inputs"),
            (browser_credential_login, "_type_otp"),
            (email_change, "generate_totp_code"),
        ):
            self.steps.attach_mock(stack.enter_context(patch.object(module, name)), name)
        self.steps.choose_login_password.side_effect = self._show_password_form
        self.steps.generate_totp_code.return_value = "123456"

    def _show_password_form(self, driver):
        # The editable password form can replace the code form without navigating.
        _show_page(driver, _CODE_URL, {"type": "password"})
        return True

    def test_after_email_entry_uses_password_then_completes_required_authenticator(self):
        # A sign-in shell with no inputs yet is not an authenticated session.
        _show_page(self.driver, _LOGIN_URL)
        self.steps._submit_email_step.side_effect = lambda *_: _show_page(
            self.driver, _CODE_URL, _CODE_INPUT
        )
        transitions = iter((_MFA_URL, _APP_URL))

        def submit(driver):
            url = next(transitions)
            _show_page(driver, url, *([_CODE_INPUT] if url == _MFA_URL else []))

        self.steps._click_continue.side_effect = submit

        email_change._login_chatgpt_with_credentials(self.driver, self.item.credentials())

        self.steps.choose_login_password.assert_called_once_with(self.driver)
        self.steps.assert_has_calls([
            call._type_email_address(self.driver, self.item.old_email, timeout=20),
            call._submit_email_step(self.driver, self.item.old_email),
            call.choose_login_password(self.driver),
            call._human_type_text(self.driver, self.password_input, self.item.password, clear=True),
            call._click_continue(self.driver),
            call.generate_totp_code(self.item.totp_secret, previous_code=None),
            call._clear_otp_inputs(self.driver),
            call._type_otp(self.driver, "123456"),
            call._click_continue(self.driver),
        ])

    def test_direct_code_entry_password_does_not_use_new_email_for_required_old_email_otp(self):
        _show_page(self.driver, _CODE_URL)  # Recognizable route before the input renders.
        self.steps._type_email_address.side_effect = AssertionError("no email form on code screen")
        self.steps._click_continue.side_effect = lambda driver: _show_page(
            driver, _CODE_URL, _CODE_INPUT
        )
        with (
            patch.object(email_change, "_open_settings_account") as open_settings,
            patch.object(email_change, "snapshot_verification_code") as snapshot_new_code,
            patch.object(email_change, "poll_new_email_otp") as poll_new_code,
            patch.object(email_change, "_submit_email_verification_code") as submit_new_code,
            self.assertRaisesRegex(
                RuntimeError, "email OTP is required; credential email fallback is disabled"
            ),
        ):
            email_change.change_email_in_browser(self.driver, self.item, keep_session=True)

        self.steps._type_email_address.assert_not_called()
        self.steps._submit_email_step.assert_not_called()
        self.steps.choose_login_password.assert_called_once_with(self.driver)
        self.steps._human_type_text.assert_called_once_with(
            self.driver, self.password_input, self.item.password, clear=True
        )
        self.steps._type_otp.assert_not_called()
        for step in (open_settings, snapshot_new_code, poll_new_code, submit_new_code):
            step.assert_not_called()

    def test_required_email_otp_after_authenticator_uses_existing_error(self):
        _show_page(self.driver, _MFA_URL, _CODE_INPUT)
        self.steps._click_continue.side_effect = lambda driver: _show_page(
            driver, _CODE_URL, _CODE_INPUT
        )

        with self.assertRaisesRegex(
            RuntimeError, "email OTP is required; credential email fallback is disabled"
        ):
            email_change._login_chatgpt_with_credentials(self.driver, self.item.credentials())

        self.steps.choose_login_password.assert_not_called()
        self.steps._type_otp.assert_called_once_with(self.driver, "123456")

    def test_no_password_or_password_option_fails_closed(self):
        _show_page(self.driver, _CODE_URL, _CODE_INPUT)
        self.steps.choose_login_password.side_effect = None
        self.steps.choose_login_password.return_value = False
        for password in ("", self.item.password):
            with self.subTest(password_supplied=bool(password)):
                credentials = email_change.CodexLoginCredentials(
                    self.item.old_email, password, self.item.totp_secret
                )
                self.steps.choose_login_password.reset_mock()
                with self.assertRaisesRegex(
                    RuntimeError, "email OTP is required; credential email fallback is disabled"
                ):
                    email_change._login_chatgpt_with_credentials(self.driver, credentials)
                self.assertEqual(self.steps.choose_login_password.call_count, int(bool(password)))
        self.steps._submit_email_step.assert_not_called()
        self.steps._human_type_text.assert_not_called()

    def test_password_choice_error_is_not_treated_as_no_option(self):
        _show_page(self.driver, _CODE_URL, _CODE_INPUT)
        self.steps.choose_login_password.side_effect = LoginPasswordChoiceError("test click failed")

        with self.assertRaisesRegex(LoginPasswordChoiceError, "test click failed"):
            email_change._login_chatgpt_with_credentials(self.driver, self.item.credentials())

        self.steps.choose_login_password.assert_called_once_with(self.driver)
        self.steps._human_type_text.assert_not_called()

    def test_already_authenticated_does_not_submit_email_or_try_password_choice(self):
        _show_page(self.driver, _APP_URL)

        email_change._login_chatgpt_with_credentials(self.driver, self.item.credentials())

        self.steps._type_email_address.assert_not_called()
        self.steps._submit_email_step.assert_not_called()
        self.steps.choose_login_password.assert_not_called()


class LiveCheckPasswordChoiceTests(unittest.TestCase):
    def setUp(self):
        self.driver = Mock()
        self.session = {"accessToken": "test-token"}
        self.email = "user@example.com"
        self.steps = Mock()
        stack = ExitStack()
        self.addCleanup(stack.close)
        for name, result in {
            "RoxyBrowserClient": Mock(),
            "_build_driver": self.driver,
            "_safe_get": None,
            "human_delay": None,
            "_page_warmup": None,
            "_maybe_accept": None,
            "_type_email_address": None,
            "_submit_email_step": None,
            "_fill_login_password_if_present": None,
            "_fill_mfa_challenge_if_present": False,
            "_submit_email_otp": None,
            "_fetch_chatgpt_session": self.session,
        }.items():
            step = stack.enter_context(patch.object(live_check_browser, name, return_value=result))
            self.steps.attach_mock(step, name)

    def test_direct_code_skips_invalid_email_step_and_password_session_does_not_poll_mail(self):
        _show_page(self.driver, _CODE_URL, _CODE_INPUT)

        def password_login(driver, _email, **_kwargs):
            _show_page(driver, _APP_URL)
            return "next_step"

        self.steps._fill_login_password_if_present.side_effect = password_login
        result = live_check_browser.browser_refresh_session(self.email)

        self.steps._type_email_address.assert_not_called()
        self.steps._submit_email_step.assert_not_called()
        self.steps._fill_login_password_if_present.assert_called_once_with(self.driver, self.email, timeout=18)
        self.steps._submit_email_otp.assert_not_called()
        self.assertEqual(result, {"ok": True, "access_token": "test-token", "session": self.session})

    def test_normal_email_entry_still_handles_server_required_email_otp_after_password(self):
        _show_page(self.driver, _LOGIN_URL, {"type": "email"})

        def password_login(driver, _email, **_kwargs):
            _show_page(driver, _CODE_URL, _CODE_INPUT)
            return "email_otp"

        self.steps._fill_login_password_if_present.side_effect = password_login
        live_check_browser.browser_refresh_session(self.email, email_source="test-source")

        self.steps.assert_has_calls([
            call._type_email_address(self.driver, self.email, timeout=12),
            call.human_delay("form"),
            call._submit_email_step(self.driver),
            call._fill_login_password_if_present(self.driver, self.email, timeout=18),
            call._submit_email_otp(self.driver, self.email, email_source="test-source", otp_after_ts=ANY),
            call._fetch_chatgpt_session(self.driver, timeout=120),
        ])
        self.steps._fill_mfa_challenge_if_present.assert_not_called()

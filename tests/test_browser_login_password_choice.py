import unittest
from contextlib import ExitStack
from unittest.mock import Mock, call, patch

from core import browser_login_password_choice, browser_twofa_login
from core.browser_login_password_choice import LoginPasswordChoiceError

_EMAIL = "user@example.com"
_PASSWORD = "test-password"
_OTP_URL = "https://auth.openai.com/email-verification"
_PASSWORD_URL = "https://auth.openai.com/log-in/password"
_SESSION = {"accessToken": "test-token"}


def _control(text="", *, attrs=None, displayed=True, enabled=True):
    control = Mock(
        spec=["text", "get_attribute", "is_displayed", "is_enabled", "click"],
        text=text,
    )
    control.get_attribute.side_effect = (attrs or {}).get
    control.is_displayed.return_value = displayed
    control.is_enabled.return_value = enabled
    return control


class BrowserLoginPasswordChoiceTests(unittest.TestCase):
    def setUp(self):
        self.driver = Mock(spec=["current_url", "find_elements", "execute_script"])
        self.driver.current_url = _OTP_URL
        self.driver.find_elements.side_effect = self._find_elements
        self.options = []
        self.password_input = None
        self.code_input = _control(attrs={"autocomplete": "one-time-code"})
        self.code_ready_at = 0.0
        self.options_ready_at = 0.0
        self.password_ready_at = 0.0
        self.elapsed = 0.0
        self.calls = Mock()

        stack = ExitStack()
        self.addCleanup(stack.close)
        for name, value in {
            "_safe_get": None,
            "human_delay": None,
            "_page_warmup": None,
            "_maybe_accept": None,
            "_wait_for_browser_challenge": None,
            "_has_access_token": False,
            "snapshot_verification_code": None,
            "_submit_email_and_wait_next": "otp",
            "_login_password": "otp",
            "_submit_existing_account_totp": "logged_in",
            "wait_for_otp": "123456",
            "_clear_otp_inputs": None,
            "_type_otp": None,
            "_click_continue": None,
            "_wait_after_email_otp_submit": "accepted",
            "acknowledge_verification_code": None,
            "_fetch_chatgpt_session": _SESSION,
        }.items():
            mocked = stack.enter_context(
                patch.object(browser_twofa_login, name, return_value=value)
            )
            self.calls.attach_mock(mocked, name)

        stack.enter_context(
            patch(
                "core.browser_page_actions._browser_actions_enabled", return_value=False
            )
        )
        stack.enter_context(
            patch.object(
                browser_login_password_choice,
                "time",
                Mock(monotonic=lambda: self.elapsed, sleep=self._advance),
            )
        )

    def _advance(self, seconds):
        self.elapsed += seconds

    def _find_elements(self, _by, selector):
        if "current-password" in selector:
            if (
                self.password_input is not None
                and self.elapsed >= self.password_ready_at
            ):
                return [self.password_input]
            return []
        if "one-time-code" in selector:
            return [self.code_input] if self.elapsed >= self.code_ready_at else []
        return self.options if self.elapsed >= self.options_ready_at else []

    def _show_password_form(self):
        self.driver.current_url = _PASSWORD_URL
        self.password_input = _control(
            attrs={"type": "password", "autocomplete": "current-password"}
        )

    def _option(self, text="", *, attrs=None):
        option = _control(text, attrs=attrs)
        option.click.side_effect = self._show_password_form
        self.calls.attach_mock(option.click, "select_password")
        self.options.append(option)
        return option

    def _login(self, password=_PASSWORD, *, totp_secret=None):
        return browser_twofa_login._login_existing_account(
            self.driver,
            _EMAIL,
            password,
            totp_secret=totp_secret,
        )

    def test_prefers_password_button_before_using_saved_totp(self):
        option = self._option("Đăng nhập bằng mật khẩu")

        self.assertEqual(self._login(totp_secret="test-totp"), _SESSION)

        option.click.assert_called_once_with()
        self.calls._login_password.assert_called_once_with(self.driver, _PASSWORD)
        self.calls._submit_existing_account_totp.assert_called_once_with(
            self.driver, "test-totp"
        )
        self.calls.wait_for_otp.assert_not_called()
        steps = self.calls.mock_calls
        self.assertLess(
            steps.index(call.select_password()),
            steps.index(call._login_password(self.driver, _PASSWORD)),
        )
        self.assertLess(
            steps.index(call._login_password(self.driver, _PASSWORD)),
            steps.index(call._submit_existing_account_totp(self.driver, "test-totp")),
        )

    def test_waits_for_password_link_after_code_route_is_seen(self):
        self.code_ready_at = 5.0
        self.options_ready_at = 6.0
        self.password_ready_at = 7.0
        option = self._option(
            "Tiếp tục với mật khẩu", attrs={"href": "/log-in/password"}
        )
        self.calls._login_password.return_value = "totp"

        self.assertEqual(self._login(totp_secret="test-totp"), _SESSION)

        self.assertGreaterEqual(self.elapsed, self.password_ready_at)
        option.click.assert_called_once_with()
        self.calls._login_password.assert_called_once_with(self.driver, _PASSWORD)
        self.calls._submit_existing_account_totp.assert_called_once_with(
            self.driver, "test-totp"
        )
        self.calls.wait_for_otp.assert_not_called()

    def test_waits_when_code_input_renders_before_password_link(self):
        self.code_ready_at = 4.0
        self.options_ready_at = 6.5
        option = self._option(
            "Tiếp tục với mật khẩu", attrs={"href": "/log-in/password"}
        )

        self.assertTrue(
            browser_login_password_choice.choose_login_password(self.driver)
        )

        option.click.assert_called_once_with()
        self.assertEqual(self.elapsed, self.options_ready_at)

    def test_never_rendered_code_page_does_not_fall_through_to_verification(self):
        self.code_ready_at = float("inf")
        self.options_ready_at = float("inf")

        with self.assertRaisesRegex(LoginPasswordChoiceError, "登录页面加载超时"):
            self._login()

        self.assertGreater(self.elapsed, 2)
        self.assertLessEqual(self.elapsed, 20)
        self.calls._login_password.assert_not_called()
        self.calls.wait_for_otp.assert_not_called()

    def test_rechecks_the_factor_after_waiting_on_an_inline_code_screen(self):
        self.driver.current_url = "https://chatgpt.com/auth/login"
        self.code_ready_at = 5.0

        def snapshot(_script):
            return {
                "url": self.driver.current_url,
                "body": "Check your inbox"
                if self.elapsed >= self.code_ready_at
                else "",
                "inputs": [],
            }

        self.driver.execute_script.side_effect = snapshot

        with self.assertRaises(browser_twofa_login.LoginEmailOtpRequiredError):
            self._login(totp_secret="test-totp")

        self.calls._submit_existing_account_totp.assert_not_called()
        self.calls.wait_for_otp.assert_not_called()

    def test_does_not_resubmit_email_when_landing_on_code_screen(self):
        option = self._option("Log in with password")

        self.assertEqual(self._login(), _SESSION)

        self.calls._submit_email_and_wait_next.assert_not_called()
        option.click.assert_called_once_with()
        self.calls._login_password.assert_called_once_with(self.driver, _PASSWORD)

    def test_uses_password_form_that_already_replaced_inline_code(self):
        option = self._option("Log in with password")
        self._show_password_form()
        self.driver.current_url = _OTP_URL  # Inline transition keeps the OTP URL.

        self.assertEqual(self._login(), _SESSION)

        self.calls._login_password.assert_called_once_with(self.driver, _PASSWORD)
        option.click.assert_not_called()

    def test_saved_authenticator_is_not_used_for_an_explicit_email_challenge(self):
        option = self._option("Log in with password")

        def password_requires_email(_driver, _password):
            self.driver.current_url = _OTP_URL
            self.password_input = None
            self.driver.execute_script.return_value = {
                "url": _OTP_URL,
                "body": "We sent a code to your email",
                "inputs": [{"autocomplete": "one-time-code"}],
            }
            return browser_twofa_login._password_submit_state(self.driver)

        self.calls._login_password.side_effect = password_requires_email

        with self.assertRaisesRegex(RuntimeError, "邮箱验证码"):
            self._login(totp_secret="test-totp")

        option.click.assert_called_once_with()
        self.calls._submit_existing_account_totp.assert_not_called()
        self.calls.wait_for_otp.assert_not_called()

    def test_prefers_password_for_an_alternate_vietnamese_label(self):
        option = self._option("Đăng nhập với mật khẩu")

        self.assertEqual(self._login(totp_secret="test-totp"), _SESSION)

        option.click.assert_called_once_with()
        self.calls._login_password.assert_called_once_with(self.driver, _PASSWORD)
        self.calls.wait_for_otp.assert_not_called()

    def test_chooses_password_from_chatgpt_login_dialog(self):
        self.driver.current_url = "https://chatgpt.com/auth/login?next=%2F"
        option = self._option("Đăng nhập bằng mật khẩu")

        self.assertEqual(self._login(totp_secret="test-totp"), _SESSION)

        option.click.assert_called_once_with()
        self.calls._login_password.assert_called_once_with(self.driver, _PASSWORD)
        self.calls.wait_for_otp.assert_not_called()

    def test_does_not_choose_password_outside_supported_login_pages(self):
        for url in (
            "https://chatgpt.com/",
            "https://chatgpt.com.example/auth/login",
            "https://auth.openai.com.example/email-verification",
        ):
            with self.subTest(url=url):
                self.driver.current_url = url
                option = self._option("Đăng nhập bằng mật khẩu")

                self.assertEqual(self._login(), _SESSION)

                option.click.assert_not_called()
                self.driver.find_elements.assert_not_called()

    def test_accepts_password_link_then_completes_email_otp_without_switching_again(
        self,
    ):
        option = self._option(attrs={"href": "/log-in/password?test=1"})

        def request_email_code(_driver, _password):
            self.driver.current_url = _OTP_URL
            self.password_input = None
            return "otp"

        self.calls._login_password.side_effect = request_email_code

        self.assertEqual(self._login(), _SESSION)

        option.click.assert_called_once_with()
        self.calls._login_password.assert_called_once_with(self.driver, _PASSWORD)
        self.calls.wait_for_otp.assert_called_once()
        steps = [step[0] for step in self.calls.mock_calls]
        self.assertLess(steps.index("select_password"), steps.index("_login_password"))
        self.assertLess(steps.index("_login_password"), steps.index("wait_for_otp"))

    def test_keeps_email_otp_when_no_usable_password_option(self):
        self.options = [
            _control("Resend code"),
            _control("Forgot password?"),
            _control("Log in with a one-time code"),
            _control("Log in with password", displayed=False),
            _control("Log in with password", enabled=False),
            _control("Log in with password", attrs={"aria-disabled": "true"}),
            _control(
                "Log in with password",
                attrs={"href": "https://auth.openai.com.example/log-in/password"},
            ),
            _control(
                "Log in with password", attrs={"href": "/create-account/password"}
            ),
        ]

        self.assertEqual(self._login(), _SESSION)

        for option in self.options:
            option.click.assert_not_called()
        self.calls._login_password.assert_not_called()
        self.calls.wait_for_otp.assert_called_once()

    def test_keeps_email_otp_when_account_has_no_password(self):
        option = self._option("Log in with password")

        self.assertEqual(self._login(password=""), _SESSION)

        option.click.assert_not_called()
        self.driver.find_elements.assert_not_called()
        self.calls._login_password.assert_not_called()
        self.calls.wait_for_otp.assert_called_once()

    def test_does_not_send_credentials_if_password_form_never_appears(self):
        option = self._option("Log in with password")

        def navigate_before_form_is_ready():
            self.driver.current_url = _PASSWORD_URL

        option.click.side_effect = navigate_before_form_is_ready

        with self.assertRaisesRegex(RuntimeError, "密码登录表单"):
            self._login()

        option.click.assert_called_once_with()
        self.calls._login_password.assert_not_called()
        self.calls.wait_for_otp.assert_not_called()

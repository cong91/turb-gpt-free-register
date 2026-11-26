import unittest
from unittest.mock import patch

from config import twofa as twofa_config
from core.browser_twofa_login import (
    _complete_workspace_chooser,
    _fetch_session_after_workspace,
    _finish_existing_account_totp,
    _login_existing_account,
    _login_password,
    _on_workspace_chooser,
    _password_submit_state,
    _select_personal_workspace,
    _submit_existing_account_totp,
)
from core.openai_auth import AccountUnusableError


class BrowserTwofaLoginTests(unittest.TestCase):
    @patch("core.browser_twofa_login._fetch_chatgpt_session", return_value={"accessToken": "token"})
    @patch("core.browser_twofa_login._submit_existing_account_totp", return_value="unknown")
    def test_existing_totp_transition_fetches_session_after_unknown_page_state(
        self,
        submit_totp,
        fetch_session,
    ):
        driver = type("Driver", (), {})()

        result = _finish_existing_account_totp(
            driver,
            "user@example.com",
            120,
            "JBSWY3DPEHPK3PXP",
        )

        self.assertEqual(result["accessToken"], "token")
        submit_totp.assert_called_once_with(driver, "JBSWY3DPEHPK3PXP")
        fetch_session.assert_called_once_with(driver, timeout=120)

    @patch("core.browser_credential_login.classify_login_state", return_value="totp")
    @patch("core.browser_twofa_login._has_access_token", return_value=False)
    @patch("core.browser_twofa_login._is_email_verification_page", return_value=True)
    def test_password_submit_state_prefers_authenticator_over_generic_code_input(
        self,
        _is_email_page,
        _has_token,
        _classify_state,
    ):
        driver = type("Driver", (), {})()

        state = _password_submit_state(driver)

        self.assertEqual(state, "totp")

    @patch("core.browser_twofa_login.wait_for_otp")
    @patch("core.browser_twofa_login._submit_existing_account_totp", return_value="totp_invalid")
    @patch("core.browser_twofa_login._submit_email_and_wait_next", return_value="otp")
    @patch("core.browser_twofa_login._has_access_token", return_value=False)
    @patch("core.browser_twofa_login._maybe_accept")
    @patch("core.browser_twofa_login._wait_for_browser_challenge")
    @patch("core.browser_twofa_login._page_warmup")
    @patch("core.browser_twofa_login._safe_get")
    @patch("core.browser_twofa_login.human_delay")
    def test_existing_login_with_totp_never_waits_for_email_otp(
        self,
        _human_delay,
        _safe_get,
        _page_warmup,
        _wait_for_challenge,
        _maybe_accept,
        _has_token,
        _submit_email,
        submit_totp,
        wait_for_otp,
    ):
        driver = type("Driver", (), {})()

        with self.assertRaisesRegex(RuntimeError, "authenticator TOTP"):
            _login_existing_account(
                driver,
                "user@example.com",
                "password",
                totp_secret="JBSWY3DPEHPK3PXP",
            )

        wait_for_otp.assert_not_called()
        submit_totp.assert_called_once_with(driver, "JBSWY3DPEHPK3PXP")

    @patch("core.browser_twofa_login.wait_for_otp")
    @patch("core.browser_twofa_login._submit_existing_account_totp", return_value="totp_invalid")
    @patch("core.browser_twofa_login._login_password", return_value="next")
    @patch("core.browser_twofa_login._submit_email_and_wait_next", return_value="login_password")
    @patch("core.browser_twofa_login._is_email_verification_page", return_value=True)
    @patch("core.browser_twofa_login._has_access_token", return_value=False)
    @patch("core.browser_twofa_login._maybe_accept")
    @patch("core.browser_twofa_login._wait_for_browser_challenge")
    @patch("core.browser_twofa_login._page_warmup")
    @patch("core.browser_twofa_login._safe_get")
    @patch("core.browser_twofa_login.human_delay")
    def test_existing_login_with_totp_uses_secret_on_ambiguous_code_page_after_password(
        self,
        _human_delay,
        _safe_get,
        _page_warmup,
        _wait_for_challenge,
        _maybe_accept,
        _has_token,
        _is_email_page,
        _submit_email,
        _login_password,
        submit_totp,
        wait_for_otp,
    ):
        driver = type("Driver", (), {})()

        with self.assertRaisesRegex(RuntimeError, "authenticator TOTP"):
            _login_existing_account(
                driver,
                "user@example.com",
                "password",
                totp_secret="JBSWY3DPEHPK3PXP",
            )

        wait_for_otp.assert_not_called()
        submit_totp.assert_called_once_with(driver, "JBSWY3DPEHPK3PXP")

    @patch("core.browser_twofa_login._has_access_token", return_value=True)
    @patch("core.browser_twofa_login._click_continue")
    @patch("core.browser_twofa_login.human_delay")
    @patch("core.browser_twofa_login._type_otp")
    @patch("core.browser_twofa_login._clear_otp_inputs")
    @patch("core.codex_login_credentials.generate_totp_code", return_value="123456")
    def test_existing_account_totp_submits_generated_current_code(
        self,
        generate_code,
        clear_inputs,
        type_otp,
        _human_delay,
        click_continue,
        _has_token,
    ):
        driver = type("Driver", (), {})()

        state = _submit_existing_account_totp(driver, "JBSWY3DPEHPK3PXP")

        self.assertEqual(state, "logged_in")
        generate_code.assert_called_once_with("JBSWY3DPEHPK3PXP", previous_code=None)
        clear_inputs.assert_called_once_with(driver)
        type_otp.assert_called_once_with(driver, "123456")
        click_continue.assert_called_once_with(driver)

    @patch("core.browser_twofa_login._has_access_token", side_effect=[False, True])
    @patch("core.browser_twofa_login._click_continue")
    @patch("core.browser_twofa_login.human_delay")
    @patch("core.browser_twofa_login._type_otp")
    @patch("core.browser_twofa_login._clear_otp_inputs")
    @patch(
        "core.codex_login_credentials.generate_totp_code",
        side_effect=["111111", "222222"],
    )
    @patch("core.browser_credential_login.classify_login_state", side_effect=["totp_invalid"])
    def test_existing_account_totp_retries_after_invalid_code(
        self,
        _classify_state,
        generate_code,
        clear_inputs,
        type_otp,
        _human_delay,
        click_continue,
        _has_token,
    ):
        driver = type("Driver", (), {})()

        state = _submit_existing_account_totp(driver, "JBSWY3DPEHPK3PXP")

        self.assertEqual(state, "logged_in")
        self.assertEqual(generate_code.call_args_list[0].kwargs, {"previous_code": None})
        self.assertEqual(generate_code.call_args_list[1].kwargs, {"previous_code": "111111"})
        self.assertEqual(type_otp.call_args_list[0].args, (driver, "111111"))
        self.assertEqual(type_otp.call_args_list[1].args, (driver, "222222"))
        self.assertEqual(clear_inputs.call_count, 2)
        self.assertEqual(click_continue.call_count, 2)

    @patch("core.browser_twofa_login._fetch_chatgpt_session", return_value={"accessToken": "token"})
    @patch("core.browser_twofa_login.snapshot_verification_code", return_value=None)
    @patch("core.browser_twofa_login._submit_email_and_wait_next", return_value="logged_in")
    @patch("core.browser_twofa_login._wait_for_browser_challenge")
    @patch("core.browser_twofa_login._page_warmup")
    @patch("core.browser_twofa_login._safe_get")
    @patch("core.browser_twofa_login._maybe_accept")
    @patch("core.browser_twofa_login._has_access_token", return_value=False)
    @patch("core.browser_twofa_login.human_delay")
    def test_existing_login_uses_registration_navigation_warmup(
        self,
        _human_delay,
        _has_token,
        _maybe_accept,
        safe_get,
        page_warmup,
        wait_for_challenge,
        submit_email,
        _snapshot,
        fetch_session,
    ):
        driver = type("Driver", (), {})()

        result = _login_existing_account(driver, "user@example.com", "password")

        self.assertEqual(result["accessToken"], "token")
        safe_get.assert_called_once_with(
            driver,
            "https://chatgpt.com/auth/login",
            timeout=45,
            attempts=2,
            accept_hosts=("chatgpt.com", "auth.openai.com"),
        )
        page_warmup.assert_called_once_with(driver, reason="twofa_login_page")
        wait_for_challenge.assert_called_once_with(driver, timeout=45)
        submit_email.assert_called_once()
        fetch_session.assert_called_once_with(driver, timeout=120)

    @patch("core.browser_twofa_login._fetch_chatgpt_session", return_value={"accessToken": "token"})
    @patch("core.browser_twofa_login.snapshot_verification_code", return_value=None)
    @patch("core.browser_twofa_login._submit_email_and_wait_next", return_value="logged_in")
    @patch("core.browser_twofa_login._wait_for_browser_challenge")
    @patch("core.browser_twofa_login._page_warmup")
    @patch("core.browser_twofa_login._safe_get")
    @patch("core.browser_twofa_login._maybe_accept")
    @patch("core.browser_twofa_login._has_access_token", return_value=False)
    @patch("core.browser_twofa_login.human_delay")
    def test_existing_login_logs_out_stale_chatgpt_shell_before_email_login(
        self,
        _human_delay,
        _has_token,
        _maybe_accept,
        safe_get,
        page_warmup,
        wait_for_challenge,
        _submit_email,
        _snapshot,
        _fetch_session,
    ):
        driver = type(
            "Driver",
            (),
            {
                "current_url": "https://chatgpt.com/",
                "delete_all_cookies": lambda self: None,
                "execute_script": lambda self, _script: None,
            },
        )()

        with patch("core.browser_twofa_login._clear_stale_browser_auth_state") as clear_auth:
            result = _login_existing_account(driver, "user@example.com", "password")

        self.assertEqual(result["accessToken"], "token")
        self.assertEqual(
            [call.args[1] for call in safe_get.call_args_list],
            [
                "https://chatgpt.com/auth/login",
                "https://chatgpt.com/auth/logout",
                "https://chatgpt.com/auth/login",
            ],
        )
        clear_auth.assert_called_once_with(driver)
        page_warmup.assert_any_call(driver, reason="twofa_login_after_logout")

    @patch("core.browser_twofa_login._wait_for_password_submit_state", return_value="otp")
    @patch("core.browser_twofa_login._human_click")
    @patch("core.browser_twofa_login._human_type_text")
    @patch(
        "core.browser_twofa_login._find_login_password_controls",
        side_effect=[
            {"ok": True, "input": object(), "button": object()},
            {"ok": True, "input": object(), "button": object(), "type": "submit"},
        ],
    )
    @patch("core.browser_twofa_login._raise_if_account_unusable")
    @patch("core.browser_twofa_login.human_delay")
    def test_login_password_waits_for_enabled_submit_and_returns_otp_state(
        self,
        _human_delay,
        _raise_unusable,
        find_controls,
        type_text,
        click,
        wait_state,
    ):
        driver = type("Driver", (), {"current_url": "https://auth.openai.com/log-in/password"})()

        state = _login_password(driver, "password", timeout=1)

        self.assertEqual(state, "otp")
        self.assertEqual(find_controls.call_args_list[0].kwargs, {})
        self.assertTrue(find_controls.call_args_list[1].kwargs["require_enabled_submit"])
        type_text.assert_called_once()
        click.assert_called_once()
        wait_state.assert_called_once()

    @patch(
        "core.browser_twofa_login._wait_for_password_submit_state",
        side_effect=["login_password", "otp"],
    )
    @patch("core.browser_twofa_login._request_login_password_submit", return_value=True)
    @patch("core.browser_twofa_login._human_click")
    @patch("core.browser_twofa_login._human_type_text")
    @patch(
        "core.browser_twofa_login._find_login_password_controls",
        side_effect=[
            {"ok": True, "input": object(), "button": object()},
            {"ok": True, "input": object(), "button": object()},
        ],
    )
    @patch("core.browser_twofa_login._raise_if_account_unusable")
    @patch("core.browser_twofa_login.human_delay")
    def test_login_password_uses_native_submit_when_click_stays_on_password_page(
        self,
        _human_delay,
        _raise_unusable,
        _find_controls,
        _type_text,
        _click,
        request_submit,
        _wait_state,
    ):
        driver = type("Driver", (), {"current_url": "https://auth.openai.com/log-in/password"})()

        state = _login_password(driver, "password", timeout=1)

        self.assertEqual(state, "otp")
        request_submit.assert_called_once_with(driver)

    @patch("core.browser_twofa_login._wait_for_password_submit_state", return_value="login_password")
    @patch("core.browser_twofa_login._request_login_password_submit", return_value=False)
    @patch("core.browser_twofa_login._human_click")
    @patch("core.browser_twofa_login._human_type_text")
    @patch(
        "core.browser_twofa_login._find_login_password_controls",
        side_effect=[
            {"ok": True, "input": object(), "button": object()},
            {"ok": True, "input": object(), "button": object()},
        ],
    )
    @patch("core.browser_twofa_login._raise_if_account_unusable")
    @patch("core.browser_twofa_login.human_delay")
    def test_login_password_never_falls_through_to_otp_when_submit_fails(
        self,
        _human_delay,
        _raise_unusable,
        _find_controls,
        _type_text,
        _click,
        request_submit,
        _wait_state,
    ):
        driver = type("Driver", (), {"current_url": "https://auth.openai.com/log-in/password"})()

        with self.assertRaisesRegex(RuntimeError, "仍停留在密码页"):
            _login_password(driver, "password", timeout=1)

        request_submit.assert_called_once_with(driver)

    def test_password_login_stops_when_deactivated_html_is_rendered(self):
        html = (
            '<div class="_titleBlock"><h1>Authentication Error</h1>'
            '<div>You do not have an account because it has been deleted or deactivated.</div>'
            '<span>error_code: account_deactivated</span></div>'
        )

        class Driver:
            current_url = "https://auth.openai.com/log-in/password"

            def execute_script(self, script, *_args):
                if "querySelectorAll('input[type=\"password\"]" in script:
                    return {"ok": True}
                return html

        with self.assertRaisesRegex(AccountUnusableError, "account_deactivated"):
            _login_password(Driver(), "password", timeout=1)

    @patch("core.browser_twofa_login._fetch_chatgpt_session", return_value={"accessToken": "token"})
    @patch("core.registration_flow._complete_profile_page", return_value=True)
    @patch("core.browser_twofa_login._on_about_you_page", return_value=True)
    @patch("core.browser_twofa_login._login_password", return_value="next")
    @patch("core.browser_twofa_login._submit_email_and_wait_next", return_value="login_password")
    @patch("core.browser_twofa_login.snapshot_verification_code", return_value=None)
    @patch("core.browser_twofa_login._safe_get")
    @patch("core.browser_twofa_login._page_warmup")
    @patch("core.browser_twofa_login._maybe_accept")
    @patch("core.browser_twofa_login._has_access_token", return_value=False)
    @patch("core.browser_twofa_login.human_delay")
    def test_existing_login_completes_about_you_profile_when_redirected(
        self,
        _human_delay,
        _has_token,
        _maybe_accept,
        _safe_get,
        _page_warmup,
        _snapshot,
        _submit_email,
        _login_password,
        _on_about_you,
        complete_profile,
        fetch_session,
    ):
        # Account đã qua about-you lúc đăng ký nhưng server chưa finalize:
        # login lại bị đẩy về about-you → phải điền nốt profile rồi mới có token
        # (batch 5: job 2909 chết "登录密码提交后未进入邮箱验证码页 state=next").
        driver = type("Driver", (), {"current_url": "https://auth.openai.com/about-you"})()

        result = _login_existing_account(
            driver,
            "user@example.com",
            "password",
            profile=("John Ruiz", "1990-01-01"),
        )

        self.assertEqual(result["accessToken"], "token")
        complete_profile.assert_called_once_with(driver, "John Ruiz", "1990-01-01", timeout=60)
        fetch_session.assert_called_once_with(driver, timeout=120)

    @patch("core.browser_twofa_login._login_password", return_value="next")
    @patch("core.browser_twofa_login._submit_email_and_wait_next", return_value="login_password")
    @patch("core.browser_twofa_login.snapshot_verification_code", return_value=None)
    @patch("core.browser_twofa_login._safe_get")
    @patch("core.browser_twofa_login._page_warmup")
    @patch("core.browser_twofa_login._maybe_accept")
    @patch("core.browser_twofa_login._has_access_token", return_value=False)
    @patch("core.browser_twofa_login.human_delay")
    def test_existing_login_without_profile_still_fails_on_about_you(
        self,
        _human_delay,
        _has_token,
        _maybe_accept,
        _snapshot,
        _safe_get,
        _page_warmup,
        _submit_email,
        _login_password,
    ):
        # Không có profile (caller cũ không truyền) → giữ nguyên hành vi raise
        # thay vì điền mù form about-you.
        driver = type("Driver", (), {"current_url": "https://auth.openai.com/about-you"})()

        with self.assertRaisesRegex(RuntimeError, "state=next"):
            _login_existing_account(driver, "user@example.com", "password")

    @patch("core.browser_twofa_login.wait_for_otp")
    @patch("core.browser_twofa_login._login_password", side_effect=RuntimeError("password submit stuck"))
    @patch("core.browser_twofa_login._submit_email_and_wait_next", return_value="login_password")
    @patch("core.browser_twofa_login.snapshot_verification_code", return_value=None)
    @patch("core.browser_twofa_login._maybe_accept")
    @patch("core.browser_twofa_login.human_delay")
    def test_existing_login_does_not_poll_otp_when_password_submit_fails(
        self,
        _human_delay,
        _maybe_accept,
        _snapshot,
        _submit_email,
        _login_password_mock,
        wait_for_otp,
    ):
        driver = type("Driver", (), {"get": lambda self, _url: None})()

        with self.assertRaisesRegex(RuntimeError, "password submit stuck"):
            _login_existing_account(driver, "user@example.com", "password")

        wait_for_otp.assert_not_called()

    @patch("core.browser_twofa_login._fetch_chatgpt_session", return_value={"accessToken": "token"})
    @patch("core.browser_twofa_login.snapshot_verification_code", return_value=None)
    @patch("core.browser_twofa_login.wait_for_otp")
    @patch("core.browser_twofa_login._submit_email_and_wait_next", return_value="logged_in")
    @patch("core.browser_twofa_login._maybe_accept")
    @patch("core.browser_twofa_login.human_delay")
    def test_existing_logged_in_session_skips_login_otp(
        self,
        _human_delay,
        _maybe_accept,
        _submit_email,
        wait_for_otp,
        _snapshot,
        fetch_session,
    ):
        driver = type("Driver", (), {"get": lambda self, _url: None})()

        result = _login_existing_account(driver, "user@example.com", "password")

        self.assertEqual(result["accessToken"], "token")
        wait_for_otp.assert_not_called()
        fetch_session.assert_called_once_with(driver, timeout=120)

    @patch("core.browser_twofa_login._fetch_chatgpt_session", return_value={"accessToken": "token"})
    @patch("core.browser_twofa_login.snapshot_verification_code", return_value=None)
    @patch("core.browser_twofa_login._has_access_token", return_value=True)
    @patch("core.browser_twofa_login._submit_email_and_wait_next")
    @patch("core.browser_twofa_login._maybe_accept")
    @patch("core.browser_twofa_login.human_delay")
    def test_existing_profile_session_skips_email_input(
        self,
        _human_delay,
        _maybe_accept,
        submit_email,
        has_token,
        _snapshot,
        fetch_session,
    ):
        driver = type("Driver", (), {"get": lambda self, _url: None})()

        result = _login_existing_account(driver, "user@example.com", "password")

        self.assertEqual(result["accessToken"], "token")
        has_token.assert_called_once_with(driver)
        submit_email.assert_not_called()
        fetch_session.assert_called_once_with(driver, timeout=120)

    @patch("core.browser_twofa_login._fetch_chatgpt_session", return_value={"accessToken": "token"})
    @patch("core.browser_twofa_login._submit_existing_account_totp", return_value="logged_in")
    @patch("core.browser_twofa_login._login_password", return_value="totp")
    @patch("core.browser_twofa_login._submit_email_and_wait_next", return_value="login_password")
    @patch("core.browser_twofa_login.snapshot_verification_code", return_value=None)
    @patch("core.browser_twofa_login._maybe_accept")
    @patch("core.browser_twofa_login._has_access_token", return_value=False)
    @patch("core.browser_twofa_login.human_delay")
    def test_existing_login_submits_current_totp_before_fetching_session(
        self,
        _human_delay,
        _has_token,
        _maybe_accept,
        _snapshot,
        _submit_email,
        login_password,
        submit_totp,
        fetch_session,
    ):
        driver = type("Driver", (), {"get": lambda self, _url: None})()

        result = _login_existing_account(
            driver,
            "user@example.com",
            "password",
            totp_secret="JBSWY3DPEHPK3PXP",
        )

        self.assertEqual(result["accessToken"], "token")
        login_password.assert_called_once_with(driver, "password")
        submit_totp.assert_called_once_with(driver, "JBSWY3DPEHPK3PXP")
        fetch_session.assert_called_once_with(driver, timeout=120)

    @patch("core.browser_twofa_login._fetch_chatgpt_session", return_value={"accessToken": "token"})
    @patch("core.browser_twofa_login.acknowledge_verification_code")
    @patch("core.browser_twofa_login.snapshot_verification_code", return_value=None)
    @patch("core.browser_twofa_login._is_email_verification_page", return_value=False)
    @patch("core.browser_twofa_login._wait_after_email_otp_submit", return_value="invalid")
    @patch("core.browser_twofa_login._click_continue")
    @patch("core.browser_twofa_login._type_otp")
    @patch("core.browser_twofa_login._clear_otp_inputs")
    @patch("core.browser_twofa_login.wait_for_otp", return_value="123456")
    @patch("core.browser_twofa_login._submit_email_and_wait_next", return_value="otp")
    @patch("core.browser_twofa_login._maybe_accept")
    @patch("core.browser_twofa_login._has_access_token", return_value=False)
    @patch("core.browser_twofa_login.human_delay")
    def test_existing_login_skips_resend_when_otp_submission_already_left_page(
        self,
        _human_delay,
        _has_token,
        _maybe_accept,
        _submit_email,
        wait_for_otp,
        _clear_otp,
        _type_otp,
        _click_continue,
        _wait_after_submit,
        _ack,
        _snapshot,
        _is_email_page,
        fetch_session,
    ):
        driver = type("Driver", (), {"get": lambda self, _url: None})()

        with patch("core.browser_twofa_login._click_resend_email_otp") as resend:
            result = _login_existing_account(driver, "user@example.com", "password")

        self.assertEqual(result["accessToken"], "token")
        resend.assert_not_called()
        self.assertEqual(
            wait_for_otp.call_args.kwargs["max_wait"],
            int(getattr(twofa_config, "TWOFA_OTP_MAX_WAIT", 90) or 90),
        )
        fetch_session.assert_called_once_with(driver, timeout=120)

    def test_email_otp_click_failure_logs_only_exception_type(self):
        from unittest.mock import Mock

        driver = Mock(current_url="https://auth.openai.com/login")
        with (
            patch("core.browser_twofa_login._safe_get"),
            patch("core.browser_twofa_login.human_delay"),
            patch("core.browser_twofa_login._page_warmup"),
            patch("core.browser_twofa_login._maybe_accept"),
            patch("core.browser_twofa_login._wait_for_browser_challenge"),
            patch("core.browser_twofa_login._has_access_token", return_value=False),
            patch("core.browser_twofa_login.is_login_code_entry", return_value=True),
            patch("core.browser_twofa_login._login_factor_state", return_value="email_otp"),
            patch("core.browser_twofa_login.choose_login_password", return_value=False),
            patch("core.browser_twofa_login.wait_for_otp", return_value="fixture-otp"),
            patch("core.browser_twofa_login._clear_otp_inputs"),
            patch("core.browser_twofa_login._type_otp"),
            patch(
                "core.browser_twofa_login._click_continue",
                side_effect=ValueError("sensitive-fixture-marker"),
            ),
            patch("core.browser_twofa_login._wait_after_email_otp_submit", return_value="accepted"),
            patch("core.browser_twofa_login.acknowledge_verification_code"),
            patch(
                "core.browser_twofa_login._fetch_session_after_workspace",
                return_value={"accessToken": "fixture-token"},
            ),
            self.assertLogs("core.browser_twofa_login", level="DEBUG") as captured,
        ):
            result = _login_existing_account(driver, "user@example.com", "fixture-password")

        self.assertEqual(result["accessToken"], "fixture-token")
        self.assertTrue(any("ValueError" in line for line in captured.output))
        self.assertNotIn("sensitive-fixture-marker", "\n".join(captured.output))


class BrowserTwofaWorkspaceChooserTests(unittest.TestCase):
    """Multi-workspace accounts stop at /workspace; the personal entry must win."""

    def test_only_the_workspace_route_counts_as_chooser(self):
        for url in (
            "https://auth.openai.com/workspace",
            "https://auth.openai.com/workspace/",
            "https://auth.openai.com/workspace?next=1",
        ):
            with self.subTest(url=url):
                driver = type("Driver", (), {"current_url": url})()
                self.assertTrue(_on_workspace_chooser(driver))

    def test_other_routes_are_not_the_chooser(self):
        for url in (
            "https://auth.openai.com/workspaces",
            "https://chatgpt.com/",
            "https://auth.openai.com/mfa-challenge/abc",
            "https://auth.openai.com/log-in/password",
        ):
            with self.subTest(url=url):
                driver = type("Driver", (), {"current_url": url})()
                self.assertFalse(_on_workspace_chooser(driver))

    @patch("core.browser_twofa_login._human_click")
    def test_selects_personal_workspace_over_team_entry(self, human_click):
        class Element:
            def __init__(self, value):
                self._value = value

            def get_attribute(self, name):
                return self._value if name == "value" else None

        team = Element("11111111-1111-1111-1111-111111111111")
        personal = Element("22222222-2222-2222-2222-222222222222")

        class Driver:
            def execute_script(self, _script, *_args):
                return {"ok": True, "value": "22222222-2222-2222-2222-222222222222", "text": "個人アカウント"}

            def find_elements(self, _by, _selector):
                return [team, personal]

        self.assertTrue(_select_personal_workspace(Driver()))
        human_click.assert_called_once()
        self.assertIs(human_click.call_args.args[1], personal)

    def test_returns_false_when_no_workspace_entry_is_offered(self):
        class Driver:
            current_url = "https://auth.openai.com/workspace"

            def execute_script(self, _script, *_args):
                return {"ok": False, "reason": "no_workspace_entries"}

        self.assertFalse(_select_personal_workspace(Driver()))

    def test_falls_back_to_script_click_when_element_lookup_fails(self):
        calls = []

        class Driver:
            def execute_script(self, script, *args):
                calls.append(args)
                if len(calls) == 1:
                    return {"ok": True, "value": "w-1", "text": "personal"}
                return True

            def find_elements(self, _by, _selector):
                raise RuntimeError("adapter without element lookup")

        self.assertTrue(_select_personal_workspace(Driver()))
        self.assertEqual(calls[1], ("w-1",))

    @patch("core.browser_twofa_login._select_personal_workspace", return_value=True)
    def test_chooser_completion_stops_once_the_page_has_left(self, select):
        driver = type("Driver", (), {"current_url": "https://auth.openai.com/workspace"})()

        states = iter([True, True, False])

        with patch("core.browser_twofa_login._on_workspace_chooser", side_effect=lambda _d: next(states)):
            self.assertTrue(_complete_workspace_chooser(driver, timeout=5))
        select.assert_called_once_with(driver)

    @patch("core.browser_twofa_login._fetch_chatgpt_session", return_value={"accessToken": "token"})
    @patch("core.browser_twofa_login._complete_workspace_chooser", return_value=True)
    def test_session_read_answers_the_chooser_first(self, complete, fetch_session):
        driver = type("Driver", (), {"current_url": "https://auth.openai.com/workspace"})()

        result = _fetch_session_after_workspace(driver, timeout=30)

        self.assertEqual(result["accessToken"], "token")
        complete.assert_called_once_with(driver)
        fetch_session.assert_called_once_with(driver, timeout=30)

    @patch("core.browser_twofa_login._fetch_chatgpt_session", return_value={"accessToken": "token"})
    @patch("core.browser_twofa_login._complete_workspace_chooser")
    def test_session_read_skips_the_chooser_on_ordinary_pages(self, complete, fetch_session):
        driver = type("Driver", (), {"current_url": "https://chatgpt.com/"})()
        calls = []

        with patch("core.browser_twofa_login._on_workspace_chooser", side_effect=lambda _d: calls.append(1) or False):
            result = _fetch_session_after_workspace(driver, timeout=30)

        self.assertEqual(result["accessToken"], "token")
        complete.assert_not_called()
        fetch_session.assert_called_once_with(driver, timeout=30)

    @patch("core.browser_twofa_login._fetch_chatgpt_session", return_value={"accessToken": "token"})
    @patch("core.browser_twofa_login._complete_workspace_chooser", return_value=True)
    @patch("core.browser_twofa_login._submit_existing_account_totp", return_value="accepted")
    def test_totp_accepted_state_selects_workspace_before_reading_session(
        self,
        _submit_totp,
        complete,
        fetch_session,
    ):
        # Regression: batch ddef14d0 (windysylney@gmail.com) — TOTP accepted, the
        # page was the workspace chooser, so the session read returned no token.
        driver = type("Driver", (), {"current_url": "https://auth.openai.com/workspace"})()

        result = _finish_existing_account_totp(
            driver,
            "user@example.com",
            120,
            "JBSWY3DPEHPK3PXP",
        )

        self.assertEqual(result["accessToken"], "token")
        complete.assert_called_once_with(driver)
        fetch_session.assert_called_once_with(driver, timeout=120)


if __name__ == "__main__":
    unittest.main()

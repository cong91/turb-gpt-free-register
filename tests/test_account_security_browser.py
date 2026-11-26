import json
import unittest
from unittest.mock import Mock, call, patch

from core.account_security import (
    TwofaChangeInput,
    _extract_mfa_factor_id,
    _login_and_get_access_token,
    _MfaAuthRejectedError,
    change_twofa_in_browser,
    deactivate_2fa_in_page,
)
from core.openai_auth import AccountUnusableError


class TwofaBrowserWorkflowTests(unittest.TestCase):
    def setUp(self):
        identity = patch("core.account_security._require_browser_token_identity", return_value=None)
        self.identity = identity.start()
        self.addCleanup(identity.stop)

    def test_factor_lookup_prefers_totp_over_other_factor_types(self):
        self.assertEqual(
            _extract_mfa_factor_id(
                {
                    "native_default_factor_id": "passkey-id",
                    "factors": {
                        "totp": [{"id": "totp-id", "factor_type": "totp"}],
                        "passkeys": [{"id": "passkey-id"}],
                    },
                }
            ),
            "totp-id",
        )

    def test_deactivate_looks_up_factor_and_posts_to_disable_in_house(self):
        driver = Mock(current_url="https://chatgpt.com/")
        with (
            patch("core.account_security.fetch_session", return_value={"accessToken": "access-token"}),
            patch("core.account_security.BrowserPageTransport") as transport_cls,
        ):
            transport = transport_cls.return_value
            transport.device_id = "device-id"
            transport.get_chatgpt_headers.side_effect = lambda **_: {}
            transport.navigator_language.return_value = "en-US"
            info_response = Mock(status_code=200, text='{"mfa_enabled":true}')
            info_response.json.return_value = {
                "mfa_enabled": True,
                "mfa_enabled_v2": True,
                "native_default_factor_id": "factor-id",
                "other_providers_without_mfa": [],
                "show_push_auth": False,
                "show_sms": True,
                "show_passkey": True,
                "factors": {
                    "totp": [{
                        "id": "factor-id",
                        "factor_type": "totp",
                        "is_recovery": False,
                        "metadata": None,
                    }],
                    "push_auth": None,
                    "passkeys": [],
                    "sms": [],
                },
            }
            transport.get.return_value = info_response
            response = Mock(status_code=200, text="{}")
            transport.post.return_value = response

            result = deactivate_2fa_in_page(driver)

        self.assertTrue(result)
        transport.post.assert_called_once()
        args, kwargs = transport.post.call_args
        url = args[0]
        self.assertEqual(url, "https://chatgpt.com/backend-api/accounts/mfa/user/disable_in_house")
        self.assertEqual(json.loads(kwargs["data"]), {"factor_id": "factor-id"})
        self.assertIn("Bearer access-token", kwargs["headers"]["authorization"])
        self.assertEqual(
            kwargs["headers"]["x-openai-target-path"],
            "/backend-api/accounts/mfa/user/disable_in_house",
        )
        transport.get.assert_called_once()
        info_args, info_kwargs = transport.get.call_args
        self.assertEqual(info_args[0], "https://chatgpt.com/backend-api/accounts/mfa_info")
        self.assertEqual(
            info_kwargs["headers"]["x-openai-target-path"],
            "/backend-api/accounts/mfa_info",
        )

    def test_deactivate_does_not_post_when_factor_id_is_missing(self):
        driver = Mock(current_url="https://chatgpt.com/")
        with (
            patch("core.account_security.fetch_session", return_value={"accessToken": "access-token"}),
            patch("core.account_security.BrowserPageTransport") as transport_cls,
        ):
            transport = transport_cls.return_value
            transport.get_chatgpt_headers.return_value = {}
            transport.navigator_language.return_value = "en-US"
            info_response = Mock(status_code=200, text='{"factors":[]}')
            info_response.json.return_value = {"factors": []}
            transport.get.return_value = info_response

            with self.assertRaisesRegex(RuntimeError, "no factor_id"):
                deactivate_2fa_in_page(driver)

        transport.post.assert_not_called()

    def test_change_workflow_deactivates_before_reenrolling(self):
        driver = Mock(current_url="https://chatgpt.com/")
        item = TwofaChangeInput("user@example.com", "password", "OLDSECRET")
        self.identity.side_effect = [None, "fresh-token", "fresh-token"]
        calls = []

        def login(_driver, email, password, *, totp_secret=None):
            calls.append(("login", email, password, totp_secret))
            return {"accessToken": "fresh-token", "user": {"email": email}}

        def deactivate(_driver, *, access_token):
            calls.append(("deactivate",))
            self.assertEqual(access_token, "fresh-token")
            return True

        def setup(_driver, email, *, access_token, retry_enroll):
            self.assertFalse(retry_enroll)
            calls.append(("setup", email, access_token))
            return "NEWSECRET"

        with (
            patch("core.account_security._login_existing_account", side_effect=login),
            patch("core.account_security.deactivate_2fa_in_page", side_effect=deactivate),
            patch("core.account_security.setup_2fa_in_page", side_effect=setup),
        ):
            result = change_twofa_in_browser(driver, item)

        self.assertTrue(result["ok"])
        self.assertEqual(
            calls,
            [
                ("login", "user@example.com", "password", "OLDSECRET"),
                ("deactivate",),
                ("setup", "user@example.com", "fresh-token"),
            ],
        )
        self.assertEqual(result["new_totp_secret"], "NEWSECRET")
        self.assertEqual(self.identity.call_args_list, [
            call(driver, item, allow_empty=True), call(driver, item, None), call(driver, item),
        ])

    def test_change_uses_shared_existing_account_login_flow(self):
        driver = Mock(current_url="https://chatgpt.com/")
        item = TwofaChangeInput("user@example.com", "password", "OLDSECRET")
        self.identity.side_effect = [None, "fresh-token", "fresh-token"]
        with (
            patch(
                "core.account_security._login_existing_account",
                return_value={"accessToken": "fresh-token", "user": {"email": item.email}},
            ) as login,
            patch(
                "core.email_change._login_chatgpt_with_credentials",
                side_effect=AssertionError("legacy credential login must not be used"),
            ),
            patch("core.account_security._oauth_login_and_get_access_token", return_value="oauth-token"),
            patch("core.account_security.deactivate_2fa_in_page") as deactivate,
            patch("core.account_security.setup_2fa_in_page", return_value="NEWSECRET"),
        ):
            result = change_twofa_in_browser(driver, item)

        self.assertTrue(result["ok"])
        login.assert_called_once_with(
            driver,
            item.email,
            item.password,
            totp_secret=item.current_totp_secret,
        )
        deactivate.assert_called_once_with(driver, access_token="fresh-token")
        self.assertEqual(self.identity.call_args_list, [
            call(driver, item, allow_empty=True), call(driver, item, None), call(driver, item),
        ])

    def test_login_failure_falls_through_once_to_oauth(self):
        driver = Mock(current_url="https://chatgpt.com/")
        item = TwofaChangeInput("user@example.com", "password", "OLDSECRET")
        self.identity.side_effect = [None, "fresh-token", "fresh-token"]
        with (
            patch(
                "core.account_security._login_existing_account",
                side_effect=RuntimeError("ChatGPT login did not provide accessToken"),
            ) as login,
            patch(
                "core.account_security._oauth_login_and_get_access_token",
                return_value="fresh-token",
            ) as oauth_login,
            patch("core.account_security.deactivate_2fa_in_page") as deactivate,
            patch("core.account_security.setup_2fa_in_page", return_value="NEWSECRET"),
        ):
            result = change_twofa_in_browser(driver, item)

        self.assertTrue(result["ok"])
        login.assert_called_once()
        oauth_login.assert_called_once_with(item, proxy=None)
        deactivate.assert_called_once_with(driver, access_token="fresh-token")
        self.assertEqual(result["access_token"], "fresh-token")
        self.assertEqual(self.identity.call_args_list, [
            call(driver, item, allow_empty=True), call(driver, item, "fresh-token"), call(driver, item),
        ])

    def test_stored_access_token_failure_logs_in_once_on_the_same_profile(self):
        driver = Mock(current_url="https://chatgpt.com/")
        item = TwofaChangeInput("user@example.com", "password", "OLDSECRET")
        with (
            patch(
                "core.account_security._require_browser_token_identity",
                side_effect=["expired-token", "fresh-token", "fresh-token"],
            ) as identity,
            patch(
                "core.account_security.deactivate_2fa_in_page",
                side_effect=[_MfaAuthRejectedError("HTTP 401", disable_submitted=False), True],
            ) as deactivate,
            patch(
                "core.account_security.setup_2fa_in_page",
                return_value="NEWSECRET",
            ),
            patch(
                "core.account_security._login_existing_account",
                return_value={"accessToken": "fresh-token", "user": {"email": item.email}},
            ) as login,
        ):
            result = change_twofa_in_browser(
                driver,
                item,
                access_token="expired-token",
                allow_oauth_fallback=False,
            )

        self.assertTrue(result["ok"])
        login.assert_called_once_with(
            driver,
            item.email,
            item.password,
            totp_secret=item.current_totp_secret,
        )
        self.assertEqual(
            [invocation.kwargs["access_token"] for invocation in deactivate.call_args_list],
            ["expired-token", "fresh-token"],
        )
        self.assertEqual(identity.call_args_list, [
            call(driver, item, allow_empty=True), call(driver, item, None), call(driver, item),
        ])
        self.assertEqual(result["access_token"], "fresh-token")

    def test_stored_access_token_success_skips_credential_login(self):
        driver = Mock(current_url="https://chatgpt.com/")
        item = TwofaChangeInput("user@example.com", "password", "OLDSECRET")
        with (
            patch("core.account_security._require_browser_token_identity", return_value="stored-token"),
            patch("core.account_security.deactivate_2fa_in_page") as deactivate,
            patch("core.account_security.setup_2fa_in_page", return_value="NEWSECRET"),
            patch("core.account_security._login_and_get_access_token") as login,
        ):
            result = change_twofa_in_browser(
                driver,
                item,
                access_token="stored-token",
                allow_oauth_fallback=False,
            )

        self.assertTrue(result["ok"])
        login.assert_not_called()
        deactivate.assert_called_once_with(driver, access_token="stored-token")

    def test_change_resume_after_remote_disable_skips_second_deactivate(self):
        driver = Mock(current_url="https://chatgpt.com/")
        item = TwofaChangeInput("user@example.com", "password", "OLDSECRET")
        with (
            patch("core.account_security._require_browser_token_identity", return_value="stored-token"),
            patch("core.account_security.deactivate_2fa_in_page") as deactivate,
            patch("core.account_security.setup_2fa_in_page", return_value="NEWSECRET") as setup,
            patch("core.account_security._login_and_get_access_token") as login,
        ):
            result = change_twofa_in_browser(
                driver,
                item,
                access_token="stored-token",
                allow_oauth_fallback=False,
                resume_after_remote_disable=True,
            )

        self.assertTrue(result["ok"])
        self.assertTrue(result["remote_disabled"])
        login.assert_not_called()
        deactivate.assert_not_called()
        setup.assert_called_once_with(driver, item.email, access_token="stored-token", retry_enroll=False)

    def test_login_session_failure_does_not_repeat_before_oauth(self):
        driver = Mock(current_url="https://chatgpt.com/")
        item = TwofaChangeInput("user@example.com", "password", "OLDSECRET")
        self.identity.side_effect = [None, "fresh-token", "fresh-token"]
        with (
            patch(
                "core.account_security._login_existing_account",
                side_effect=RuntimeError("ChatGPT login did not provide accessToken"),
            ) as login,
            patch(
                "core.account_security._oauth_login_and_get_access_token",
                return_value="fresh-token",
            ) as oauth_login,
            patch("core.account_security.deactivate_2fa_in_page"),
            patch("core.account_security.setup_2fa_in_page", return_value="NEWSECRET"),
        ):
            result = change_twofa_in_browser(driver, item)

        self.assertTrue(result["ok"])
        self.assertEqual(result["access_token"], "fresh-token")
        login.assert_called_once()
        oauth_login.assert_called_once_with(item, proxy=None)
        self.assertEqual(self.identity.call_args_list, [
            call(driver, item, allow_empty=True), call(driver, item, "fresh-token"), call(driver, item),
        ])

    def test_oauth_fallback_requires_matching_current_browser_token(self):
        driver = Mock(current_url="https://chatgpt.com/")
        item = TwofaChangeInput("user@example.com", "password", "OLDSECRET")
        self.identity.side_effect = [None, "oauth-token", "oauth-token"]
        with (
            patch(
                "core.account_security._login_and_get_access_token",
                side_effect=RuntimeError("ChatGPT login did not provide accessToken"),
            ),
            patch(
                "core.account_security._oauth_login_and_get_access_token",
                return_value="oauth-token",
            ) as oauth_login,
            patch("core.account_security.deactivate_2fa_in_page") as deactivate,
            patch("core.account_security.setup_2fa_in_page", return_value="NEWSECRET") as setup,
        ):
            result = change_twofa_in_browser(driver, item, proxy="proxy://fresh")

        self.assertTrue(result["ok"])
        oauth_login.assert_called_once_with(item, proxy="proxy://fresh")
        deactivate.assert_called_once_with(driver, access_token="oauth-token")
        setup.assert_called_once_with(driver, item.email, access_token="oauth-token", retry_enroll=False)
        self.assertEqual(self.identity.call_args_list, [
            call(driver, item, allow_empty=True),
            call(driver, item, "oauth-token"),
            call(driver, item),
        ])

    def test_change_does_not_fallback_to_oauth_when_password_is_rejected(self):
        driver = Mock(current_url="https://chatgpt.com/")
        item = TwofaChangeInput("user@example.com", "wrong-password", "OLDSECRET")
        error = RuntimeError("ChatGPT credential login password was rejected")
        with (
            patch("core.account_security._login_and_get_access_token", side_effect=error),
            patch("core.account_security._oauth_login_and_get_access_token") as oauth_login,
        ):
            result = change_twofa_in_browser(driver, item)

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "ChatGPT browser login failed")
        self.assertNotIn(item.password, result["error"])
        self.assertTrue(result["remote_change_not_started"])
        oauth_login.assert_not_called()

    def test_change_does_not_fallback_to_oauth_when_browser_dom_is_unavailable(self):
        driver = Mock(current_url="https://chatgpt.com/auth/login")
        item = TwofaChangeInput("dom@example.com", "password", "OLDSECRET")
        with (
            patch(
                "core.account_security._login_existing_account",
                side_effect=RuntimeError("找不到邮箱输入框/邮箱入口"),
            ),
            patch("core.account_security._oauth_login_and_get_access_token") as oauth_login,
        ):
            result = change_twofa_in_browser(driver, item)

        self.assertFalse(result["ok"])
        self.assertIn("browser login failed", result["error"])
        oauth_login.assert_not_called()

    def test_failure_logs_only_fixed_stage_code_and_exception_type(self):
        driver = Mock(current_url="https://chatgpt.com/")
        item = TwofaChangeInput("user@example.com", "PASSWORD-SENTINEL", "TOTP-SENTINEL")
        setup_error = RuntimeError("PASSWORD-SENTINEL TOTP-SENTINEL NEW-SEED-SENTINEL")
        with (
            patch("core.account_security._login_and_get_access_token", return_value="token"),
            patch("core.account_security.deactivate_2fa_in_page", return_value=True),
            patch("core.account_security._require_browser_token_identity", return_value="token"),
            patch("core.account_security.setup_2fa_in_page", side_effect=setup_error),
            self.assertLogs("core.account_security", level="WARNING") as captured,
        ):
            result = change_twofa_in_browser(driver, item, keep_session=True)

        output = "\\n".join(captured.output)
        self.assertEqual(result["diagnostic_code"], "twofa_setup_failed")
        self.assertIn("stage=2FA setup", output)
        self.assertIn("exception=RuntimeError", output)
        for secret in ("PASSWORD-SENTINEL", "TOTP-SENTINEL", "NEW-SEED-SENTINEL"):
            self.assertNotIn(secret, output)

    def test_deactivated_login_is_not_retried(self):
        driver = Mock(current_url="https://chatgpt.com/")
        item = TwofaChangeInput("locked@example.com", "password", "OLDSECRET")
        with (
            patch(
                "core.account_security._login_existing_account",
                side_effect=AccountUnusableError("OpenAI đã khóa tài khoản", error_code="account_deactivated"),
            ) as login,
            self.assertRaisesRegex(AccountUnusableError, "đã khóa"),
        ):
            _login_and_get_access_token(driver, item)

        login.assert_called_once()


if __name__ == "__main__":
    unittest.main()

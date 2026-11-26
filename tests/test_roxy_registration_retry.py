import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import registration_flow, roxy_registration
from tests.test_force_password_flow import _patch_owned_twofa_setup


class RoxyRegistrationRetryTests(unittest.TestCase):
    def _run_successful_roxy_registration(self, *, browser_geo, browser_ip=None):
        email = "user@example.com"
        driver = Mock()
        opened = SimpleNamespace(profile_id="profile-geo", raw={})
        client = Mock()
        client.open_profile.return_value = opened
        checkpoint = Mock(return_value=7)
        save = Mock(return_value=7)

        with ExitStack() as stack:
            for target in (
                "core.roxy_registration._center_browser_window",
                "core.registration_flow._safe_get",
                "core.registration_flow._page_warmup",
                "core.registration_flow._maybe_accept",
                "core.registration_flow._check_manual_stop",
                "core.roxy_registration._complete_email_otp",
                "core.registration_flow.human_delay",
                "core.roxy_registration.post_register_dwell",
            ):
                stack.enter_context(patch(target))
            stack.enter_context(patch("core.roxy_registration.RoxyBrowserClient", return_value=client))
            stack.enter_context(patch("core.roxy_registration._build_driver", return_value=driver))
            stack.enter_context(patch("core.roxy_registration.SeleniumTrafficTracker", side_effect=RuntimeError("disabled")))
            stack.enter_context(patch("core.registration_network_identity.probe_browser_geo", return_value=browser_geo))
            if browser_ip is not None:
                stack.enter_context(patch("core.registration_network_identity.probe_browser_public_ip", return_value=browser_ip))
            stack.enter_context(patch("core.registration_flow._submit_email_and_wait_next", return_value="password"))
            stack.enter_context(patch("core.registration_flow._fill_password_page_if_present", return_value="openai-password"))
            stack.enter_context(patch("core.registration_flow._complete_profile_page", return_value=True))
            stack.enter_context(
                patch(
                    "core.registration_flow._fetch_chatgpt_session",
                    return_value={"accessToken": "access-token", "user": {}, "account": {}, "expires": None},
                )
            )
            stack.enter_context(patch("core.roxy_registration.resolve_email_source", return_value="paymesh"))
            stack.enter_context(patch("core.account_persistence.checkpoint_account_data", checkpoint))
            stack.enter_context(patch("core.account_persistence.save_account_data", save))
            stack.enter_context(patch("config.twofa.ENABLE_2FA", False))
            stack.enter_context(patch("config.register.AUTO_PLAN_CHECK_AFTER_REGISTER", False))
            stack.enter_context(patch("config.register.AUTO_CODEX_FOR_FREE_AFTER_REGISTER", False))
            stack.enter_context(patch("config.register.AUTO_PAY153_FOR_FREE_TRIAL_AFTER_REGISTER", False))
            stack.enter_context(patch("config.codex.ENABLE_CODEX_AUTO", False))
            stack.enter_context(patch("config.roxybrowser.ROXY_KEEP_BROWSER_OPEN", True))

            result = roxy_registration.run_roxy_registration(
                email=email,
                name="Test User",
                birthday="1990-01-01",
                proxy="socks5://127.0.0.1:25000",
            )

        return result, checkpoint, save

    def test_roxy_registration_persists_browser_ip_and_geo_locale(self):
        browser_geo = {"ip": "203.0.113.10", "country": "VN", "timezone": "Asia/Ho_Chi_Minh"}
        result, checkpoint, save = self._run_successful_roxy_registration(browser_geo=browser_geo)

        self.assertTrue(result["success"])
        self.assertEqual(checkpoint.call_args.kwargs["registration_ip"], "203.0.113.10")
        self.assertEqual(checkpoint.call_args.kwargs["extra"]["network_identity"]["browser_geo"], browser_geo)
        self.assertEqual(save.call_args.kwargs["registration_ip"], "203.0.113.10")
        self.assertEqual(save.call_args.kwargs["extra"]["network_identity"]["browser_geo"], browser_geo)

    def test_roxy_registration_falls_back_to_direct_browser_ip_probe(self):
        result, checkpoint, save = self._run_successful_roxy_registration(
            browser_geo={},
            browser_ip="198.51.100.7",
        )

        self.assertTrue(result["success"])
        self.assertEqual(checkpoint.call_args.kwargs["registration_ip"], "198.51.100.7")
        self.assertEqual(save.call_args.kwargs["registration_ip"], "198.51.100.7")

    def test_free_without_plus_trial_runs_codex_oauth_in_current_profile(self):
        email = "user@example.com"
        driver = Mock()
        opened = SimpleNamespace(profile_id="profile-1", raw={"profile": "profile-1"})
        client = Mock()
        client.open_profile.return_value = opened
        codex_result = {"ok": True, "status": "success"}

        def run_auto(**kwargs):
            return {
                "plan": {
                    "ok": True,
                    "current_plan_type": "free",
                    "plus_trial_eligible": False,
                },
                "codex": kwargs["run_codex"](),
            }

        with ExitStack() as stack:
            for target in (
                "core.roxy_registration._center_browser_window",
                "core.registration_flow._safe_get",
                "core.registration_flow._page_warmup",
                "core.registration_flow._maybe_accept",
                "core.registration_flow._check_manual_stop",
                "core.roxy_registration._complete_email_otp",
                "core.registration_flow.human_delay",
                "core.roxy_registration.post_register_dwell",
            ):
                stack.enter_context(patch(target))
            stack.enter_context(patch("core.roxy_registration.RoxyBrowserClient", return_value=client))
            stack.enter_context(patch("core.roxy_registration._build_driver", return_value=driver))
            stack.enter_context(patch("core.registration_flow._submit_email_and_wait_next", return_value="password"))
            stack.enter_context(patch("core.registration_flow._fill_password_page_if_present", return_value="openai-password"))
            stack.enter_context(patch("core.registration_flow._complete_profile_page", return_value=True))
            stack.enter_context(
                patch(
                    "core.registration_flow._fetch_chatgpt_session",
                    return_value={"accessToken": "access-token", "user": {}, "account": {}, "expires": None},
                )
            )
            stack.enter_context(patch("core.roxy_registration.resolve_email_source", return_value="gmail_api_url"))
            stack.enter_context(patch("core.account_persistence.checkpoint_account_data", return_value=7))
            _patch_owned_twofa_setup(
                stack, "core.roxy_registration", email=email, account_id=7,
                password="openai-password", setup_return_value="TOTPSECRET",
            )
            stack.enter_context(
                patch("core.registration_auto_codex.run_registration_auto_codex", side_effect=run_auto)
            )
            run_codex = stack.enter_context(
                patch("core.codex_oauth.run_codex_oauth", return_value=codex_result)
            )
            stack.enter_context(patch("core.account_persistence.save_account_data", return_value=7))
            stack.enter_context(patch("config.twofa.ENABLE_2FA", True))
            stack.enter_context(patch("config.codex.ENABLE_CODEX_AUTO", False))
            stack.enter_context(patch("config.register.AUTO_PLAN_CHECK_AFTER_REGISTER", False))
            stack.enter_context(patch("config.register.AUTO_CODEX_FOR_FREE_AFTER_REGISTER", True))
            stack.enter_context(patch("config.roxybrowser.ROXY_KEEP_BROWSER_OPEN", True))
            result = roxy_registration.run_roxy_registration(
                email=email,
                name="Test User",
                birthday="1990-01-01",
                proxy="socks5://127.0.0.1:25000",
            )

        self.assertTrue(result["success"])
        run_codex.assert_called_once_with(
            email,
            oauth_driver="roxy",
            force=True,
            credentials=unittest.mock.ANY,
            existing_driver=driver,
            existing_opened=opened,
        )

    @patch("core.registration_flow._assert_not_external_idp")
    @patch("core.registration_flow._maybe_accept")
    @patch("core.registration_flow.human_delay")
    @patch("core.registration_flow._wait_email_submit_next_state", side_effect=["unknown", "otp"])
    @patch("core.registration_flow._submit_email_step")
    @patch("core.registration_flow._email_input_value_state")
    def test_retry_reloads_login_page_after_spa_clears_email_inputs(
        self,
        email_state,
        _submit,
        _wait_state,
        _human_delay,
        maybe_accept,
        assert_not_external,
    ):
        driver = Mock()
        email = "user@example.com"
        email_state.side_effect = [
            {"url": "https://chatgpt.com/auth/login", "inputs": [{"value": email}]},
            {"url": "https://chatgpt.com/auth/login", "inputs": [{"value": email}]},
        ]

        def type_email(_driver, _email, timeout):
            if type_email.calls and not driver.get.called:
                raise RuntimeError("stale SPA login DOM")
            type_email.calls += 1

        type_email.calls = 0
        with patch("core.registration_flow._type_email_address", side_effect=type_email):
            result = registration_flow._submit_email_and_wait_next(driver, email, attempts=2)

        self.assertEqual(result, "otp")
        driver.get.assert_called_once_with("https://chatgpt.com/auth/login")
        maybe_accept.assert_called_once_with(driver)
        assert_not_external.assert_called_once_with(driver, "retry login page")
        self.assertEqual(type_email.calls, 2)

    def test_email_input_wait_rechecks_late_browser_challenge(self):
        driver = Mock(current_url="https://chatgpt.com/auth/login")
        email_input = object()
        with (
            patch("core.browser_email_entry._find_any", side_effect=[RuntimeError("email input is not mounted"), email_input]) as find_input,
            patch("core.browser_email_entry._email_entry_state", return_value={
                "url": "https://chatgpt.com/auth/login",
                "title": "Chờ một chút...",
                "inputs": [],
                "actions": [],
            }),
            patch(
                "core.browser_email_entry._browser_challenge_state",
                return_value={"is_challenge": True, "reason": "chờ một chút"},
            ),
            patch(
                "core.browser_email_entry._wait_for_browser_challenge",
                return_value={"is_challenge": False},
            ) as wait_for_challenge,
            patch("core.browser_email_entry._click_email_entry_option", return_value=False),
            patch("core.browser_email_entry.time.sleep"),
        ):
            from core.browser_email_entry import _wait_for_email_input

            result = _wait_for_email_input(driver, timeout=1)

        self.assertIs(result, email_input)
        self.assertEqual(find_input.call_count, 2)
        wait_for_challenge.assert_called_once_with(driver, timeout=unittest.mock.ANY)


if __name__ == "__main__":
    unittest.main()

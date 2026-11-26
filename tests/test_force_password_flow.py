"""Regression: registration must always force password creation, never OTP-only."""
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import (
    browser_use_registration,
    cloakbrowser_registration,
    registration_flow,
    roxy_registration,
)
from core.browser_transport import BrowserPageTransport
from core.openai_auth import AccountUnusableError


def _patch_owned_twofa_setup(
    stack, module: str, *, email: str, account_id: int, password: str,
    setup_side_effect=None, setup_return_value="JBSWY3DPEHPK3PXP",
):
    generation = "setup-generation"
    credential_generation = "credential-generation"
    stack.enter_context(patch(
        f"{module}.db.get_account",
        side_effect=[
            {
                "id": account_id,
                "email": email,
                "registration_password": password,
                "twofa_generation": "initial-generation",
                "credential_generation": credential_generation,
            },
            {
                "id": account_id,
                "email": email,
                "registration_password": password,
                "twofa_generation": generation,
                "credential_generation": credential_generation,
            },
        ],
    ))
    claim = stack.enter_context(patch(
        f"{module}.db.claim_twofa_change",
        return_value={"account_id": account_id, "created": False, "generation": generation},
    ))
    setup_kwargs = (
        {"side_effect": setup_side_effect}
        if setup_side_effect is not None
        else {"return_value": "JBSWY3DPEHPK3PXP"}
    )
    setup = stack.enter_context(patch("core.twofa_setup.setup_2fa", **setup_kwargs))
    finish = stack.enter_context(patch(f"{module}.db.finish_twofa_setup", return_value=True))
    metadata = stack.enter_context(patch(f"{module}.db.update_twofa_setup_metadata", return_value=True))
    finalize = stack.enter_context(patch(f"{module}.db.finalize_twofa_setup", return_value=True))
    release = stack.enter_context(patch(f"{module}.db.release_twofa_change", return_value=True))
    stack.enter_context(patch(f"{module}.resolve_email_source", return_value="outlook"))
    stack.enter_context(patch(f"{module}.human_delay"))
    stack.enter_context(patch(
        "core.account_save_metadata.prepare_account_save_metadata",
        return_value={
            "extra": {
                "user": {}, "account": {}, "expires": None,
                "registration_password": password,
            },
            "source_cdk": None,
            "account_locale": None,
            "account_country": None,
            "account_locale_source": None,
        },
    ))
    stack.enter_context(patch("core.account_archive._append_batch_archive"))
    stack.enter_context(patch("core.email_provider.mark_email_consumed"))
    return {
        "setup": setup,
        "claim": claim,
        "finish": finish,
        "metadata": metadata,
        "finalize": finalize,
        "release": release,
    }


class ForcePasswordFlowTests(unittest.TestCase):
    def setUp(self):
        # These tests exercise password-page navigation, not post-registration automation.
        self._config_patches = ExitStack()
        self._config_patches.enter_context(
            patch("config.register.AUTO_PLAN_CHECK_AFTER_REGISTER", False)
        )
        self._config_patches.enter_context(
            patch("config.register.AUTO_CODEX_FOR_FREE_AFTER_REGISTER", False)
        )
        self._config_patches.enter_context(
            patch("config.register.AUTO_PAY153_FOR_FREE_TRIAL_AFTER_REGISTER", False)
        )
        self._config_patches.enter_context(patch("config.codex.ENABLE_CODEX_AUTO", False))
        self._config_patches.enter_context(patch.object(cloakbrowser_registration, "post_register_dwell"))
        self._config_patches.enter_context(patch.object(roxy_registration, "post_register_dwell"))
        self._config_patches.enter_context(patch.object(roxy_registration._cfg, "ROXY_LOCAL_ASSET_CACHE_ENABLED", False))
        self._config_patches.enter_context(patch("config.humanize.ENABLE_HUMANIZE_DELAY", False))
        # The browser and provider are synthetic; keep their background work out of these tests.
        for target in (
            "core.registration_flow._safe_get",
            "core.registration_flow._page_warmup",
            "core.cloakbrowser_registration._after_cloak_profile_submit",
            "core.cloakbrowser_registration.acknowledge_verification_code",
            "core.email_provider.release_email",
        ):
            self._config_patches.enter_context(patch(target))
        for module in (registration_flow, cloakbrowser_registration, roxy_registration):
            self._config_patches.enter_context(patch.object(module, "snapshot_verification_code", return_value=None))
            self._config_patches.enter_context(patch.object(module, "resolve_email_source", return_value="outlook"))
        self.addCleanup(self._config_patches.close)

    def test_password_submit_error_never_falls_through_to_otp(self):
        """A password-page error must stop before the caller consumes an OTP."""
        driver = Mock(current_url="https://auth.openai.com/create-account/password")
        clock = iter((0.0, 0.0, 0.0, 21.0))

        with patch("core.registration_flow._raise_if_account_unusable"), \
            patch("core.registration_flow._is_email_verification_page", return_value=False), \
            patch("core.registration_flow._password_page_state", return_value={  # noqa: SIM117
                "url": "https://auth.openai.com/create-account/password",
            }), \
            patch("core.registration_flow._is_signup_password_page", return_value=True), \
            patch("core.registration_flow._registration_password", return_value="Secret123!"), \
            patch("core.registration_flow._human_type_text"), \
            patch("core.registration_flow.human_delay"), \
            patch("core.registration_flow._human_click"), \
            patch("core.registration_flow._wait_after_password_submit"), \
            patch("core.registration_flow._has_access_token", return_value=False), \
            patch("core.registration_flow._page_snapshot", return_value={
                "url": "https://auth.openai.com/create-account/password",
                "errors": ["Không tạo được tài khoản. Vui lòng thử lại."],
                "text": "Tạo mật khẩu Không tạo được tài khoản. Vui lòng thử lại.",
            }), \
            patch("core.registration_flow.time.time", side_effect=clock), \
            patch("core.registration_flow.time.sleep"):
            with self.assertRaisesRegex(RuntimeError, "密码页提交失败"):
                registration_flow._fill_password_page_if_present(
                    driver, "user@example.com", timeout=25,
                )

    def test_cloak_auto_codex_passes_registration_password_and_totp_to_oauth(self):
        """Cloak registration must use password + authenticator TOTP when available."""
        driver = type("BrowserSeleniumDriver", (Mock,), {})()
        opened = SimpleNamespace(profile_id="cloak-test", raw={})
        auto_codex_kwargs = {}
        otp_events = []

        def run_auto_codex(**kwargs):
            auto_codex_kwargs.update(kwargs)
            return {"plan": {"ok": True}, "codex": kwargs["run_codex"]()}

        with ExitStack() as stack:
            stack.enter_context(patch("core.cloakbrowser_registration.build_cloak_driver", return_value=(driver, opened)))
            stack.enter_context(patch("core.cloakbrowser_registration._twofa_cfg.ENABLE_2FA", True))
            stack.enter_context(patch("config.register.AUTO_CODEX_FOR_FREE_AFTER_REGISTER", True))
            stack.enter_context(patch("config.codex.ENABLE_CODEX_AUTO", True))
            stack.enter_context(patch("core.registration_flow._safe_get"))
            stack.enter_context(patch("core.registration_flow._maybe_accept"))
            stack.enter_context(patch("core.registration_flow._check_manual_stop"))
            stack.enter_context(patch("core.registration_flow._submit_email_and_wait_next", return_value="password"))
            stack.enter_context(patch("core.registration_flow._fill_password_page_if_present", return_value="Secret123!"))
            stack.enter_context(patch("core.registration_flow._complete_profile_page", return_value=True))
            fetch_session = stack.enter_context(
                patch(
                    "core.registration_flow._fetch_chatgpt_session",
                    return_value={"accessToken": "tok", "user": {}, "account": {}},
                )
            )
            stack.enter_context(
                patch(
                    "core.cloakbrowser_registration.wait_for_otp",
                    side_effect=lambda *args, **kwargs: otp_events.append("otp") or "123456",
                )
            )
            stack.enter_context(
                patch("core.cloakbrowser_registration.snapshot_verification_code", return_value=None)
            )
            stack.enter_context(
                patch(
                    "core.cloakbrowser_registration._wait_for_otp_inputs",
                    side_effect=lambda *args, **kwargs: otp_events.append("ready") or {"inputs": [{}]},
                )
            )
            stack.enter_context(patch("core.cloakbrowser_registration._clear_otp_inputs"))
            stack.enter_context(patch("core.cloakbrowser_registration._type_otp"))
            stack.enter_context(patch("core.cloakbrowser_registration._click_continue"))
            stack.enter_context(patch("core.cloakbrowser_registration._wait_after_email_otp_submit", return_value="accepted"))
            stack.enter_context(patch("core.account_persistence.checkpoint_account_data", return_value=7))
            lifecycle = _patch_owned_twofa_setup(
                stack,
                "core.cloakbrowser_registration",
                email="user@example.com",
                account_id=7,
                password="Secret123!",
            )
            setup_2fa = lifecycle["setup"]
            stack.enter_context(patch("core.registration_auto_codex.run_registration_auto_codex", side_effect=run_auto_codex))
            run_codex = stack.enter_context(
                patch("core.codex_oauth.run_codex_oauth", return_value={"ok": True, "status": "success"})
            )
            stack.enter_context(patch("core.account_persistence.save_account_data", return_value=8))
            stack.enter_context(patch("core.registration_flow.resolve_email_source", return_value="outlook"))
            stack.enter_context(patch("core.registration_flow.human_delay"))
            stack.enter_context(patch("core.cloakbrowser_registration._cfg.CLOAK_KEEP_BROWSER_OPEN", True))
            result = cloakbrowser_registration.run_cloak_registration(
                email="user@example.com", name="Test", birthday="1990-01-01",
            )

        self.assertTrue(result["success"])
        credentials = run_codex.call_args.kwargs["credentials"]
        self.assertEqual(credentials.email, "user@example.com")
        self.assertEqual(credentials.password, "Secret123!")
        self.assertEqual(credentials.totp_secret, "JBSWY3DPEHPK3PXP")
        self.assertIs(auto_codex_kwargs["browser_transport"].driver, driver)
        self.assertEqual(fetch_session.call_args.kwargs["auto_jump_wait"], 45)
        setup_2fa.assert_called_once()
        self.assertIsInstance(setup_2fa.call_args.args[0], BrowserPageTransport)
        self.assertIs(setup_2fa.call_args.args[0].driver, driver)
        self.assertEqual(otp_events[:2], ["ready", "otp"])

    def test_browser_use_password_page_never_switches_to_passwordless_otp(self):
        """Browser Use must fill registration password instead of selecting OTP-only."""
        page = Mock()
        with patch("core.browser_use_registration._quick_auth_state", return_value={"state": "password", "url": "https://auth.openai.com/create-account/password"}), \
            patch("core.browser_use_registration._browser_use_heartbeat", return_value=page), \
            patch("core.browser_use_registration._click_passwordless_signup_if_present", return_value=True) as passwordless, \
            patch("core.browser_use_registration._registration_password", return_value="Secret123!"), \
            patch("core.browser_use_registration._fill_first", return_value=True) as fill_first, \
            patch("core.browser_use_registration._click_first", return_value=True), \
            patch("core.browser_use_registration._bu_delay"), \
            patch("core.browser_use_registration._human_pause"), \
            patch("core.browser_use_registration._fast_mode", return_value=False):
            result = browser_use_registration._fill_password_if_present(
                page, "user@example.com", timeout=5,
            )

        self.assertEqual(result, "Secret123!")
        passwordless.assert_not_called()
        fill_first.assert_called_once()

    def test_browser_use_email_verification_state_switches_to_password_page(self):
        """Direct OTP transitions must be redirected to password creation first."""
        page = Mock()
        with patch(
            "core.browser_use_registration._quick_auth_state",
            side_effect=[
                {"state": "email_verification", "url": "https://auth.openai.com/email-verification"},
                {"state": "password", "url": "https://auth.openai.com/create-account/password"},
                {"state": "password", "url": "https://auth.openai.com/create-account/password"},
            ],
        ), \
            patch("core.browser_use_registration._browser_use_heartbeat", return_value=page), \
            patch("core.browser_use_registration._click_continue_with_password_link", return_value=True) as click_password, \
            patch("core.browser_use_registration._registration_password", return_value="Secret123!"), \
            patch("core.browser_use_registration._fill_first", return_value=True), \
            patch("core.browser_use_registration._click_first", return_value=True), \
            patch("core.browser_use_registration._bu_delay"), \
            patch("core.browser_use_registration._human_pause"), \
            patch("core.browser_use_registration._fast_mode", return_value=False):
            result = browser_use_registration._fill_password_if_present(
                page, "user@example.com", timeout=5,
            )

        self.assertEqual(result, "Secret123!")
        click_password.assert_called_once_with(page)

    def test_cloak_password_step_is_forced_when_email_transition_reports_otp(self):
        """Cloak must switch from OTP-only state to password creation first."""
        driver = Mock()
        opened = Mock(profile_id="cloak-test", raw={})
        call_order = []

        def click_password_link(current_driver):
            call_order.append(("click_password_link", current_driver))

        def fill_password(current_driver, email, timeout=25):
            call_order.append(("fill_password", current_driver, email, timeout))
            return "Secret123!"

        with patch("core.cloakbrowser_registration.build_cloak_driver", return_value=(driver, opened)), \
            patch("core.cloakbrowser_registration._twofa_cfg.ENABLE_2FA", False), \
            patch("core.registration_flow._submit_email_and_wait_next", return_value="otp"), \
            patch("core.registration_flow._click_continue_with_password_link", side_effect=click_password_link), \
            patch("core.registration_flow._fill_password_page_if_present", side_effect=fill_password), \
            patch("core.registration_flow._maybe_accept"), \
            patch("core.registration_flow._check_manual_stop"), \
            patch("core.registration_flow._complete_profile_page", return_value=True), \
            patch("core.registration_flow._fetch_chatgpt_session", return_value={"accessToken": "tok", "user": {}, "account": {}}), \
            patch("core.cloakbrowser_registration._wait_after_email_otp_submit", return_value="accepted"), \
            patch("core.cloakbrowser_registration.wait_for_otp", return_value="123456"), patch("core.cloakbrowser_registration.snapshot_verification_code", return_value=None), \
            patch("core.cloakbrowser_registration._clear_otp_inputs"), \
            patch("core.cloakbrowser_registration._type_otp"), \
            patch("core.cloakbrowser_registration._click_continue"), \
            patch("core.account_persistence.checkpoint_account_data", return_value=7), \
            patch("core.account_persistence.save_account_data", return_value=7), \
            patch("core.registration_flow.resolve_email_source", return_value="paymesh"), \
            patch("core.registration_flow.human_delay"), \
            patch("core.cloakbrowser_registration._cfg.CLOAK_KEEP_BROWSER_OPEN", True):
            result = cloakbrowser_registration.run_cloak_registration(
                email="user@example.com", name="Test", birthday="1990-01-01",
            )

        self.assertTrue(result["success"])
        self.assertEqual(call_order[0], ("click_password_link", driver))
        self.assertEqual(call_order[1], ("fill_password", driver, "user@example.com", 25))

    def test_cloak_password_step_is_forced_when_transition_reports_logged_in_on_otp_page(self):
        """A transient session token must not bypass signup password creation."""
        driver = Mock()
        opened = Mock(profile_id="cloak-test", raw={})
        call_order = []

        def click_password_link(current_driver):
            call_order.append(("click_password_link", current_driver))

        def fill_password(current_driver, email, timeout=25):
            call_order.append(("fill_password", current_driver, email, timeout))
            return "Secret123!"

        with ExitStack() as stack:
            stack.enter_context(patch("core.cloakbrowser_registration.build_cloak_driver", return_value=(driver, opened)))
            stack.enter_context(patch("core.cloakbrowser_registration._twofa_cfg.ENABLE_2FA", False))
            stack.enter_context(patch("core.registration_flow._submit_email_and_wait_next", return_value="logged_in"))
            stack.enter_context(patch("core.registration_flow._is_email_verification_page", return_value=True))
            stack.enter_context(patch("core.registration_flow._click_continue_with_password_link", side_effect=click_password_link))
            stack.enter_context(patch("core.registration_flow._fill_password_page_if_present", side_effect=fill_password))
            stack.enter_context(patch("core.registration_flow._maybe_accept"))
            stack.enter_context(patch("core.registration_flow._check_manual_stop"))
            stack.enter_context(patch("core.registration_flow._complete_profile_page", return_value=True))
            stack.enter_context(patch("core.registration_flow._fetch_chatgpt_session", return_value={"accessToken": "tok", "user": {}, "account": {}}))
            stack.enter_context(patch("core.cloakbrowser_registration._wait_after_email_otp_submit", return_value="accepted"))
            stack.enter_context(patch("core.cloakbrowser_registration.wait_for_otp", return_value="123456"))
            stack.enter_context(patch("core.cloakbrowser_registration.snapshot_verification_code", return_value=None))
            stack.enter_context(patch("core.cloakbrowser_registration._clear_otp_inputs"))
            stack.enter_context(patch("core.cloakbrowser_registration._type_otp"))
            stack.enter_context(patch("core.cloakbrowser_registration._click_continue"))
            stack.enter_context(patch("core.account_persistence.checkpoint_account_data", return_value=7))
            stack.enter_context(patch("core.account_persistence.save_account_data", return_value=7))
            stack.enter_context(patch("core.registration_flow.resolve_email_source", return_value="paymesh"))
            stack.enter_context(patch("core.registration_flow.human_delay"))
            stack.enter_context(patch("core.cloakbrowser_registration._cfg.CLOAK_KEEP_BROWSER_OPEN", True))
            result = cloakbrowser_registration.run_cloak_registration(
                email="user@example.com", name="Test", birthday="1990-01-01",
            )

        self.assertTrue(result["success"])
        self.assertEqual(call_order[0], ("click_password_link", driver))
        self.assertEqual(call_order[1], ("fill_password", driver, "user@example.com", 25))

    def test_cloak_deactivated_account_disables_email_pool_entry(self):
        driver = Mock()
        opened = Mock(profile_id="cloak-test", raw={})
        error = AccountUnusableError("账号已废（account_deactivated）", error_code="account_deactivated")

        with patch("core.cloakbrowser_registration.build_cloak_driver", return_value=(driver, opened)), \
            patch("core.registration_flow._safe_get"), \
            patch("core.registration_flow._submit_email_and_wait_next", side_effect=error), \
            patch("core.registration_flow._maybe_accept"), \
            patch("core.registration_flow._check_manual_stop"), \
            patch("core.registration_flow.human_delay"), \
            patch("core.cloakbrowser_registration._cfg.CLOAK_KEEP_BROWSER_OPEN", True), \
            patch("core.email_provider.release_email") as release_email:
            result = cloakbrowser_registration.run_cloak_registration(
                email="user@example.com", name="Test", birthday="1990-01-01",
            )

        self.assertFalse(result["success"])
        release_email.assert_called_once()
        self.assertEqual(release_email.call_args.kwargs["status"], "disabled")

    def test_cloak_twofa_failure_fails_closed_before_enrollment(self):
        driver = Mock()
        opened = SimpleNamespace(profile_id="cloak-test", raw={})

        with ExitStack() as stack:
            stack.enter_context(patch("core.cloakbrowser_registration.build_cloak_driver", return_value=(driver, opened)))
            stack.enter_context(patch("core.cloakbrowser_registration._twofa_cfg.ENABLE_2FA", True))
            stack.enter_context(patch("core.registration_flow._safe_get"))
            stack.enter_context(patch("core.registration_flow._maybe_accept"))
            stack.enter_context(patch("core.registration_flow._check_manual_stop"))
            stack.enter_context(patch("core.registration_flow._submit_email_and_wait_next", return_value="password"))
            stack.enter_context(patch("core.registration_flow._fill_password_page_if_present", return_value="Secret123!"))
            stack.enter_context(patch("core.registration_flow._complete_profile_page", return_value=True))
            stack.enter_context(patch(
                "core.registration_flow._fetch_chatgpt_session",
                return_value={"accessToken": "tok", "user": {}, "account": {}},
            ))
            stack.enter_context(patch("core.cloakbrowser_registration.wait_for_otp", return_value="123456"))
            stack.enter_context(patch("core.cloakbrowser_registration.snapshot_verification_code", return_value=None))
            stack.enter_context(patch("core.cloakbrowser_registration._clear_otp_inputs"))
            stack.enter_context(patch("core.cloakbrowser_registration._type_otp"))
            stack.enter_context(patch("core.cloakbrowser_registration._click_continue"))
            stack.enter_context(patch("core.cloakbrowser_registration._wait_after_email_otp_submit", return_value="accepted"))
            stack.enter_context(patch("core.account_persistence.checkpoint_account_data", return_value=7))
            lifecycle = _patch_owned_twofa_setup(
                stack,
                "core.cloakbrowser_registration",
                email="user@example.com",
                account_id=7,
                password="Secret123!",
                setup_side_effect=RuntimeError("re-auth retry exhausted"),
            )
            result = cloakbrowser_registration.run_cloak_registration(
                email="user@example.com", name="Test", birthday="1990-01-01",
            )

        self.assertFalse(result["success"])
        self.assertEqual(result["twofa_status"], "failed")
        self.assertIsNone(result["totp_secret"])
        self.assertIn("re-auth retry exhausted", result["twofa_error"])
        lifecycle["setup"].assert_called_once()
        lifecycle["release"].assert_called_once()
        lifecycle["finish"].assert_not_called()
        lifecycle["metadata"].assert_not_called()
        lifecycle["finalize"].assert_not_called()

    @patch("core.roxy_registration._twofa_cfg.ENABLE_2FA", False)
    @patch("core.registration_flow._fill_password_page_if_present", return_value="Secret123!")
    @patch("core.registration_flow._submit_email_and_wait_next", return_value="otp")
    @patch("core.roxy_registration._build_driver")
    @patch("core.roxy_registration.RoxyBrowserClient")
    @patch("core.roxy_registration.human_delay")
    @patch("core.registration_flow._maybe_accept")
    @patch("core.roxy_registration._center_browser_window")
    @patch("core.roxy_registration._check_manual_stop")
    @patch("core.account_persistence.save_account_data")
    @patch("core.roxy_registration.resolve_email_source", return_value="paymesh")
    @patch("core.account_persistence.checkpoint_account_data", return_value=7)
    @patch("core.registration_flow._fetch_chatgpt_session", return_value={"accessToken": "tok", "user": {}, "account": {}})
    @patch("core.registration_flow._complete_profile_page", return_value=True)
    @patch("core.roxy_registration._complete_email_otp", return_value="accepted")
    @patch("core.email_provider.wait_for_otp", return_value="123456")
    @patch("core.browser_page_actions._click_continue")
    @patch("core.browser_page_actions._type_otp")
    @patch("core.browser_page_actions._clear_otp_inputs")
    def test_password_step_always_called_even_when_next_state_is_otp(
        self, _clear, _type, _click, _wait_otp, _wait_after, _profile, _fetch, _checkpoint, _resolve,
        _save, _check_stop, _center, _maybe, _human, _client_cls, _build, _submit, fill_pwd,
    ):
        """Khi _submit_email_and_wait_next trả 'otp', run_roxy_registration vẫn phải gọi
        _fill_password_page_if_present để force password, không bỏ qua."""
        driver = Mock()
        _build.return_value = driver
        opened = Mock()
        opened.profile_id = "test"
        opened.debugger_address = "127.0.0.1:9999"
        opened.raw = {}
        client = Mock()
        client.open_profile.return_value = opened
        _client_cls.return_value = client

        roxy_registration.run_roxy_registration(
            email="user@example.com", name="Test", birthday="1990-01-01",
        )

        # Must always call _fill_password_page_if_present, even when next_state == "otp"
        fill_pwd.assert_called_once()
        self.assertEqual(fill_pwd.call_args.args[1], "user@example.com")
        self.assertEqual(_save.call_args.kwargs["extra"]["registration_driver"], "roxy")
        self.assertFalse(_save.call_args.kwargs["auto_plan_check"])

    @patch("core.registration_auto_pay153.enqueue_registration_auto_pay153")
    @patch("core.roxy_registration.db.release_twofa_change", return_value=True)
    @patch(
        "core.roxy_registration.db.claim_twofa_change",
        return_value={"account_id": 7, "created": False, "generation": "setup-generation"},
    )
    @patch(
        "core.roxy_registration.db.get_account",
        side_effect=[
            {
                "id": 7,
                "email": "user@example.com",
                "registration_password": "Secret123!",
                "twofa_generation": None,
                "credential_generation": "credential-generation",
            },
            {
                "id": 7,
                "email": "user@example.com",
                "registration_password": "Secret123!",
                "twofa_generation": "setup-generation",
                "credential_generation": "credential-generation",
            },
        ],
    )
    @patch(
        "core.browser_twofa_retry.run_twofa_retry",
        return_value={
            "ok": True,
            "status": "success",
            "email": "user@example.com",
            "account_id": 7,
            "totp_secret": "TOTPSECRET",
            "access_token": "tok",
        },
    )
    @patch(
        "core.twofa_setup.setup_2fa",
        side_effect=RuntimeError("re-auth 未进入 email-verification 页面: rate_limit_exceeded"),
    )
    @patch("core.roxy_registration._twofa_cfg.ENABLE_2FA", True)
    @patch("core.registration_flow._fill_password_page_if_present", return_value="Secret123!")
    @patch("core.registration_flow._submit_email_and_wait_next", return_value="otp")
    @patch("core.roxy_registration._build_driver")
    @patch("core.roxy_registration.RoxyBrowserClient")
    @patch("core.roxy_registration.human_delay")
    @patch("core.registration_flow._maybe_accept")
    @patch("core.roxy_registration._center_browser_window")
    @patch("core.roxy_registration._check_manual_stop")
    @patch("core.account_persistence.save_account_data")
    @patch("core.roxy_registration.resolve_email_source", return_value="paymesh")
    @patch("core.account_persistence.checkpoint_account_data", return_value=7)
    @patch("core.registration_flow._fetch_chatgpt_session", return_value={"accessToken": "tok", "user": {}, "account": {}})
    @patch("core.registration_flow._complete_profile_page", return_value=True)
    @patch("core.roxy_registration._complete_email_otp", return_value="accepted")
    @patch("core.email_provider.wait_for_otp", return_value="123456")
    @patch("core.browser_page_actions._click_continue")
    @patch("core.browser_page_actions._type_otp")
    @patch("core.browser_page_actions._clear_otp_inputs")
    def test_twofa_setup_failure_keeps_account_for_queue_retry(
        self, _clear, _type, _click, _wait_otp, _wait_after, _profile, _fetch, _checkpoint,
        _resolve, _save, _check_stop, _center, _maybe, _human, _client_cls, _build, _submit,
        fill_pwd, _setup_2fa, twofa_retry, get_account, claim_twofa, release_twofa,
        pay153_enqueue,
    ):
        """注册成功但 re-auth 连续失败（wrong OTP → rate_limit）时，
        任务内不再重启浏览器补做（S4 已删除）：账号保留 twofa=failed，
        由上层队列自动入队一次有界 2FA 补做。"""
        driver = Mock()
        _build.return_value = driver
        opened = Mock()
        opened.profile_id = "test"
        opened.debugger_address = "127.0.0.1:9999"
        opened.raw = {}
        client = Mock()
        client.open_profile.return_value = opened
        _client_cls.return_value = client

        result = roxy_registration.run_roxy_registration(
            email="user@example.com", name="Test", birthday="1990-01-01",
        )

        # 2FA 失败的 job 按失败返回（错误信息带"账号已保存"），但账号已 checkpoint。
        self.assertFalse(result["success"])
        self.assertIn("2FA 设置失败，账号已保存", result["error"])
        self.assertEqual(result["twofa_status"], "failed")
        self.assertIsNone(result["totp_secret"])
        # 任务内不重启浏览器；换 IP 补做交给队列层的自动 2FA 重试。
        twofa_retry.assert_not_called()
        claim_twofa.assert_called_once()
        release_twofa.assert_called_once()
        self.assertEqual(get_account.call_count, 2)
        # The setup owner remains the durable recovery boundary; the outer
        # registration service owns any bounded retry scheduling.
        pay153_enqueue.assert_not_called()

    @patch("core.registration_flow._click_continue_with_password_link", return_value=True)
    @patch("core.roxy_registration._twofa_cfg.ENABLE_2FA", False)
    @patch("core.registration_flow._fill_password_page_if_present", return_value="Secret123!")
    @patch("core.registration_flow._submit_email_and_wait_next", return_value="otp")
    @patch("core.roxy_registration._build_driver")
    @patch("core.roxy_registration.RoxyBrowserClient")
    @patch("core.roxy_registration.human_delay")
    @patch("core.registration_flow._maybe_accept")
    @patch("core.roxy_registration._center_browser_window")
    @patch("core.roxy_registration._check_manual_stop")
    @patch("core.account_persistence.save_account_data")
    @patch("core.roxy_registration.resolve_email_source", return_value="paymesh")
    @patch("core.account_persistence.checkpoint_account_data", return_value=7)
    @patch("core.registration_flow._fetch_chatgpt_session", return_value={"accessToken": "tok", "user": {}, "account": {}})
    @patch("core.registration_flow._complete_profile_page", return_value=True)
    @patch("core.roxy_registration._complete_email_otp", return_value="accepted")
    @patch("core.email_provider.wait_for_otp", return_value="123456")
    @patch("core.browser_page_actions._click_continue")
    @patch("core.browser_page_actions._type_otp")
    @patch("core.browser_page_actions._clear_otp_inputs")
    def test_force_password_clicks_continue_with_password_before_otp(
        self, _clear, _type, _click, _wait_otp, _wait_after, _profile, _fetch, _checkpoint, _resolve,
        _save, _check_stop, _center, _maybe, _human, _client_cls, _build, _submit,
        fill_pwd, click_pwd_link,
    ):
        """Khi vào otp state, phải click 'Continue with password' trước khi fill password."""
        driver = Mock()
        _build.return_value = driver
        opened = Mock()
        opened.profile_id = "test"
        opened.debugger_address = "127.0.0.1:9999"
        opened.raw = {}
        client = Mock()
        client.open_profile.return_value = opened
        _client_cls.return_value = client

        roxy_registration.run_roxy_registration(
            email="user@example.com", name="Test", birthday="1990-01-01",
        )

        # Must call click-continue-with-password before fill_password
        click_pwd_link.assert_called_once_with(driver)

    @patch("core.roxy_registration._cfg.ROXY_KEEP_BROWSER_OPEN", False)
    @patch("core.registration_flow._fill_password_page_if_present", return_value="Secret123!")
    @patch("core.registration_flow._submit_email_and_wait_next", return_value="password")
    @patch("core.roxy_registration._build_driver")
    @patch("core.roxy_registration.RoxyBrowserClient")
    @patch("core.roxy_registration.human_delay")
    @patch("core.registration_flow._maybe_accept")
    @patch("core.roxy_registration._center_browser_window")
    @patch("core.roxy_registration._check_manual_stop")
    @patch("core.roxy_registration._complete_email_otp", side_effect=RuntimeError("otp timeout"))
    def test_otp_failure_after_password_submission_does_not_reuse_email(
        self, _complete_otp, _check_stop, _center, _maybe, _human, _client_cls, _build, _submit, _fill_pwd,
    ):
        driver = Mock()
        _build.return_value = driver
        opened = Mock()
        opened.profile_id = "test"
        opened.debugger_address = "127.0.0.1:9999"
        opened.raw = {}
        client = Mock()
        client.open_profile.return_value = opened
        _client_cls.return_value = client

        with patch("core.email_provider.release_email") as release_email:
            result = roxy_registration.run_roxy_registration(
                email="user@example.com", name="Test", birthday="1990-01-01",
            )

        self.assertFalse(result["success"])
        release_email.assert_called_once()
        self.assertEqual(release_email.call_args.kwargs["status"], "failed")

    @patch("core.roxy_registration._cfg.ROXY_KEEP_BROWSER_OPEN", False)
    @patch(
        "core.registration_flow._submit_email_and_wait_next",
        side_effect=RuntimeError("邮箱提交后进入登录密码页，按已注册/不可用邮箱处理并停用: url=https://auth.openai.com/log-in/password"),
    )
    @patch("core.roxy_registration._build_driver")
    @patch("core.roxy_registration.RoxyBrowserClient")
    @patch("core.roxy_registration.human_delay")
    @patch("core.registration_flow._maybe_accept")
    @patch("core.roxy_registration._center_browser_window")
    @patch("core.roxy_registration._check_manual_stop")
    def test_login_password_failure_does_not_reuse_email(
        self, _check_stop, _center, _maybe, _human, _client_cls, _build, _submit,
    ):
        driver = Mock()
        _build.return_value = driver
        opened = Mock()
        opened.profile_id = "test"
        opened.debugger_address = "127.0.0.1:9999"
        opened.raw = {}
        client = Mock()
        client.open_profile.return_value = opened
        _client_cls.return_value = client

        with patch("core.email_provider.release_email") as release_email:
            result = roxy_registration.run_roxy_registration(
                email="user@example.com", name="Test", birthday="1990-01-01",
            )

        self.assertFalse(result["success"])
        self.assertEqual(
            result["error"].split(": ", 1)[1].split(": url=", 1)[0],
            "邮箱提交后进入登录密码页，按已注册/不可用邮箱处理并停用",
        )
        release_email.assert_called_once()
        self.assertEqual(release_email.call_args.kwargs["status"], "failed")

    def test_fill_password_page_raises_on_login_password_page(self):
        """登录密码页在共享 _fill_password_page_if_present 内必须立刻失败。"""
        driver = Mock()
        with patch("core.registration_flow._is_email_verification_page", return_value=False), \
            patch("core.registration_flow._has_access_token", return_value=False), \
            patch("core.registration_flow._is_login_password_page", return_value=True), \
            patch("core.registration_flow._is_signup_password_page", return_value=False), \
            self.assertRaisesRegex(RuntimeError, "已注册/不可用邮箱"):
            registration_flow._fill_password_page_if_present(driver, "user@example.com", timeout=0.5)

    @patch("core.roxy_registration._cfg.ROXY_KEEP_BROWSER_OPEN", False)
    @patch(
        "core.registration_flow._fill_password_page_if_present",
        side_effect=RuntimeError("邮箱提交后进入登录密码页，按已注册/不可用邮箱处理并停用: url=https://auth.openai.com/log-in/password"),
    )
    @patch("core.registration_flow._click_continue_with_password_link", return_value=True)
    @patch("core.registration_flow._submit_email_and_wait_next", return_value="otp")
    @patch("core.roxy_registration._build_driver")
    @patch("core.roxy_registration.RoxyBrowserClient")
    @patch("core.roxy_registration.human_delay")
    @patch("core.registration_flow._maybe_accept")
    @patch("core.roxy_registration._center_browser_window")
    @patch("core.roxy_registration._check_manual_stop")
    def test_otp_path_login_password_failure_releases_email_failed(
        self, _check_stop, _center, _maybe, _human, _client_cls, _build, _submit, _click_link, _fill_pwd,
    ):
        """next_state=otp 后停在登录密码页：不得再进入 OTP 重发循环，必须按已注册邮箱停用。"""
        driver = Mock()
        _build.return_value = driver
        opened = Mock()
        opened.profile_id = "test"
        opened.debugger_address = "127.0.0.1:9999"
        opened.raw = {}
        client = Mock()
        client.open_profile.return_value = opened
        _client_cls.return_value = client

        with patch("core.email_provider.release_email") as release_email:
            result = roxy_registration.run_roxy_registration(
                email="user@example.com", name="Test", birthday="1990-01-01",
            )

        self.assertFalse(result["success"])
        self.assertIn(
            "邮箱提交后进入登录密码页，按已注册/不可用邮箱处理并停用",
            result["error"],
        )
        release_email.assert_called_once()
        self.assertEqual(release_email.call_args.kwargs["status"], "failed")
    def test_twofa_failure_returns_persisted_partial_account(self):
        driver = Mock()
        opened = Mock(profile_id="test", debugger_address="127.0.0.1:9999", raw={})
        client = Mock()
        client.open_profile.return_value = opened
        with ExitStack() as stack:
            stack.enter_context(patch("core.roxy_registration._twofa_cfg.ENABLE_2FA", True))
            stack.enter_context(patch("core.registration_flow._fill_password_page_if_present", return_value="Secret123!"))
            stack.enter_context(patch("core.registration_flow._submit_email_and_wait_next", return_value="otp"))
            stack.enter_context(patch("core.roxy_registration._build_driver", return_value=driver))
            stack.enter_context(patch("core.roxy_registration.RoxyBrowserClient", return_value=client))
            stack.enter_context(patch("core.roxy_registration.human_delay"))
            stack.enter_context(patch("core.registration_flow._maybe_accept"))
            stack.enter_context(patch("core.roxy_registration._center_browser_window"))
            stack.enter_context(patch("core.roxy_registration._check_manual_stop"))
            checkpoint = stack.enter_context(patch("core.account_persistence.checkpoint_account_data", return_value=41))
            stack.enter_context(patch("core.roxy_registration.resolve_email_source", return_value="paymesh"))
            stack.enter_context(patch("core.registration_flow._fetch_chatgpt_session", return_value={"accessToken": "tok", "user": {}, "account": {}}))
            stack.enter_context(patch("core.registration_flow._complete_profile_page", return_value=True))
            stack.enter_context(patch("core.roxy_registration._complete_email_otp", return_value="accepted"))
            stack.enter_context(patch("core.email_provider.wait_for_otp", return_value="123456"))
            stack.enter_context(patch("core.browser_page_actions._click_continue"))
            stack.enter_context(patch("core.browser_page_actions._type_otp"))
            stack.enter_context(patch("core.browser_page_actions._clear_otp_inputs"))
            lifecycle = _patch_owned_twofa_setup(
                stack, "core.roxy_registration", email="user@example.com", account_id=41,
                password="Secret123!", setup_side_effect=RuntimeError("script timeout"),
            )
            result = roxy_registration.run_roxy_registration(
                email="user@example.com", name="Test", birthday="1990-01-01",
            )

        self.assertFalse(result["success"])
        self.assertEqual(result["account_id"], 41)
        self.assertEqual(result["twofa_status"], "failed")
        self.assertIn("script timeout", result["twofa_error"])
        self.assertEqual(checkpoint.call_count, 2)
        self.assertEqual(checkpoint.call_args_list[0].kwargs["access_token"], "")
        self.assertEqual(checkpoint.call_args_list[1].kwargs["access_token"], "tok")
        lifecycle["setup"].assert_called_once()
        lifecycle["release"].assert_called_once()
        lifecycle["finish"].assert_not_called()


if __name__ == "__main__":
    unittest.main()

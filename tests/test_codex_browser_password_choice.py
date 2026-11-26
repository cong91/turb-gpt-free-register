"""Offline tests for password choice and factor transitions in Codex browser login."""
import unittest
from contextlib import ExitStack, contextmanager
from unittest.mock import Mock, patch

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from core import browser_credential_login as local
from core import browser_use_codex_oauth as cloud
from core import roxy_codex_oauth as roxy
from core.browser_login_password_choice import LoginPasswordChoiceError
from core.codex_login_credentials import CodexLoginCredentials


class CodexBrowserPasswordChoiceTests(unittest.TestCase):
    def setUp(self):
        self.credentials = CodexLoginCredentials("user@example.com", "dummy-password", "JBSWY3DPEHPK3PXP")
        self.auth_url = "https://auth.openai.com/oauth/authorize"
        self.page = Mock()

    @contextmanager
    def explicit_login(self, adapter, initial, following, *, choice=True):
        with ExitStack() as stack:
            if adapter is local:
                stack.enter_context(patch.object(local, "_open_and_submit_email", return_value=initial))
                stack.enter_context(patch.object(local, "_wait_for_login_state", side_effect=following))
                choose = stack.enter_context(patch.object(local, "choose_login_password", create=True))
                fill = stack.enter_context(patch.object(local, "_submit_password"))
                otp = stack.enter_context(patch.object(local, "_submit_email_otp"))
                stack.enter_context(patch.object(local, "_submit_totp_code"))
                login = local.login_with_credentials
            else:
                for name in ("_wait_auth_page_ready", "_bu_delay", "_maybe_accept_cookies", "_fill_email_for_codex"):
                    stack.enter_context(patch.object(cloud, name))
                stack.enter_context(patch.object(cloud, "_classify_credential_login_state", return_value=initial))
                stack.enter_context(patch.object(cloud, "_wait_for_credential_login_state", side_effect=following))
                choose = stack.enter_context(patch.object(cloud, "choose_playwright_login_password", create=True))
                fill = stack.enter_context(patch.object(cloud, "_fill_first_any_frame", return_value=True))
                otp = stack.enter_context(patch.object(cloud, "_submit_credential_email_otp"))
                stack.enter_context(patch.object(cloud, "_click_first_any_frame", return_value=True))
                login = cloud._login_with_credentials
            if isinstance(choice, Exception):
                choose.side_effect = choice
            else:
                choose.return_value = choice
            stack.enter_context(patch.object(adapter, "generate_totp_code", return_value="654321"))
            yield login, choose, fill, otp

    def test_explicit_initial_code_prefers_password_without_an_otp_provider(self):
        for adapter in (local, cloud):
            email_entry = "email_submitted" if adapter is local else "unknown"
            cases = (("email_otp", ["accepted"]), (email_entry, ["email_otp", "accepted"]))
            for initial, following in cases:
                with self.subTest(adapter=adapter.__name__, initial=initial), self.explicit_login(
                    adapter, initial, following
                ) as (login, choose, fill, otp):
                    login(self.page, self.credentials, self.auth_url)
                    choose.assert_called_once_with(self.page)
                    fill.assert_called_once()
                    self.assertIn(self.credentials.password, fill.call_args.args)
                    otp.assert_not_called()

    def test_explicit_post_password_otp_uses_only_the_authorized_provider(self):
        for adapter in (local, cloud):
            provider = Mock(return_value="123456")
            with self.subTest(adapter=adapter.__name__), self.explicit_login(
                adapter, "email_otp", ["email_otp", "accepted"]
            ) as (login, choose, fill, otp):
                login(self.page, self.credentials, self.auth_url, otp_provider=provider)
                choose.assert_called_once_with(self.page)
                fill.assert_called_once()
                provider.assert_called_once()
                provider.acknowledge.assert_called_once_with("123456")
                otp.assert_called_once_with(self.page, "123456")

    def test_explicit_mfa_does_not_choose_password(self):
        for adapter in (local, cloud):
            provider = Mock()
            with self.subTest(adapter=adapter.__name__), self.explicit_login(
                adapter, "totp", ["accepted"]
            ) as (login, choose, _, otp):
                login(self.page, self.credentials, self.auth_url, otp_provider=provider)
                choose.assert_not_called()
                otp.assert_not_called()
                provider.assert_not_called()

    def test_cloud_generic_code_can_offer_password_but_explicit_mfa_cannot(self):
        for action, expected in ((False, "ambiguous_code"), (True, "totp")):
            with patch.object(cloud, "_quick_auth_state", return_value={"url": "https://auth.openai.com/log-in"}), patch.object(
                cloud, "_body_snippet", return_value="Enter your code"
            ), patch.object(cloud, "_looks_mfa_challenge_page", return_value=action), patch.object(
                cloud, "_visible_locator_any_frame", side_effect=[None, Mock()]
            ):
                self.assertEqual(cloud._classify_credential_login_state(self.page), expected)
        with self.explicit_login(cloud, "ambiguous_code", ["accepted"]) as (login, choose, fill, otp):
            login(self.page, self.credentials, self.auth_url)
            choose.assert_called_once_with(self.page)
            fill.assert_called_once()
            self.assertIn(self.credentials.password, fill.call_args.args)
            otp.assert_not_called()

    def test_cloud_verify_email_is_an_explicit_email_challenge(self):
        for path, explicit_mfa, expected in (
            ("/verify-email/?flow=fixture", False, "email_otp"),
            ("/verify-email/?flow=fixture", True, "totp"),
            ("/log-in?next=/verify-email", False, "ambiguous_code"),
        ):
            with self.subTest(path=path, explicit_mfa=explicit_mfa), patch.object(
                cloud, "_quick_auth_state", return_value={"url": f"https://auth.openai.com{path}"}
            ), patch.object(cloud, "_body_snippet", return_value="Enter your code"), patch.object(
                cloud, "_looks_mfa_challenge_page", return_value=explicit_mfa
            ), patch.object(cloud, "_visible_locator_any_frame", side_effect=[None, Mock()]):
                self.assertEqual(cloud._classify_credential_login_state(self.page), expected)

    def test_cloud_credential_wait_continues_through_ambiguous_code(self):
        with patch.object(
            cloud, "_classify_credential_login_state", side_effect=["ambiguous_code", "ambiguous_code", "accepted"]
        ) as classify, patch.object(cloud.time, "sleep"):
            state = cloud._wait_for_credential_login_state(
                self.page, timeout=10, ignored_states={"totp", "ambiguous_code"}
            )
        self.assertEqual(state, "accepted")
        self.assertEqual(classify.call_count, 3)

    def test_cloud_totp_wait_ignores_ambiguous_code_and_resubmits_only_after_rejection(self):
        self.assertEqual(
            cloud._credential_login_error("ambiguous_code").args[0],
            "Codex credential login did not reach the OAuth flow: state=ambiguous_code",
        )
        for outcomes, expected_codes, expected_ignored, succeeds in (
            (["accepted"], ["654321"], {"totp", "ambiguous_code"}, True),
            (["totp_invalid", "accepted"], ["654321", "654322"], {"totp", "ambiguous_code"}, True),
            (["ambiguous_code"], ["654321"], {"totp", "ambiguous_code"}, False),
        ):
            with self.subTest(outcomes=outcomes), ExitStack() as stack:
                for name in ("_wait_auth_page_ready", "_bu_delay", "_maybe_accept_cookies"):
                    stack.enter_context(patch.object(cloud, name))
                stack.enter_context(patch.object(cloud.time, "sleep"))
                stack.enter_context(patch.object(cloud, "_classify_credential_login_state", return_value="totp"))
                waits = stack.enter_context(patch.object(
                    cloud, "_wait_for_credential_login_state", side_effect=outcomes,
                ))
                generate = stack.enter_context(patch.object(
                    cloud, "generate_totp_code", side_effect=["654321", "654322"],
                ))
                fill = stack.enter_context(patch.object(cloud, "_fill_first_any_frame", return_value=True))
                submit = stack.enter_context(patch.object(cloud, "_click_first_any_frame", return_value=True))
                choose = stack.enter_context(patch.object(cloud, "choose_playwright_login_password"))
                provider = Mock()
                if not succeeds:
                    stack.enter_context(self.assertRaisesRegex(RuntimeError, "ambiguous_code"))
                cloud._login_with_credentials(self.page, self.credentials, self.auth_url, otp_provider=provider)
            self.assertEqual([result.args[2] for result in fill.call_args_list], expected_codes)
            self.assertEqual(submit.call_count, len(expected_codes))
            self.assertEqual(generate.call_count, len(expected_codes))
            self.assertTrue(all(result.kwargs["ignored_states"] == expected_ignored for result in waits.call_args_list))
            choose.assert_not_called()
            provider.assert_not_called()

    def test_local_generic_code_can_offer_password_but_cannot_authorize_mailbox_polling(self):
        self.page.execute_script.return_value = {
            "url": "https://auth.openai.com/log-in",
            "body": "Enter your code",
            "inputs": [{"type": "text", "autocomplete": "one-time-code"}],
        }
        state = local.classify_login_state(self.page)
        self.assertEqual(state, "ambiguous_code")
        for chosen in (True, False):
            provider = Mock()
            with self.subTest(chosen=chosen), self.explicit_login(local, state, ["accepted"], choice=chosen) as (
                login, choose, fill, otp,
            ):
                if chosen:
                    login(self.page, self.credentials, self.auth_url, otp_provider=provider)
                    fill.assert_called_once()
                else:
                    with self.assertRaisesRegex(RuntimeError, "ambiguous_code"):
                        login(self.page, self.credentials, self.auth_url, otp_provider=provider)
                    fill.assert_not_called()
                choose.assert_called_once_with(self.page)
                otp.assert_not_called()
                provider.assert_not_called()

    def test_failed_explicit_choice_does_not_submit_or_request_a_code(self):
        provider = Mock()
        for adapter in (local, cloud):
            choice_error = LoginPasswordChoiceError("Password switch failed")
            with self.subTest(adapter=adapter.__name__), self.explicit_login(
                adapter, "email_otp", [], choice=choice_error
            ) as (login, choose, fill, otp):
                with self.assertRaises(LoginPasswordChoiceError):
                    login(self.page, self.credentials, self.auth_url, otp_provider=provider)
                choose.assert_called_once_with(self.page)
                fill.assert_not_called()
                otp.assert_not_called()
                provider.assert_not_called()

    @contextmanager
    def legacy_login(self, adapter, *, choice):
        self.page.url = self.page.current_url = "https://auth.openai.com/email-verification"
        with ExitStack() as stack:
            if adapter is roxy:
                names = ("human_delay", "_maybe_accept", "_type_email_address", "choose_login_password")
                fill = stack.enter_context(patch.object(roxy, "_human_type_text"))
                submit = stack.enter_context(patch.object(roxy, "_human_click"))
                stack.enter_context(patch.object(roxy, "_is_mfa_challenge_page", return_value=False))
                stack.enter_context(patch.object(roxy, "_is_email_verification_page", side_effect=lambda _: "email-verification" in self.page.current_url))
                self.page.find_elements.return_value = []
                stack.enter_context(patch.object(roxy, "classify_login_state", side_effect=lambda page:
                    "accepted" if page.current_url.endswith("/consent") else "email_otp"))
                field, form, button = Mock(), Mock(), Mock()
                self.page.execute_script.side_effect = lambda *_: {
                    "ok": True, "input": field, "form": form, "button": button,
                }
                submit.side_effect = lambda *args, **kwargs: (
                    setattr(self.page, "url", "https://auth.openai.com/consent"),
                    setattr(self.page, "current_url", "https://auth.openai.com/consent"),
                )
            else:
                names = ("_bu_delay", "_maybe_accept_cookies", "_fill_email_for_codex", "choose_playwright_login_password")
                stack.enter_context(patch.object(cloud, "_wait_auth_page_ready"))
                frame = Mock()
                frame.url = self.page.url
                self.page.main_frame = frame
                field, form, button = Mock(), Mock(), Mock()
                field.is_visible.return_value = field.is_enabled.return_value = True
                field.evaluate.side_effect = lambda _script, matched=None, form=form: matched is None or matched is form
                field.evaluate_handle.return_value.as_element.return_value = form
                button.is_visible.return_value = button.is_enabled.return_value = True
                button.evaluate.return_value = True
                frame.query_selector_all.side_effect = lambda selector, field=field: [field] if selector == cloud._LOGIN_PASSWORD_INPUT else []
                form.query_selector_all.return_value = [button]
                form.query_selector.return_value = None
                stack.enter_context(patch.object(cloud, "_quick_auth_state", side_effect=lambda page: {"url": page.url}))
                stack.enter_context(patch.object(cloud, "_body_snippet", return_value=""))
                stack.enter_context(patch.object(cloud, "_fill_first_any_frame", return_value=True))
                fill = field.fill
                submit = stack.enter_context(patch.object(cloud, "_click_first_any_frame", return_value=True))
                button.click.side_effect = lambda **_: (
                    setattr(self.page, "url", "https://auth.openai.com/consent"),
                    setattr(self.page, "current_url", "https://auth.openai.com/consent"),
                )
                stack.enter_context(patch.object(cloud, "_visible_locator_any_frame", return_value=None))
                stack.enter_context(patch.object(cloud, "_looks_next_step_after_login", side_effect=lambda _: self.page.url.endswith("/consent")))
                stack.enter_context(patch.object(cloud, "_looks_mfa_challenge_page", return_value=False))
                stack.enter_context(patch.object(cloud, "_looks_email_otp_page", side_effect=lambda _: "email-verification" in self.page.url))
            for name in names[:2]:
                stack.enter_context(patch.object(adapter, name))
            enter_email = stack.enter_context(patch.object(adapter, names[2], side_effect=RuntimeError("No email input")))
            choose = stack.enter_context(patch.object(adapter, names[3], side_effect=choice, create=True))
            stack.enter_context(patch.object(adapter, "_account_password_for_email", return_value=self.credentials.password))
            stack.enter_context(patch.object(adapter.time, "sleep"))
            poll = stack.enter_context(patch.object(adapter, "_wait_for_fresh_email_otp"))

            def advance(*args, **kwargs):
                self.page.url = self.page.current_url = "https://auth.openai.com/consent"
                return True

            submit.side_effect = advance
            yield choose, fill, enter_email, poll

    def test_legacy_initial_code_uses_inline_or_navigated_password_form(self):
        for adapter in (roxy, cloud):
            for navigated in (False, True):
                def choose_password(_, *, navigate=navigated, adapter=adapter):
                    if navigate:
                        self.page.url = self.page.current_url = "https://auth.openai.com/log-in/password"
                        if adapter is cloud:
                            self.page.main_frame.url = self.page.url
                    return True

                with self.subTest(adapter=adapter.__name__, navigated=navigated), self.legacy_login(
                    adapter, choice=choose_password
                ) as (choose, fill, enter_email, poll):
                    adapter._fill_email_and_otp(self.page, self.credentials.email, None, self.auth_url)
                    choose.assert_called_once_with(self.page)
                    fill.assert_called_once()
                    self.assertIn(self.credentials.password, fill.call_args.args)
                    enter_email.assert_not_called()
                    poll.assert_not_called()

    def test_cloud_legacy_password_uses_the_matched_main_form_after_switch(self):
        for has_submit in (True, False):
            with self.subTest(has_submit=has_submit), self.legacy_login(cloud, choice=[True]) as (choose, _, _, _):
                frame = self.page.main_frame
                frame.url = "https://auth.openai.com/email-verification"
                field, form, button = Mock(), Mock(), Mock()
                field.is_visible.return_value = field.is_enabled.return_value = True
                field.evaluate.side_effect = lambda _script, matched=None, form=form: matched is None or matched is form
                field.evaluate_handle.return_value.as_element.return_value = form
                button.is_visible.return_value = button.is_enabled.return_value = True
                button.evaluate.return_value = True
                frame.query_selector_all.side_effect = lambda selector, field=field: [field] if selector == cloud._LOGIN_PASSWORD_INPUT else []
                form.query_selector_all.return_value = [button]
                form.query_selector.return_value = None
                child = Mock()
                self.page.frames = [frame, child]
                self.page.url = frame.url
                if has_submit:
                    button.click.side_effect = lambda **_: setattr(self.page, "url", "https://auth.openai.com/consent")
                    self.assertEqual(cloud._fill_login_password_if_present(self.page, self.credentials.email), "next_step")
                    button.click.assert_called_once()
                else:
                    form.query_selector_all.side_effect = PlaywrightTimeoutError(self.credentials.password)
                    with self.assertRaisesRegex(RuntimeError, "password") as raised:
                        cloud._fill_login_password_if_present(self.page, self.credentials.email)
                    self.assertNotIn(self.credentials.password, str(raised.exception))
                    button.click.assert_not_called()
                    field.fill.assert_not_called()
                choose.assert_called_once_with(self.page)
                if has_submit:
                    self.assertEqual(field.fill.call_args.args, (self.credentials.password,))
                    field.fill.assert_called_once()
                form.query_selector_all.assert_called()
                child.locator.assert_not_called()
                self.page.keyboard.press.assert_not_called()

    def test_cloud_legacy_password_does_not_use_a_frame_when_main_has_no_field(self):
        with self.legacy_login(cloud, choice=[True]) as (choose, any_frame_fill, _, _):
            frame, child = Mock(), Mock()
            frame.query_selector.return_value = None
            self.page.main_frame = frame
            self.page.frames = [frame, child]
            with self.assertRaises(LoginPasswordChoiceError):
                cloud._fill_login_password_if_present(self.page, self.credentials.email)
            choose.assert_called_once_with(self.page)
            child.locator.assert_not_called()
            any_frame_fill.assert_not_called()
            self.page.keyboard.press.assert_not_called()

    def test_roxy_legacy_password_fills_once_then_reprobes_the_same_form(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled), self.legacy_login(roxy, choice=[True]) as (_, fill, _, _):
                form, field, button = Mock(), Mock(), Mock()
                probe_calls = []

                def probe(
                    _script, *args, probe_calls=probe_calls, form=form, field=field,
                    button=button, enabled=enabled,
                ):
                    probe_calls.append(args)
                    if not any(arg is form for arg in args):
                        return {"ok": True, "input": field, "form": form, "button": None}
                    self.assertEqual(self.page.current_url, "https://auth.openai.com/email-verification")
                    return {"ok": True, "input": field, "button": button if enabled else None}

                self.page.execute_script.side_effect = probe
                trusted_url = self.page.current_url

                def advance(*args, **kwargs):
                    self.page.url = self.page.current_url = "https://auth.openai.com/consent"

                clock = [0.0]
                with patch.object(roxy.time, "monotonic", side_effect=lambda clock=clock: clock[0]), patch.object(
                    roxy.time, "sleep", side_effect=lambda delay, clock=clock: clock.__setitem__(0, clock[0] + delay)
                ), patch.object(roxy, "_human_click", side_effect=advance) as submit:
                    if enabled:
                        self.assertEqual(roxy._fill_login_password_if_present(self.page, self.credentials.email), "next_step")
                        submit.assert_called_once_with(self.page, button, label="codex_password_submit")
                    else:
                        with self.assertRaisesRegex(RuntimeError, "password"):
                            roxy._fill_login_password_if_present(self.page, self.credentials.email)
                        submit.assert_not_called()
                fill.assert_called_once_with(self.page, field, self.credentials.password, clear=True)
                probes_with_form = [args for args in probe_calls if args and args[0] is form]
                self.assertGreaterEqual(len(probes_with_form), 1 if enabled else 2)
                self.assertEqual(probe_calls[0][0], trusted_url)
                self.assertEqual(probes_with_form[0][1], "https://auth.openai.com/email-verification")

    def test_roxy_legacy_password_prepare_hands_off_only_a_verified_loopback_callback(self):
        callback = "http://localhost:1455/auth/callback?code=offline&state=already-validated"
        for extracted in (callback, "", "https://attacker.invalid/auth/callback?code=fixture"):
            with self.subTest(extracted=extracted), self.legacy_login(roxy, choice=False) as (
                _, fill, enter_email, _
            ):
                self.page.current_url = "chrome-error://chromewebdata/"
                self.page.execute_script.reset_mock()
                with patch.object(roxy, "_extract_callback_url_from_page", return_value=extracted), patch.object(
                    roxy, "is_trusted_login_url", return_value=False
                ), patch.object(roxy, "_type_email_address") as type_email:
                    if extracted == callback:
                        self.assertFalse(roxy._prepare_legacy_login(self.page, self.credentials.email, 3))
                    else:
                        with self.assertRaisesRegex(RuntimeError, "trusted page"):
                            roxy._prepare_legacy_login(self.page, self.credentials.email, 3)
                    fill.assert_not_called()
                    enter_email.assert_not_called()
                    type_email.assert_not_called()
                    self.page.execute_script.assert_not_called()

    def test_legacy_restart_stops_polling_after_failed_or_successful_switch(self):
        for adapter in (roxy, cloud):
            choice_error = LoginPasswordChoiceError("Password switch failed")
            for switched in (choice_error, True):
                with self.subTest(adapter=adapter.__name__, switched=switched), self.legacy_login(
                    adapter, choice=[False, switched]
                ) as (choose, fill, enter_email, poll):
                    poll.side_effect = [RuntimeError("No fresh code"), AssertionError("Must not poll again")]
                    login = adapter._fill_email_and_otp
                    if isinstance(switched, Exception):
                        with self.assertRaisesRegex(type(switched), "Password switch failed"):
                            login(self.page, self.credentials.email, Mock(), self.auth_url)
                        fill.assert_not_called()
                    else:
                        login(self.page, self.credentials.email, Mock(), self.auth_url)
                        fill.assert_called_once()
                    self.assertEqual(choose.call_count, 2)
                    enter_email.assert_not_called()
                    poll.assert_called_once()

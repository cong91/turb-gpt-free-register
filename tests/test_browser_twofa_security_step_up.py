"""Safety regressions for the extracted browser security step-up boundary."""
from __future__ import annotations

import unittest
from unittest.mock import Mock, call, patch

from core import browser_twofa_security_cleanup as cleanup
from core import browser_twofa_security_logout as logout_ui
from core import browser_twofa_security_passkeys as passkey_ui
from core import browser_twofa_security_step_up as step_up


class BrowserTwofaSecurityStepUpTests(unittest.TestCase):
    def setUp(self):
        self.driver = Mock(current_url="https://chatgpt.com/settings/security?view=passkeys")
        self.driver.current_window_handle = "fixture-window"
        self.driver.page = None
        self.driver.execute_script.return_value = True
        self.origin = step_up.ActionOrigin(
            token="fixture-origin", action="passkey", window_handle="fixture-window",
            url=self.driver.current_url, page=None,
        )
        self.password_input = Mock()
        self.password_submit = Mock()
        self.otp_input = Mock()
        self.otp_submit = Mock()
        self.confirm = Mock(spec=["click"])
        self.password_state = {
            "origin_valid": True,
            "password_input": self.password_input,
            "password_value": "",
            "otp_visible": False,
            "submit_is_native": True,
            "submit_control": self.password_submit,
        }
        self.otp_state = {
            "origin_valid": True,
            "password_input": None,
            "otp_visible": True,
            "otp_inputs": [self.otp_input],
            "otp_values": [""],
            "submit_is_native": True,
            "submit_control": self.otp_submit,
        }
        self.confirmation_state = {
            "origin_valid": True,
            "confirm_distinct": True,
            "password_input": None,
            "otp_visible": False,
            "confirm_control": self.confirm,
        }

    def _confirm(self, checkpoint, *, totp_secret="JBSWY3DPEHPK3PXP"):
        return step_up.confirm_current_action(
            self.driver,
            password="fixture-password",
            totp_secret=totp_secret,
            action="passkey",
            checkpoint=checkpoint,
            origin_token=self.origin,
        )

    def _cleanup_fixture(self, action):
        driver = Mock(current_url="https://chatgpt.com/")
        driver.current_window_handle = "fixture-window"
        driver.page = None
        driver.get.side_effect = lambda url: setattr(driver, "current_url", url)
        driver.execute_script.return_value = True
        control = Mock(spec=["click"])
        if action == "passkey":
            passkeys = {
                "loaded": True, "loading": False, "error": False, "ambiguous": False,
                "rows": [{"key": "fixture"}], "delete_key": "fixture",
                "target_label": "Fixture Key", "delete_control": control,
            }
        else:
            passkeys = {
                "loaded": True, "loading": False, "error": False, "ambiguous": False,
                "rows": [], "empty": True,
            }
        sessions = {
            "loaded": True, "loading": False, "error": False,
            "logout_control": control,
        }
        return driver, control, passkeys, sessions

    def _assert_action_capture(self, action, driver, control, capture):
        if action == "passkey":
            capture.assert_called_once_with(
                driver, control, action="passkey", target_label="Fixture Key",
            )
        else:
            capture.assert_called_once_with(driver, control, action="logout")

    def _assert_initial_verification(self, action, driver, control, verify):
        origin = verify.call_args.args[1]
        self.assertIsInstance(origin, step_up.ActionOrigin)
        self.assertEqual(origin.action, action)
        self.assertEqual(origin.window_handle, "fixture-window")
        self.assertEqual(origin.url, driver.current_url)
        self.assertIsNone(origin.page)
        verify.assert_called_once_with(driver, origin, control)
        return origin

    def _assert_selection_verified(self, action, driver, control, capture, verify):
        if action == "passkey":
            capture.assert_called_once_with(
                driver, control, key="fixture", label="Fixture Key", keys={"fixture"},
            )
            selection = verify.call_args.args[1]
            self.assertIsInstance(selection, passkey_ui.selection_ui.Selection)
            verify.assert_called_once_with(driver, selection, control, menu=False)
        else:
            capture.assert_not_called()
            verify.assert_not_called()

    def test_credential_challenge_stops_before_checkpoint_or_entry(self):
        for challenge, state in (("password", self.password_state), ("otp", self.otp_state)):
            with self.subTest(challenge=challenge):
                checkpoint = Mock()
                with (
                    patch.object(step_up, "_inspect_step_up", return_value=state),
                    patch.object(step_up, "generate_totp_code", create=True) as generate,
                    patch("core.codex_login_credentials.generate_totp_code") as generate_shared,
                    self.assertRaises(step_up.StepUpError) as error,
                ):
                    self._confirm(checkpoint)
                self.assertEqual(error.exception.code, "action_uncertain")
                self.assertTrue(error.exception.submitted)
                checkpoint.assert_not_called()
                generate.assert_not_called()
                generate_shared.assert_not_called()
                self.password_input.clear.assert_not_called()
                self.password_input.send_keys.assert_not_called()
                self.otp_input.clear.assert_not_called()
                self.otp_input.send_keys.assert_not_called()
                self.password_submit.click.assert_not_called()
                self.otp_submit.click.assert_not_called()
                self.confirm.click.assert_not_called()

    def test_checkpoint_failure_prevents_confirmation(self):
        failure = RuntimeError("checkpoint unavailable")
        checkpoint = Mock(side_effect=failure)
        with (
            patch.object(step_up, "_inspect_step_up", return_value=self.confirmation_state),
            self.assertRaises(RuntimeError) as error,
        ):
            self._confirm(checkpoint)
        self.assertIs(error.exception, failure)
        checkpoint.assert_called_once_with()
        self.confirm.click.assert_not_called()

    def test_cleanup_propagates_confirmation_checkpoint_failure_without_extra_clicks(self):
        for action in ("passkey", "logout"):
            with self.subTest(action=action):
                driver, control, passkeys, sessions = self._cleanup_fixture(action)
                failure = RuntimeError("step-up checkpoint unavailable")
                events = []

                def record_checkpoint(stage, facts):
                    events.append("checkpoint")
                    if len(events) == 3:
                        raise failure

                checkpoint = Mock(side_effect=record_checkpoint)
                control.click.side_effect = lambda: events.append("initial click")
                with (
                    patch.object(cleanup, "_verify_active_identity"),
                    patch.object(passkey_ui, "_inspect_passkey_view", return_value=passkeys),
                    patch.object(logout_ui, "_inspect_sessions_view", return_value=sessions),
                    patch.object(passkey_ui.selection_ui, "capture_selection", wraps=passkey_ui.selection_ui.capture_selection) as select,
                    patch.object(passkey_ui.selection_ui, "verify_selection", wraps=passkey_ui.selection_ui.verify_selection) as verify_selection,
                    patch.object(step_up, "capture_action_origin", wraps=step_up.capture_action_origin) as capture,
                    patch.object(step_up, "verify_initial_control", wraps=step_up.verify_initial_control) as verify,
                    patch.object(step_up, "_inspect_step_up", return_value=self.confirmation_state) as inspect,
                    self.assertRaises(RuntimeError) as error,
                ):
                    cleanup.run_twofa_security_cleanup(
                        driver,
                        expected_email="owner@example.invalid",
                        password="fixture-password",
                        totp_secret="JBSWY3DPEHPK3PXP",
                        resume_stage="passkeys_removed" if action == "logout" else "pending",
                        checkpoint=checkpoint,
                    )
                self.assertIs(error.exception, failure)
                facts = {
                    "passkeys_removed": action == "logout",
                    "logout_all_confirmed": False,
                    "removed_count": 0,
                }
                self.assertEqual(checkpoint.call_args_list, [call(f"{action}_submitted", facts)] * 2)
                self.assertEqual(events, ["checkpoint", "initial click", "checkpoint"])
                self._assert_action_capture(action, driver, control, capture)
                self._assert_selection_verified(action, driver, control, select, verify_selection)
                origin = self._assert_initial_verification(action, driver, control, verify)
                inspect.assert_called_once_with(driver, action, origin.token)
                control.click.assert_called_once_with()
                self.password_input.send_keys.assert_not_called()
                self.otp_input.send_keys.assert_not_called()
                self.password_submit.click.assert_not_called()
                self.otp_submit.click.assert_not_called()
                self.confirm.click.assert_not_called()

    def test_callback_error_matching_step_up_error_is_not_reinterpreted(self):
        failure = step_up.StepUpError("checkpoint_failure")
        checkpoint = Mock(side_effect=failure)
        with (
            patch.object(step_up, "_inspect_step_up", return_value=self.confirmation_state),
            self.assertRaises(step_up.StepUpError) as error,
        ):
            self._confirm(checkpoint)
        self.assertIs(error.exception, failure)
        checkpoint.assert_called_once_with()
        self.confirm.click.assert_not_called()

    def test_otp_challenge_is_uncertain_even_with_missing_or_invalid_secret(self):
        for secret in ("", "invalid secret"):
            with self.subTest(secret=secret):
                checkpoint = Mock()
                with (
                    patch.object(step_up, "_inspect_step_up", return_value=self.otp_state),
                    patch.object(step_up, "generate_totp_code", create=True) as generate,
                    patch("core.codex_login_credentials.generate_totp_code") as generate_shared,
                    self.assertRaises(step_up.StepUpError) as error,
                ):
                    self._confirm(checkpoint, totp_secret=secret)
                self.assertEqual(error.exception.code, "action_uncertain")
                self.assertTrue(error.exception.submitted)
                generate.assert_not_called()
                generate_shared.assert_not_called()
                checkpoint.assert_not_called()
                self.otp_input.send_keys.assert_not_called()
                self.otp_submit.click.assert_not_called()

    def test_step_up_errors_after_destructive_click_stay_uncertain(self):
        for action in ("passkey", "logout"):
            for code in ("step_up_credentials_missing", "step_up_failed", "action_uncertain"):
                with self.subTest(action=action, code=code):
                    driver, control, passkeys, sessions = self._cleanup_fixture(action)
                    checkpoint = Mock()
                    with (
                        patch.object(cleanup, "_verify_active_identity"),
                        patch.object(passkey_ui, "_inspect_passkey_view", return_value=passkeys),
                        patch.object(logout_ui, "_inspect_sessions_view", return_value=sessions),
                        patch.object(passkey_ui.selection_ui, "capture_selection", wraps=passkey_ui.selection_ui.capture_selection) as select,
                        patch.object(passkey_ui.selection_ui, "verify_selection", wraps=passkey_ui.selection_ui.verify_selection) as verify_selection,
                        patch.object(step_up, "capture_action_origin", wraps=step_up.capture_action_origin) as capture,
                        patch.object(step_up, "verify_initial_control", wraps=step_up.verify_initial_control) as verify,
                        patch.object(step_up, "confirm_current_action", side_effect=step_up.StepUpError(code)) as confirm,
                    ):
                        result = cleanup.run_twofa_security_cleanup(
                            driver,
                            expected_email="owner@example.invalid",
                            password="fixture-password",
                            totp_secret="JBSWY3DPEHPK3PXP",
                            resume_stage="passkeys_removed" if action == "logout" else "pending",
                            checkpoint=checkpoint,
                        )
                    self.assertEqual(result["status"], "uncertain")
                    self.assertFalse(result["retryable"])
                    self.assertEqual(result["error"], code)
                    checkpoint.assert_called_once_with(f"{action}_submitted", {
                        "passkeys_removed": action == "logout",
                        "logout_all_confirmed": False,
                        "removed_count": 0,
                    })
                    self._assert_action_capture(action, driver, control, capture)
                    self._assert_selection_verified(action, driver, control, select, verify_selection)
                    origin = self._assert_initial_verification(action, driver, control, verify)
                    confirm.assert_called_once()
                    self.assertIs(confirm.call_args.kwargs["origin_token"], origin)
                    control.click.assert_called_once_with()

    def test_capture_failure_stops_before_initial_destructive_click(self):
        for action in ("passkey", "logout"):
            with self.subTest(action=action):
                driver, control, passkeys, sessions = self._cleanup_fixture(action)
                checkpoint = Mock()

                def execute_script(script, *_args):
                    return script != step_up._CAPTURE_ACTION_ORIGIN_SCRIPT

                driver.execute_script.side_effect = execute_script
                with (
                    patch.object(cleanup, "_verify_active_identity"),
                    patch.object(passkey_ui, "_inspect_passkey_view", return_value=passkeys),
                    patch.object(logout_ui, "_inspect_sessions_view", return_value=sessions),
                    patch.object(passkey_ui.selection_ui, "capture_selection", wraps=passkey_ui.selection_ui.capture_selection) as select,
                    patch.object(step_up, "capture_action_origin", wraps=step_up.capture_action_origin) as capture,
                    patch.object(step_up, "verify_initial_control", wraps=step_up.verify_initial_control) as verify,
                    patch.object(step_up, "confirm_current_action") as confirm,
                ):
                    result = cleanup.run_twofa_security_cleanup(
                        driver, expected_email="owner@example.invalid", password="fixture-password",
                        totp_secret="JBSWY3DPEHPK3PXP",
                        resume_stage="passkeys_removed" if action == "logout" else "pending",
                        checkpoint=checkpoint,
                    )
                self.assertEqual(result["status"], "uncertain" if action == "passkey" else "failed")
                self.assertEqual(result["error"], "action_uncertain" if action == "passkey" else "logout_state_unknown")
                self.assertFalse(result["retryable"])
                checkpoint.assert_not_called()
                self._assert_action_capture(action, driver, control, capture)
                if action == "passkey":
                    select.assert_called_once_with(
                        driver, control, key="fixture", label="Fixture Key", keys={"fixture"},
                    )
                else:
                    select.assert_not_called()
                verify.assert_not_called()
                control.click.assert_not_called()
                confirm.assert_not_called()


if __name__ == "__main__":
    unittest.main()

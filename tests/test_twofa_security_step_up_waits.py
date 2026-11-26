"""Regression tests for security step-up UI transitions."""
from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from core import browser_twofa_security_step_up as step_up


class SecurityStepUpWaitTests(unittest.TestCase):
    def setUp(self):
        self.driver = Mock(current_url="https://chatgpt.com/settings/security?view=passkeys")
        self.driver.current_window_handle = "fixture-window"
        self.driver.page = None
        self.driver.execute_script.return_value = True
        self.origin = step_up.ActionOrigin(
            token="fixture-origin", action="passkey", window_handle="fixture-window",
            url=self.driver.current_url, page=None,
        )
        self.checkpoint = Mock()
        self.password_input = Mock()
        self.password_submit = Mock()
        self.otp_input = Mock()
        self.otp_submit = Mock()
        self.confirm = Mock(spec=["click"])
        self.empty = {"origin_valid": True, "password_input": None, "otp_visible": False}
        self.password = {
            "origin_valid": True,
            "password_input": self.password_input,
            "password_value": "",
            "otp_visible": False,
            "submit_control": self.password_submit,
        }
        self.otp = {
            "origin_valid": True,
            "password_input": None,
            "otp_visible": True,
            "otp_inputs": [self.otp_input],
            "otp_values": [""],
            "submit_control": self.otp_submit,
        }
        self.confirmation = {
            "origin_valid": True,
            "confirm_distinct": True,
            "password_input": None,
            "otp_visible": False,
            "confirm_control": self.confirm,
        }
        self.sleep = patch.object(step_up.time, "sleep")
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def _confirm(self, *, action="passkey"):
        return step_up.confirm_current_action(
            self.driver,
            password="fixture-password",
            totp_secret="JBSWY3DPEHPK3PXP",
            action=action,
            checkpoint=self.checkpoint,
            origin_token=self.origin,
        )

    def test_waits_for_direct_confirmation_and_clicks_once(self):
        with patch.object(step_up, "_inspect_step_up", side_effect=[self.empty] * 3 + [self.confirmation]) as inspect:
            self.assertTrue(self._confirm())
        self.assertEqual(inspect.call_count, 4)
        self.confirm.click.assert_called_once_with()
        self.checkpoint.assert_called_once_with()
        self.password_input.send_keys.assert_not_called()
        self.otp_input.send_keys.assert_not_called()

    def test_disabled_credential_fields_stop_immediately_without_confirmation(self):
        for challenge, state in (
            ("password", dict(self.password, password_visible=True, password_input=None,
                              confirm_control=self.confirm)),
            ("totp", dict(self.otp, otp_inputs=[], otp_ready=False, confirm_control=self.confirm)),
        ):
            with self.subTest(challenge=challenge):
                with (
                    patch.object(step_up, "_inspect_step_up", return_value=state) as inspect,
                    patch.object(step_up, "generate_totp_code", create=True) as generate,
                    self.assertRaises(step_up.StepUpError) as error,
                ):
                    self._confirm()
                self.assertEqual(error.exception.code, "action_uncertain")
                self.assertTrue(error.exception.submitted)
                inspect.assert_called_once_with(self.driver, "passkey", "fixture-origin")
                generate.assert_not_called()
                self.password_input.send_keys.assert_not_called()
                self.otp_input.send_keys.assert_not_called()
                self.password_submit.click.assert_not_called()
                self.otp_submit.click.assert_not_called()
                self.confirm.click.assert_not_called()
                self.checkpoint.assert_not_called()

    def test_credential_challenge_stops_without_waiting_or_typing(self):
        for challenge, state, element in (
            ("password", self.password, self.password_input),
            ("totp", self.otp, self.otp_input),
        ):
            with self.subTest(challenge=challenge):
                with (
                    patch.object(step_up, "_inspect_step_up", return_value=state) as inspect,
                    patch.object(step_up, "generate_totp_code", create=True) as generate,
                    patch("core.codex_login_credentials.generate_totp_code") as generate_shared,
                    self.assertRaises(step_up.StepUpError) as error,
                ):
                    self._confirm()
                self.assertEqual(error.exception.code, "action_uncertain")
                self.assertTrue(error.exception.submitted)
                inspect.assert_called_once_with(self.driver, "passkey", "fixture-origin")
                generate.assert_not_called()
                generate_shared.assert_not_called()
                element.send_keys.assert_not_called()
                element.clear.assert_not_called()
                self.password_submit.click.assert_not_called()
                self.otp_submit.click.assert_not_called()
                self.confirm.click.assert_not_called()
                self.checkpoint.assert_not_called()

    def test_missing_initial_dialog_is_bounded_and_not_clicked(self):
        with (
            patch.object(step_up, "_inspect_step_up", return_value=self.empty) as inspect,
            self.assertRaises(step_up.StepUpError) as error,
        ):
            self._confirm()
        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        self.assertEqual(inspect.call_count, step_up._STEP_UP_WAIT_ATTEMPTS)
        self.checkpoint.assert_not_called()

    def test_ambiguous_click_failure_never_falls_back_or_retries(self):
        self.confirm.click.side_effect = RuntimeError("click may have succeeded")
        with (
            patch.object(step_up, "_inspect_step_up", return_value=self.confirmation),
            self.assertRaises(step_up.StepUpError) as error,
        ):
            self._confirm()
        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        self.confirm.click.assert_called_once_with()
        self.driver.execute_script.assert_called_once_with(
            step_up._VALIDATE_CONFIRMATION_SCRIPT, self.confirm, "fixture-origin", "passkey",
        )
        self.checkpoint.assert_called_once()

    def test_email_only_otp_is_not_generated_typed_or_submitted(self):
        state = dict(self.otp, otp_email_only=True)
        with (
            patch.object(step_up, "_inspect_step_up", return_value=state),
            patch.object(step_up, "generate_totp_code", create=True) as generate,
            self.assertRaises(step_up.StepUpError) as error,
        ):
            self._confirm()
        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        generate.assert_not_called()
        self.otp_input.send_keys.assert_not_called()
        self.otp_submit.click.assert_not_called()
        self.checkpoint.assert_not_called()


if __name__ == "__main__":
    unittest.main()

"""Synthetic regressions for fail-closed reauthentication and confirmation."""
from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from core import browser_twofa_security_step_up as step_up


class SecurityStepUpSubmissionTests(unittest.TestCase):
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
        self.initial = Mock(spec=["click"])
        self.confirm = Mock(spec=["click"])
        self.password_input = Mock()
        self.otp_input = Mock()
        self.password_state = {
            "origin_valid": True,
            "password_input": self.password_input,
            "otp_visible": False,
        }
        self.otp_state = {
            "origin_valid": True,
            "password_input": None,
            "otp_visible": True,
            "otp_inputs": [self.otp_input],
        }
        self.final_state = {
            "origin_valid": True,
            "confirm_distinct": True,
            "password_input": None,
            "otp_visible": False,
            "confirm_control": self.confirm,
        }
        self.sleep = patch.object(step_up.time, "sleep")
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def _run(self, *, origin_token="fixture-origin"):
        return step_up.confirm_current_action(
            self.driver,
            password="synthetic-password",
            totp_secret="synthetic-totp-secret",
            action="passkey",
            checkpoint=self.checkpoint,
            origin_token=self.origin if origin_token == "fixture-origin" else origin_token,
        )

    def test_unsupported_reauth_never_enters_or_generates_credentials(self):
        for challenge, state, element in (
            ("password", self.password_state, self.password_input),
            ("otp", self.otp_state, self.otp_input),
        ):
            with self.subTest(challenge=challenge):
                with (
                    patch.object(step_up, "_inspect_step_up", return_value=state),
                    patch.object(step_up, "generate_totp_code", create=True) as generate,
                    self.assertRaises(step_up.StepUpError) as error,
                ):
                    self._run()
                self.assertEqual(error.exception.code, "action_uncertain")
                self.assertTrue(error.exception.submitted)
                generate.assert_not_called()
                element.clear.assert_not_called()
                element.send_keys.assert_not_called()
                self.checkpoint.assert_not_called()
                self.confirm.click.assert_not_called()

    def test_stale_form_events_cannot_authorize_credential_entry(self):
        for state in (self.password_state, self.otp_state):
            with self.subTest(state=state):
                stale = dict(state, credential_form_submitted=True, last_credential_form_submitted=True)
                with (
                    patch.object(step_up, "_inspect_step_up", return_value=stale),
                    patch.object(step_up, "generate_totp_code", create=True) as generate,
                    self.assertRaises(step_up.StepUpError) as error,
                ):
                    self._run()
                self.assertEqual(error.exception.code, "action_uncertain")
                self.assertTrue(error.exception.submitted)
                generate.assert_not_called()
                self.password_input.send_keys.assert_not_called()
                self.otp_input.send_keys.assert_not_called()
                self.confirm.click.assert_not_called()
                self.checkpoint.assert_not_called()

    def test_missing_or_invalid_origin_fails_closed(self):
        for token, state in (
            (None, self.final_state),
            ("", self.final_state),
            ("fixture-origin", dict(self.final_state, origin_valid=False)),
            ("fixture-origin", dict(self.final_state, origin_valid=None)),
        ):
            with self.subTest(token=token, state=state):
                with (
                    patch.object(step_up, "_inspect_step_up", return_value=state),
                    self.assertRaises(step_up.StepUpError) as error,
                ):
                    self._run(origin_token=token)
                self.assertEqual(error.exception.code, "action_uncertain")
                self.assertTrue(error.exception.submitted)
                self.confirm.click.assert_not_called()
                self.checkpoint.assert_not_called()

    def test_unverified_confirmation_cannot_be_clicked(self):
        for distinct in (False, None):
            with self.subTest(distinct=distinct):
                state = dict(self.final_state, confirm_distinct=distinct)
                with (
                    patch.object(step_up, "_inspect_step_up", return_value=state),
                    patch.object(step_up, "_STEP_UP_WAIT_ATTEMPTS", 2),
                    self.assertRaises(step_up.StepUpError) as error,
                ):
                    self._run()
                self.assertEqual(error.exception.code, "action_uncertain")
                self.assertTrue(error.exception.submitted)
                self.confirm.click.assert_not_called()
                self.checkpoint.assert_not_called()

    def test_distinct_confirmation_is_checkpointed_before_click(self):
        events = []
        self.checkpoint.side_effect = lambda: events.append("checkpoint")
        self.confirm.click.side_effect = lambda: events.append("confirm")
        with patch.object(step_up, "_inspect_step_up", return_value=self.final_state):
            self.assertTrue(self._run())
        self.assertEqual(events, ["checkpoint", "confirm"])
        self.confirm.click.assert_called_once_with()

    def test_checkpoint_failure_prevents_confirmation(self):
        failure = RuntimeError("synthetic checkpoint failure")
        self.checkpoint.side_effect = failure
        with (
            patch.object(step_up, "_inspect_step_up", return_value=self.final_state),
            self.assertRaises(RuntimeError) as error,
        ):
            self._run()
        self.assertIs(error.exception, failure)
        self.confirm.click.assert_not_called()

    def test_ambiguous_confirmation_click_is_not_retried(self):
        self.confirm.click.side_effect = RuntimeError("synthetic ambiguous click")
        with (
            patch.object(step_up, "_inspect_step_up", return_value=self.final_state),
            self.assertRaises(step_up.StepUpError) as error,
        ):
            self._run()
        self.assertEqual(str(error.exception), "action_uncertain")
        self.assertTrue(error.exception.submitted)
        self.confirm.click.assert_called_once_with()

    def test_capture_passes_control_as_first_script_argument(self):
        self.driver.execute_script.return_value = True
        origin = step_up.capture_action_origin(
            self.driver, self.initial, action="passkey", target_label="Fixture Key",
        )
        self.assertIsInstance(origin, step_up.ActionOrigin)
        self.assertEqual(self.driver.execute_script.call_args_list, [
            unittest.mock.call(step_up._CAPTURE_ACTION_ORIGIN_SCRIPT, self.initial, origin.token, "passkey", "Fixture Key"),
            unittest.mock.call(step_up._VALIDATE_INITIAL_CONTROL_SCRIPT, self.initial, origin.token),
        ])

    def test_capture_failure_is_uncertain_without_clicking(self):
        for response in (False, None, {}, RuntimeError("sensitive failure")):
            with self.subTest(response=response):
                self.driver.reset_mock()
                if isinstance(response, Exception):
                    self.driver.execute_script.side_effect = response
                else:
                    self.driver.execute_script.side_effect = None
                    self.driver.execute_script.return_value = response
                with self.assertRaises(step_up.StepUpError) as error:
                    step_up.capture_action_origin(
                        self.driver, self.initial, action="passkey", target_label="Fixture Key",
                    )
                self.assertEqual(str(error.exception), "action_uncertain")
                self.assertTrue(error.exception.submitted)
                self.initial.click.assert_not_called()


if __name__ == "__main__":
    unittest.main()

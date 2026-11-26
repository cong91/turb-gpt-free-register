"""Regression tests for settling Security UI states before cleanup actions."""
from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from core import browser_twofa_security_cleanup as cleanup
from core import browser_twofa_security_logout as logout_ui
from core import browser_twofa_security_passkeys as passkey_ui
from core import browser_twofa_security_step_up as step_up


class SecurityCleanupWaitTests(unittest.TestCase):
    def setUp(self):
        self.driver = Mock(
            current_url="https://chatgpt.com/settings/security?view=passkeys",
            current_window_handle="fixture-window",
            page=None,
        )

    @patch("core.browser_twofa_security_context.time.sleep")
    def test_waits_for_passkey_view_before_interpreting_empty_state(self, _sleep):
        states = [
            {"loaded": False, "loading": True, "error": False, "rows": []},
            {"loaded": True, "loading": False, "error": False, "ambiguous": False, "rows": [], "empty": True},
            {"loaded": True, "loading": False, "error": False, "ambiguous": False, "rows": [], "empty": True},
        ]
        checkpoint = Mock()
        with patch.object(passkey_ui, "_inspect_passkey_view", side_effect=states):
            count = passkey_ui.remove_all_passkeys(
                self.driver, password="password", totp_secret="NEWTOTP",
                checkpoint=checkpoint, progress=None,
            )
        self.assertEqual(count, 0)
        checkpoint.assert_called_once_with("passkeys_removed", {
            "passkeys_removed": True, "logout_all_confirmed": False, "removed_count": 0,
        })

    @patch("core.browser_twofa_security_context.time.sleep")
    def test_stable_zero_row_view_skips_passkey_deletion_without_empty_copy(self, _sleep):
        state = {
            "loaded": True, "loading": False, "error": False,
            "ambiguous": False, "rows": [], "empty": False,
        }
        checkpoint = Mock()
        with patch.object(passkey_ui, "_inspect_passkey_view", return_value=state):
            count = passkey_ui.remove_all_passkeys(
                self.driver, password="password", totp_secret="NEWTOTP",
                checkpoint=checkpoint, progress=None,
            )
        self.assertEqual(count, 0)
        checkpoint.assert_called_once_with("passkeys_removed", {
            "passkeys_removed": True, "logout_all_confirmed": False, "removed_count": 0,
        })
        self.assertEqual(_sleep.call_count, 2)

    @patch("core.browser_twofa_security_context.time.sleep")
    def test_waits_past_ready_header_until_passkey_list_is_settled(self, _sleep):
        transient = {
            "loaded": True, "loading": False, "error": False,
            "ambiguous": False, "rows": [], "empty": False,
        }
        empty = {
            "loaded": True, "loading": False, "error": False,
            "ambiguous": False, "rows": [], "empty": True,
        }
        checkpoint = Mock()
        with patch.object(passkey_ui, "_inspect_passkey_view", side_effect=[transient, empty, empty]):
            count = passkey_ui.remove_all_passkeys(
                self.driver, password="password", totp_secret="NEWTOTP",
                checkpoint=checkpoint, progress=None,
            )
        self.assertEqual(count, 0)
        self.assertEqual(checkpoint.call_args.args[0], "passkeys_removed")
        self.assertEqual(_sleep.call_count, 2)

    @patch("core.browser_twofa_security_context.time.sleep")
    def test_waits_past_ready_header_until_a_passkey_row_is_settled(self, _sleep):
        transient = {
            "loaded": True, "loading": False, "error": False,
            "ambiguous": False, "rows": [], "empty": False,
        }
        populated = {
            "loaded": True, "loading": False, "error": False, "ambiguous": False,
            "rows": [{"key": "passkey:fixture-id"}], "empty": False,
            "delete_control": Mock(), "delete_key": "passkey:fixture-id",
            "target_label": "Fixture Key",
        }
        checkpoint = Mock()
        with (
            patch.object(passkey_ui, "_inspect_passkey_view", side_effect=[transient, populated]),
            patch.object(passkey_ui, "_delete_passkey", return_value=True) as delete,
        ):
            with self.assertRaises(StopIteration):
                passkey_ui.remove_all_passkeys(
                    self.driver, password="password", totp_secret="NEWTOTP",
                    checkpoint=checkpoint, progress=None,
                )
        delete.assert_called_once()
        self.assertEqual(_sleep.call_count, 1)

    @patch("core.browser_twofa_security_context.time.sleep")
    @patch("core.browser_twofa_security_context._SECURITY_VIEW_TIMEOUT_SECONDS", 0)
    def test_persistent_unresolved_passkey_view_fails_closed_without_checkpoint(self, _sleep):
        transient = {
            "loaded": True, "loading": False, "error": False,
            "ambiguous": False, "rows": [], "empty": False,
        }
        checkpoint = Mock()
        with patch.object(passkey_ui, "_inspect_passkey_view", return_value=transient):
            with self.assertRaises(passkey_ui._CleanupError) as error:
                passkey_ui.remove_all_passkeys(
                    self.driver, password="password", totp_secret="NEWTOTP",
                    checkpoint=checkpoint, progress=None,
                )
        self.assertEqual(error.exception.code, "passkey_state_unknown")
        checkpoint.assert_not_called()
        self.assertEqual(_sleep.call_count, 0)

    @patch("core.browser_twofa_security_context.time.sleep")
    def test_empty_view_is_rechecked_when_a_row_appears(self, _sleep):
        empty = {"loaded": True, "loading": False, "error": False, "ambiguous": False, "rows": [], "empty": True}
        populated = {
            "loaded": True, "loading": False, "error": False, "ambiguous": False,
            "rows": [{"key": "passkey:fixture-id"}], "empty": False,
            "target_label": "Fixture Key",
        }
        checkpoint = Mock()
        browser_context = cleanup.PinnedBrowserContext(self.driver)
        with (
            patch.object(passkey_ui, "_inspect_passkey_view", side_effect=[empty, populated, populated, empty, empty]),
            patch.object(passkey_ui, "_delete_passkey", return_value=True) as delete,
        ):
            count = passkey_ui.remove_all_passkeys(
                self.driver, password="password", totp_secret="NEWTOTP",
                checkpoint=checkpoint, progress=None, browser_context=browser_context,
            )
        self.assertEqual(count, 1)
        delete.assert_called_once_with(
            self.driver, password="password", totp_secret="NEWTOTP", checkpoint=checkpoint,
            removed_count=0, browser_context=browser_context,
        )
        self.assertEqual(checkpoint.call_args.args[0], "passkeys_removed")

    @patch("core.browser_twofa_security_context.time.sleep")
    def test_passkey_state_without_literal_unambiguous_flag_fails_closed(self, _sleep):
        for flag in (None, True, 0):
            with self.subTest(flag=flag):
                state = {"loaded": True, "loading": False, "error": False, "rows": [], "empty": True}
                if flag is not None:
                    state["ambiguous"] = flag
                checkpoint = Mock()
                with (
                    patch.object(passkey_ui, "_inspect_passkey_view", return_value=state),
                    patch.object(passkey_ui, "_delete_passkey") as delete,
                    self.assertRaises(cleanup._CleanupError) as error,
                ):
                    passkey_ui.remove_all_passkeys(
                        self.driver, password="password", totp_secret="NEWTOTP",
                        checkpoint=checkpoint, progress=None,
                    )
                self.assertEqual(error.exception.code, "passkey_state_unknown")
                self.assertFalse(error.exception.submitted)
                checkpoint.assert_not_called()
                delete.assert_not_called()
                with patch.object(passkey_ui, "_inspect_passkey_view", return_value=state):
                    self.assertFalse(passkey_ui._wait_for_passkey_state(
                        self.driver, target_key="fixture", before_keys={"fixture"},
                        expect_empty=False, attempts=1,
                    ))

    @patch("core.browser_twofa_security_context.time.sleep")
    def test_waits_for_session_view_before_clicking_logout_all(self, _sleep):
        control = Mock()
        states = [
            {"loaded": False, "loading": True, "error": False, "logout_control": None},
            {"loaded": True, "loading": False, "error": False, "logout_control": control},
        ]
        events = []

        def inspect(_driver):
            state = states.pop(0)
            events.append("loading" if state["loading"] else "loaded")
            return state

        def record_checkpoint(stage, facts):
            self.assertEqual(stage, "logout_submitted")
            self.assertEqual(facts, {
                "passkeys_removed": True, "logout_all_confirmed": False, "removed_count": 0,
            })
            events.append("checkpoint")

        def verify_control(_driver, _origin, _control):
            events.append("verify")
            return True

        control.click.side_effect = lambda: events.append("click")
        with (
            patch.object(logout_ui, "_inspect_sessions_view", side_effect=inspect),
            patch.object(step_up, "capture_action_origin", return_value="fixture-origin") as capture,
            patch.object(step_up, "verify_initial_control", side_effect=verify_control) as verify,
            patch.object(step_up, "confirm_current_action", return_value=True) as confirm,
            patch.object(logout_ui, "_wait_for_logged_out_ui", return_value=True),
        ):
            logout_ui.logout_all(
                self.driver, password="password", totp_secret="NEWTOTP",
                checkpoint=record_checkpoint, removed_count=0,
            )
        self.assertEqual(events, ["loading", "loaded", "checkpoint", "verify", "click"])
        self.assertEqual(states, [])
        capture.assert_called_once_with(self.driver, control, action="logout")
        verify.assert_called_once_with(self.driver, "fixture-origin", control)
        self.assertEqual(confirm.call_args.kwargs["origin_token"], "fixture-origin")
        control.click.assert_called_once_with()

    def test_signed_out_chatgpt_home_can_be_verified_without_login_form(self):
        self.driver.current_url = "https://chatgpt.com/"
        self.driver.execute_script.return_value = True
        self.assertTrue(logout_ui._inspect_logged_out_ui(self.driver))

    def test_wait_for_passkey_state_after_reauth_uses_returned_settings_page(self):
        self.driver.current_url = "https://auth.openai.com/email-verification"
        states = [
            {"loaded": False, "loading": True, "rows": []},
            {"loaded": True, "loading": False, "error": False, "ambiguous": False, "rows": [], "empty": True},
        ]
        with (
            patch.object(passkey_ui, "_inspect_passkey_view", side_effect=states),
            patch.object(passkey_ui.time, "sleep"),
        ):
            self.assertTrue(passkey_ui._wait_for_passkey_state(
                self.driver, target_key="fixture", before_keys={"fixture"},
                expect_empty=False,
            ))

    def test_untrusted_guest_page_cannot_be_counted_as_logged_out(self):
        self.driver.current_url = "https://chatgpt.com.evil.invalid/"
        self.driver.execute_script.return_value = True
        self.assertFalse(logout_ui._inspect_logged_out_ui(self.driver))
        self.driver.execute_script.assert_not_called()


class SecurityCleanupPostconditionWaitTests(unittest.TestCase):
    def setUp(self):
        self.driver = Mock(current_url="https://chatgpt.com/settings/security?view=passkeys")
        self.driver.current_window_handle = "fixture-window"
        self.driver.page = None
        self.checkpoint = Mock()
        self.password_input = Mock()
        self.password_submit = Mock()
        self.password = {
            "origin_valid": True,
            "password_input": self.password_input,
            "password_value": "",
            "otp_visible": False,
            "submit_control": self.password_submit,
        }
        self.sleep = patch.object(passkey_ui.time, "sleep")
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def test_credential_challenge_cleanup_stops_without_typing_and_is_non_retryable(self):
        for action in ("passkey", "logout"):
            with self.subTest(action=action):
                self.checkpoint.reset_mock()
                self.password_input.reset_mock()
                self.password_submit.reset_mock()
                control = Mock()
                passkeys = {
                    "loaded": True, "loading": False, "error": False, "ambiguous": False,
                    "rows": [{"key": "passkey:one"}], "delete_control": control,
                    "delete_key": "passkey:one", "target_label": "Fixture Key",
                }
                empty_passkeys = {
                    "loaded": True, "loading": False, "error": False, "ambiguous": False,
                    "rows": [], "empty": True,
                }
                sessions = {"loaded": True, "loading": False, "error": False, "logout_control": control}
                self.driver.get.side_effect = lambda url: setattr(self.driver, "current_url", url)
                selection = object()
                with (
                    patch.object(cleanup, "_verify_active_identity"),
                    patch.object(
                        passkey_ui, "_inspect_passkey_view",
                        return_value=passkeys if action == "passkey" else empty_passkeys,
                    ) as inspect_passkeys,
                    patch.object(passkey_ui.selection_ui, "capture_selection", return_value=selection),
                    patch.object(passkey_ui.selection_ui, "verify_selection", return_value=True),
                    patch.object(passkey_ui.selection_ui, "bind_menu", return_value=True),
                    patch.object(step_up, "verify_initial_control", return_value=True),
                    patch.object(logout_ui, "_inspect_sessions_view", return_value=sessions),
                    patch.object(
                        step_up,
                        "capture_action_origin",
                        side_effect=lambda _driver, _control, *, action, **_kwargs: step_up.ActionOrigin(
                            token="fixture-origin", action=action, window_handle="fixture-window",
                            url=self.driver.current_url, page=None,
                        ),
                    ) as capture,
                    patch.object(step_up, "_inspect_step_up", return_value=self.password) as inspect,
                    patch.object(passkey_ui, "_wait_for_passkey_state", return_value=False),
                    patch.object(logout_ui, "_wait_for_logged_out_ui", return_value=False),
                ):
                    result = cleanup.run_twofa_security_cleanup(
                        self.driver,
                        expected_email="owner@example.invalid",
                        password="fixture-password",
                        totp_secret="JBSWY3DPEHPK3PXP",
                        resume_stage="passkeys_removed" if action == "logout" else "pending",
                        checkpoint=self.checkpoint,
                    )
                self.assertEqual(result["status"], "uncertain")
                self.assertFalse(result["retryable"])
                expected_error = "action_uncertain"
                self.assertEqual(result["error"], expected_error)
                if action == "passkey":
                    capture.assert_called_once_with(
                        self.driver, control, action="passkey", target_label="Fixture Key",
                    )
                else:
                    capture.assert_called_once_with(self.driver, control, action="logout")
                    self.assertEqual(inspect_passkeys.call_count, 2)
                inspect.assert_called_once_with(self.driver, action, "fixture-origin")
                control.click.assert_called_once_with()
                self.password_input.clear.assert_not_called()
                self.password_input.send_keys.assert_not_called()
                self.password_submit.click.assert_not_called()
                facts = {
                    "passkeys_removed": action == "logout",
                    "logout_all_confirmed": False,
                    "removed_count": 0,
                }
                self.assertEqual(
                    self.checkpoint.call_args_list,
                    [unittest.mock.call(f"{action}_submitted", facts)],
                )

    def test_delayed_menu_is_polled_without_reclicking_trigger(self):
        trigger = Mock()
        remove = Mock()
        self.driver.execute_script.side_effect = [None, None, None, remove]
        self.assertIs(passkey_ui._wait_for_passkey_delete_control(self.driver, trigger), remove)
        self.assertEqual(self.driver.execute_script.call_count, 4)
        trigger.click.assert_not_called()

if __name__ == "__main__":
    unittest.main()

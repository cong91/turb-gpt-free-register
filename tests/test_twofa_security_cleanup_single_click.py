"""Destructive security actions must not retry an ambiguous browser click."""
from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from core import browser_twofa_security_cleanup as cleanup
from core import browser_twofa_security_logout as logout_ui
from core import browser_twofa_security_passkeys as passkey_ui
from core import browser_twofa_security_step_up as step_up


class TwofaSecurityCleanupSingleClickTests(unittest.TestCase):
    def setUp(self):
        self.driver = Mock()
        self.control = Mock()
        self.control.click.side_effect = RuntimeError("click may have succeeded")
        self.checkpoint = Mock()
        self.selection = object()
        self.capture_selection = patch.object(
            passkey_ui.selection_ui, "capture_selection", return_value=self.selection,
        )
        self.capture_selection_mock = self.capture_selection.start()
        self.addCleanup(self.capture_selection.stop)
        self.bind_menu = patch.object(passkey_ui.selection_ui, "bind_menu", return_value=True)
        self.bind_menu_mock = self.bind_menu.start()
        self.addCleanup(self.bind_menu.stop)
        self.verify_selection = patch.object(passkey_ui.selection_ui, "verify_selection", return_value=True)
        self.verify_selection_mock = self.verify_selection.start()
        self.addCleanup(self.verify_selection.stop)
        self.initial_control = patch.object(step_up, "verify_initial_control", return_value=True)
        self.initial_control_mock = self.initial_control.start()
        self.addCleanup(self.initial_control.stop)

    def test_passkey_remove_click_error_is_uncertain_without_fallback(self):
        state = {
            "loaded": True, "loading": False, "error": False, "ambiguous": False,
            "rows": [{"key": "passkey:fixture-id"}], "delete_key": "passkey:fixture-id",
            "target_label": "Fixture Key", "delete_control": self.control,
        }
        with (
            patch.object(passkey_ui, "_inspect_passkey_view", return_value=state),
            patch.object(step_up, "capture_action_origin", return_value="fixture-origin") as capture,
            self.assertRaises(cleanup._CleanupError) as error,
        ):
            passkey_ui._delete_passkey(
                self.driver, password="password", totp_secret="NEWTOTP",
                checkpoint=self.checkpoint, removed_count=0,
            )
        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        capture.assert_called_once_with(
            self.driver, self.control, action="passkey", target_label="Fixture Key",
        )
        self.verify_selection_mock.assert_called_once_with(
            self.driver, self.selection, self.control, menu=False,
        )
        self.initial_control_mock.assert_called_once_with(self.driver, "fixture-origin", self.control)
        self.control.click.assert_called_once_with()
        self.driver.execute_script.assert_not_called()
        self.assertEqual(self.checkpoint.call_args.args[0], "passkey_submitted")

    def test_passkey_postcondition_uses_the_pinned_browser_context(self):
        self.driver.current_window_handle = "fixture-window"
        self.driver.page = None
        browser_context = cleanup.PinnedBrowserContext(self.driver)
        self.control.click.side_effect = None
        populated = {
            "loaded": True, "loading": False, "error": False, "ambiguous": False,
            "rows": [{"key": "passkey:fixture-id"}], "delete_key": "passkey:fixture-id",
            "target_label": "Fixture Key", "delete_control": self.control,
        }
        empty = {
            "loaded": True, "loading": False, "error": False, "ambiguous": False,
            "rows": [], "empty": True,
        }
        with (
            patch.object(passkey_ui, "_inspect_passkey_view", return_value=populated),
            patch.object(step_up, "capture_action_origin", return_value="fixture-origin"),
            patch.object(step_up, "confirm_current_action", return_value=True),
            patch.object(passkey_ui.selection_ui, "inspect_postcondition", return_value=empty) as inspect,
            patch.object(passkey_ui, "_wait_for_passkey_state", wraps=passkey_ui._wait_for_passkey_state) as wait,
        ):
            result = passkey_ui._delete_passkey(
                self.driver, password="password", totp_secret="NEWTOTP",
                checkpoint=self.checkpoint, removed_count=0, browser_context=browser_context,
            )

        self.assertTrue(result)
        self.control.click.assert_called_once_with()
        self.checkpoint.assert_called_once_with("passkey_submitted", {
            "passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 0,
        })
        wait.assert_called_once_with(
            self.driver, target_key="passkey:fixture-id", before_keys={"passkey:fixture-id"},
            expect_empty=False, browser_context=browser_context, selection=self.selection,
        )
        inspect.assert_called_once_with(self.driver, self.selection)

    def test_passkey_fallback_postcondition_uses_the_original_document(self):
        self.driver.current_window_handle = "fixture-window"
        self.driver.page = None
        browser_context = cleanup.PinnedBrowserContext(self.driver)
        self.control.click.side_effect = None
        state = {
            "loaded": True, "loading": False, "error": False, "ambiguous": False,
            "rows": [{"key": "passkey:fixture-id"}], "delete_key": "passkey:fixture-id",
            "target_label": "Fixture Key", "delete_control": self.control,
        }
        for code in ("confirmation_missing", "step_up_timeout"):
            with self.subTest(code=code):
                self.control.click.reset_mock()
                self.checkpoint.reset_mock()
                with (
                    patch.object(passkey_ui, "_inspect_passkey_view", return_value=state),
                    patch.object(step_up, "capture_action_origin", return_value="fixture-origin"),
                    patch.object(step_up, "confirm_current_action", side_effect=step_up.StepUpError(code)),
                    patch.object(passkey_ui.selection_ui, "inspect_postcondition", return_value=None) as inspect,
                    self.assertRaises(cleanup._CleanupError) as error,
                ):
                    passkey_ui._delete_passkey(
                        self.driver, password="password", totp_secret="NEWTOTP",
                        checkpoint=self.checkpoint, removed_count=0, browser_context=browser_context,
                    )
                self.assertEqual(error.exception.code, "passkey_postcondition_unknown")
                self.assertTrue(error.exception.submitted)
                self.control.click.assert_called_once_with()
                self.checkpoint.assert_called_once_with("passkey_submitted", {
                    "passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 0,
                })
                inspect.assert_called_once_with(self.driver, self.selection)

    def test_menu_click_is_checkpointed_once_and_failure_is_uncertain(self):
        state = {
            "loaded": True, "loading": False, "error": False, "ambiguous": False,
            "rows": [{"key": "passkey:fixture-id"}], "delete_key": "passkey:fixture-id",
            "target_label": "Fixture Key", "delete_control": self.control, "opens_menu": True,
        }
        with (
            patch.object(passkey_ui, "_inspect_passkey_view", return_value=state),
            self.assertRaises(cleanup._CleanupError) as error,
        ):
            passkey_ui._delete_passkey(
                self.driver, password="password", totp_secret="NEWTOTP",
                checkpoint=self.checkpoint, removed_count=0,
            )
        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        self.checkpoint.assert_called_once()
        self.verify_selection_mock.assert_called_once_with(
            self.driver, self.selection, self.control, menu=False,
        )
        self.bind_menu_mock.assert_not_called()
        self.control.click.assert_called_once()
        self.driver.execute_script.assert_not_called()

    def test_menu_checkpoint_failure_prevents_any_click(self):
        state = {
            "loaded": True, "loading": False, "error": False, "ambiguous": False,
            "rows": [{"key": "passkey:fixture-id"}], "delete_key": "passkey:fixture-id",
            "target_label": "Fixture Key", "delete_control": self.control, "opens_menu": True,
        }
        self.checkpoint.side_effect = RuntimeError("synthetic checkpoint failure")
        with (
            patch.object(passkey_ui, "_inspect_passkey_view", return_value=state),
            self.assertRaises(cleanup._CheckpointCallbackFailure),
        ):
            passkey_ui._delete_passkey(
                self.driver, password="password", totp_secret="NEWTOTP",
                checkpoint=self.checkpoint, removed_count=0,
            )
        self.control.click.assert_not_called()

    def test_unrecognized_row_after_click_is_not_a_verified_deletion(self):
        for state in (
            {"loaded": True, "loading": False, "error": False, "ambiguous": True, "rows": [], "empty": False},
            {"loaded": True, "loading": False, "error": False, "rows": [], "empty": False},
            {"loaded": True, "loading": False, "error": False, "ambiguous": True, "rows": [{"key": "other"}]},
        ):
            with self.subTest(state=state), patch.object(passkey_ui, "_inspect_passkey_view", return_value=state):
                self.assertFalse(passkey_ui._wait_for_passkey_state(
                    self.driver, target_key="fixture", before_keys={"fixture", "other"},
                    expect_empty=False, attempts=1,
                ))

    def test_logout_click_error_is_uncertain_without_fallback(self):
        state = {
            "loaded": True, "loading": False, "error": False,
            "logout_control": self.control,
        }
        with (
            patch.object(logout_ui, "_wait_for_security_view", return_value=state),
            patch.object(step_up, "capture_action_origin", return_value="fixture-origin") as capture,
            self.assertRaises(cleanup._CleanupError) as error,
        ):
            logout_ui.logout_all(
                self.driver, password="password", totp_secret="NEWTOTP",
                checkpoint=self.checkpoint, removed_count=2,
            )
        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        capture.assert_called_once_with(self.driver, self.control, action="logout")
        self.initial_control_mock.assert_called_once_with(self.driver, "fixture-origin", self.control)
        self.control.click.assert_called_once_with()
        self.driver.execute_script.assert_not_called()
        self.checkpoint.assert_called_once_with("logout_submitted", {
            "passkeys_removed": True, "logout_all_confirmed": False, "removed_count": 2,
        })

    def test_changed_logout_control_after_checkpoint_is_uncertain_without_click(self):
        state = {
            "loaded": True, "loading": False, "error": False,
            "logout_control": self.control,
        }
        events = []
        self.checkpoint.side_effect = lambda _stage, _facts: events.append("checkpoint")

        def reject_changed_control(_driver, _origin, _control):
            events.append("verify")
            return False

        self.initial_control_mock.side_effect = reject_changed_control
        with (
            patch.object(logout_ui, "_wait_for_security_view", return_value=state),
            patch.object(step_up, "capture_action_origin", return_value="fixture-origin") as capture,
            patch.object(step_up, "confirm_current_action") as confirm,
            patch.object(logout_ui, "_wait_for_logged_out_ui") as wait_logged_out,
            self.assertRaises(cleanup._CleanupError) as error,
        ):
            logout_ui.logout_all(
                self.driver, password="password", totp_secret="NEWTOTP",
                checkpoint=self.checkpoint, removed_count=2,
            )

        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        self.assertEqual(events, ["checkpoint", "verify"])
        self.checkpoint.assert_called_once_with("logout_submitted", {
            "passkeys_removed": True, "logout_all_confirmed": False, "removed_count": 2,
        })
        capture.assert_called_once_with(self.driver, self.control, action="logout")
        self.initial_control_mock.assert_called_once_with(self.driver, "fixture-origin", self.control)
        self.control.click.assert_not_called()
        self.driver.execute_script.assert_not_called()
        confirm.assert_not_called()
        wait_logged_out.assert_not_called()


if __name__ == "__main__":
    unittest.main()

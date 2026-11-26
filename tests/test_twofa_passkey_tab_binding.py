"""Offline regressions for passkey postconditions bound to the verified tab."""
from __future__ import annotations

import socket
import unittest
from unittest.mock import Mock, patch

from core import browser_twofa_security_passkeys as passkey_ui
from core import browser_twofa_security_step_up as step_up

_VERIFIED_TAB = "verified-tab"
_OTHER_TAB = "other-tab"
_TARGET = "passkey:target"
_REMAINING = "passkey:remaining"


def _view(*keys, control=None):
    """Build a settled inspector result with the same shape as the Security view."""
    if keys and control is None:
        control = Mock()
    return {
        "loaded": True,
        "loading": False,
        "error": False,
        "ambiguous": False,
        "rows": [{"key": key} for key in keys],
        "empty": not keys,
        "delete_control": control,
        "target_row": object() if keys else None,
        "delete_key": keys[0] if keys else None,
        "target_label": "Fixture Key" if keys else None,
        "opens_menu": False,
    }


class _TabPin:
    def __init__(self, driver):
        self.driver = driver
        self.handle = driver.current_window_handle

    def is_current(self, driver):
        return driver is self.driver and driver.current_window_handle == self.handle


class _TwoTabDriver:
    def __init__(self):
        self.current_window_handle = _VERIFIED_TAB
        self.control = Mock()
        self.views = {
            _VERIFIED_TAB: _view(_TARGET, _REMAINING, control=self.control),
            _OTHER_TAB: _view(_REMAINING),
        }
        self.inspected_tabs = []
        self.switch_on_inspection = None

    def inspect(self):
        if len(self.inspected_tabs) + 1 == self.switch_on_inspection:
            self.current_window_handle = _OTHER_TAB
        self.inspected_tabs.append(self.current_window_handle)
        return self.views[self.current_window_handle]


class TwofaPasskeyTabBindingTests(unittest.TestCase):
    def setUp(self):
        self.driver = _TwoTabDriver()
        self.pin = _TabPin(self.driver)
        self.checkpoint = Mock()
        inspector = patch.object(passkey_ui, "_inspect_passkey_view", side_effect=lambda driver: driver.inspect())
        inspector.start()
        self.addCleanup(inspector.stop)
        sleep = patch.object(passkey_ui.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        for target, name in ((socket.socket, "connect"), (socket.socket, "connect_ex"), (socket, "getaddrinfo")):
            guard = patch.object(target, name, side_effect=AssertionError("unexpected network access"))
            blocked = guard.start()
            self.addCleanup(guard.stop)
            self.addCleanup(blocked.assert_not_called)

    def _stub_browser_action(self):
        for target, name, value in (
            (passkey_ui.selection_ui, "capture_selection", object()),
            (passkey_ui.selection_ui, "verify_selection", True),
            (step_up, "capture_action_origin", object()),
            (step_up, "verify_initial_control", True),
            (step_up, "confirm_current_action", True),
        ):
            stub = patch.object(target, name, return_value=value)
            stub.start()
            self.addCleanup(stub.stop)
        postcondition = patch.object(
            passkey_ui.selection_ui, "inspect_postcondition", side_effect=lambda driver, _selection: driver.inspect(),
        )
        postcondition.start()
        self.addCleanup(postcondition.stop)

    def test_wait_rejects_empty_state_when_inspection_switches_tabs(self):
        self.driver.views[_OTHER_TAB] = _view()
        self.driver.switch_on_inspection = 1

        result = passkey_ui._wait_for_passkey_state(
            self.driver, target_key=None, before_keys=set(), expect_empty=True,
            attempts=1, browser_context=self.pin,
        )

        self.assertFalse(result)
        self.assertEqual(self.driver.inspected_tabs, [_OTHER_TAB])

    def test_wait_rejects_matching_remaining_identity_when_inspection_switches_tabs(self):
        self.driver.switch_on_inspection = 1

        result = passkey_ui._wait_for_passkey_state(
            self.driver, target_key=_TARGET, before_keys={_TARGET, _REMAINING},
            expect_empty=False, attempts=1, browser_context=self.pin,
        )

        self.assertFalse(result)
        self.assertEqual(self.driver.inspected_tabs, [_OTHER_TAB])

    def test_wait_does_not_inspect_a_tab_that_was_already_switched(self):
        self.driver.current_window_handle = _OTHER_TAB

        result = passkey_ui._wait_for_passkey_state(
            self.driver, target_key=_TARGET, before_keys={_TARGET, _REMAINING},
            expect_empty=False, attempts=1, browser_context=self.pin,
        )

        self.assertFalse(result)
        self.assertEqual(self.driver.inspected_tabs, [])

    def test_wait_rejects_replaced_document_on_same_tab(self):
        self.driver.views[_VERIFIED_TAB] = _view()
        selection = object()
        with patch.object(passkey_ui.selection_ui, "inspect_postcondition", return_value=None) as inspect:
            result = passkey_ui._wait_for_passkey_state(
                self.driver, target_key=_TARGET, before_keys={_TARGET}, expect_empty=False,
                attempts=1, browser_context=self.pin, selection=selection,
            )
        self.assertFalse(result)
        inspect.assert_called_once_with(self.driver, selection)
        self.assertEqual(self.driver.inspected_tabs, [])

    def test_wait_accepts_expected_unique_disappearance_in_verified_tab(self):
        cases = (
            ((_REMAINING,), {_TARGET, _REMAINING}, _TARGET, False),
            ((), {_TARGET}, _TARGET, False),
            ((), set(), None, True),
        )
        for keys, before_keys, target_key, expect_empty in cases:
            with self.subTest(keys=keys, expect_empty=expect_empty):
                self.driver.views[_VERIFIED_TAB] = _view(*keys)
                self.assertTrue(passkey_ui._wait_for_passkey_state(
                    self.driver, target_key=target_key, before_keys=before_keys,
                    expect_empty=expect_empty, attempts=1, browser_context=self.pin,
                ))
                self.assertEqual(self.driver.inspected_tabs[-1], _VERIFIED_TAB)

    def test_wait_rejects_wrong_or_nonunique_disappearance_in_verified_tab(self):
        for keys in ((), (_TARGET,), (_REMAINING, _REMAINING), (_REMAINING, "passkey:new")):
            with self.subTest(keys=keys):
                self.driver.views[_VERIFIED_TAB] = _view(*keys)
                self.assertFalse(passkey_ui._wait_for_passkey_state(
                    self.driver, target_key=_TARGET, before_keys={_TARGET, _REMAINING},
                    expect_empty=False, attempts=1, browser_context=self.pin,
                ))

    def test_delete_rejects_matching_postcondition_from_second_tab(self):
        self._stub_browser_action()
        self.driver.switch_on_inspection = 2

        with self.assertRaises(passkey_ui._CleanupError) as error:
            passkey_ui._delete_passkey(
                self.driver, password="fixture-password", totp_secret="fixture-secret",
                checkpoint=self.checkpoint, removed_count=0, browser_context=self.pin,
            )

        self.assertEqual(error.exception.code, "passkey_postcondition_unknown")
        self.assertTrue(error.exception.submitted)
        self.assertEqual(self.driver.inspected_tabs, [_VERIFIED_TAB, _OTHER_TAB])
        self.assertEqual(self.driver.views[_VERIFIED_TAB]["rows"], [{"key": _TARGET}, {"key": _REMAINING}])
        self.driver.control.click.assert_called_once_with()
        self.checkpoint.assert_called_once_with("passkey_submitted", {
            "passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 0,
        })

    def test_remove_all_never_checkpoints_empty_state_from_another_tab(self):
        for switch_on_inspection in (1, 2):
            with self.subTest(switch_on_inspection=switch_on_inspection):
                self.driver = _TwoTabDriver()
                self.pin = _TabPin(self.driver)
                self.driver.views[_VERIFIED_TAB] = _view()
                self.driver.views[_OTHER_TAB] = _view()
                self.driver.switch_on_inspection = switch_on_inspection
                self.checkpoint.reset_mock()

                with self.assertRaises(passkey_ui._CleanupError) as error:
                    passkey_ui.remove_all_passkeys(
                        self.driver, password="fixture-password", totp_secret="fixture-secret",
                        checkpoint=self.checkpoint, progress=None, browser_context=self.pin,
                    )

                self.assertFalse(error.exception.submitted)
                self.assertEqual(self.driver.inspected_tabs[-1], _OTHER_TAB)
                self.checkpoint.assert_not_called()
                self.driver.control.click.assert_not_called()

    def test_remove_all_accepts_confirmed_deletion_in_verified_tab(self):
        self._stub_browser_action()
        self.driver.views[_VERIFIED_TAB] = _view(_TARGET, control=self.driver.control)
        self.driver.control.click.side_effect = lambda: self.driver.views.__setitem__(_VERIFIED_TAB, _view())

        removed = passkey_ui.remove_all_passkeys(
            self.driver, password="fixture-password", totp_secret="fixture-secret",
            checkpoint=self.checkpoint, progress=None, browser_context=self.pin,
        )

        self.assertEqual(removed, 1)
        self.assertTrue(all(tab == _VERIFIED_TAB for tab in self.driver.inspected_tabs))
        self.driver.control.click.assert_called_once_with()
        self.assertEqual([call.args[0] for call in self.checkpoint.call_args_list], [
            "passkey_submitted", "pending", "passkeys_removed",
        ])
        self.assertEqual(self.checkpoint.call_args.args[1], {
            "passkeys_removed": True, "logout_all_confirmed": False, "removed_count": 1,
        })

    def test_remove_all_does_not_checkpoint_deletion_from_another_tab(self):
        self._stub_browser_action()
        self.driver.switch_on_inspection = 3

        with self.assertRaises(passkey_ui._CleanupError) as error:
            passkey_ui.remove_all_passkeys(
                self.driver, password="fixture-password", totp_secret="fixture-secret",
                checkpoint=self.checkpoint, progress=None, browser_context=self.pin,
            )

        self.assertEqual(error.exception.code, "passkey_postcondition_unknown")
        self.assertTrue(error.exception.submitted)
        self.assertEqual(self.driver.inspected_tabs, [_VERIFIED_TAB, _VERIFIED_TAB, _OTHER_TAB])
        self.driver.control.click.assert_called_once_with()
        self.checkpoint.assert_called_once_with("passkey_submitted", {
            "passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 0,
        })


if __name__ == "__main__":
    unittest.main()

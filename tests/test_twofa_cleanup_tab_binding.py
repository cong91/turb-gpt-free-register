"""Offline regressions for security-cleanup tab binding and resume safety."""
from __future__ import annotations

import socket
import time
import unittest
from unittest.mock import Mock, patch

from core import browser_twofa_security_cleanup as cleanup
from core import browser_twofa_security_context as context
from core import browser_twofa_security_logout as logout_ui
from core import browser_twofa_security_passkeys as passkey_ui

_EMPTY = {"loaded": True, "loading": False, "error": False, "ambiguous": False, "rows": [], "empty": True}


class _OfflineDriver:
    def __init__(self, *, page=True):
        self.current_window_handle = "fixture-window"
        self.page = object() if page else None
        self.current_url = "https://chatgpt.com/"
        self.urls = []
        self.on_get = None

    def get(self, url):
        if url not in (cleanup._PASSKEYS_URL, cleanup._SESSIONS_URL):
            raise AssertionError("unexpected navigation")
        self.urls.append(url)
        self.current_url = url
        if self.on_get is not None:
            self.on_get(url)

    def execute_script(self, *_args):
        raise AssertionError("unexpected browser script")


class PinnedBrowserContextTests(unittest.TestCase):
    def test_handles_and_page_identity_are_both_pinned_without_url_binding(self):
        for with_page in (True, False):
            with self.subTest(with_page=with_page):
                driver = _OfflineDriver(page=with_page)
                pinned = context.PinnedBrowserContext(driver)
                driver.current_url = "https://auth.openai.com/login"
                self.assertTrue(pinned.is_current(driver))
                self.assertNotIn("fixture-window", repr(pinned))
                self.assertFalse(pinned.is_current(_OfflineDriver(page=with_page)))
                driver.current_window_handle = "fixture-other"
                self.assertFalse(pinned.is_current(driver))

        driver = _OfflineDriver()
        pinned = context.PinnedBrowserContext(driver)
        driver.page = object()  # CloakBrowser indices can be reused by a different page.
        self.assertFalse(pinned.is_current(driver))

    def test_missing_or_failed_handle_is_never_current(self):
        for handle in (None, ""):
            with self.subTest(handle=handle):
                driver = _OfflineDriver()
                driver.current_window_handle = handle
                self.assertFalse(context.PinnedBrowserContext(driver).is_current(driver))

        class BrokenDriver:
            @property
            def current_window_handle(self):
                raise RuntimeError("sensitive browser details")

        self.assertFalse(context.PinnedBrowserContext(BrokenDriver()).is_current(BrokenDriver()))

    def test_page_property_errors_fail_closed(self):
        class BrokenPageDriver:
            current_window_handle = "fixture-window"

            @property
            def page(self):
                raise AttributeError("sensitive browser details")

        driver = BrokenPageDriver()
        self.assertFalse(context.PinnedBrowserContext(driver).is_current(driver))

    def test_handle_failure_after_capture_fails_closed(self):
        class FlakyDriver(_OfflineDriver):
            @property
            def current_window_handle(self):
                if self.broken:
                    raise RuntimeError("sensitive browser details")
                return self.handle

            @current_window_handle.setter
            def current_window_handle(self, value):
                self.handle = value

        driver = FlakyDriver()
        driver.broken = False
        pinned = context.PinnedBrowserContext(driver)
        driver.broken = True
        self.assertFalse(pinned.is_current(driver))


class PinnedSecurityViewWaitTests(unittest.TestCase):
    def test_wait_checks_context_before_and_after_every_poll(self):
        for switch_when in ("before", "during", "between"):
            with self.subTest(switch_when=switch_when):
                driver = _OfflineDriver()
                pinned = context.PinnedBrowserContext(driver)
                inspect = Mock(return_value={"loaded": False, "loading": True})
                if switch_when == "before":
                    driver.page = object()
                elif switch_when == "during":
                    def switch(_driver):
                        _driver.page = object()
                        return dict(_EMPTY)
                    inspect.side_effect = switch
                with (
                    patch.object(context.time, "sleep") as sleep,
                    self.assertRaises(context._CleanupError) as error,
                ):
                    if switch_when == "between":
                        sleep.side_effect = lambda *_args, driver=driver: setattr(driver, "page", object())
                    context._wait_for_security_view(inspect, driver, browser_context=pinned)
                self.assertEqual(error.exception.code, "identity_verification_failed")
                self.assertEqual(inspect.call_count, 0 if switch_when == "before" else 1)

    def test_wait_does_not_accept_state_if_context_read_raises(self):
        driver = _OfflineDriver()
        pin = Mock()
        pin.is_current.side_effect = [True, RuntimeError("sensitive browser details")]
        inspect = Mock(return_value=dict(_EMPTY))
        with self.assertRaises(context._CleanupError) as error:
            context._wait_for_security_view(inspect, driver, browser_context=pin)
        self.assertEqual(error.exception.code, "identity_verification_failed")
        inspect.assert_called_once_with(driver)


class TwofaCleanupTabBindingTests(unittest.TestCase):
    def setUp(self):
        self.driver = _OfflineDriver()
        self.checkpoint = Mock()
        self.real_identity = cleanup._verify_active_identity
        self.identity = self.enterContext(patch.object(cleanup, "_verify_active_identity"))
        self.remove = self.enterContext(patch.object(passkey_ui, "remove_all_passkeys"))
        self.logout = self.enterContext(patch.object(logout_ui, "logout_all"))
        self.inspect = self.enterContext(patch.object(passkey_ui, "_inspect_passkey_view", return_value=dict(_EMPTY)))
        self.enterContext(patch.object(time, "sleep"))
        for target, name in ((socket.socket, "connect"), (socket.socket, "connect_ex"), (socket, "getaddrinfo")):
            network = self.enterContext(patch.object(target, name, side_effect=AssertionError("unexpected network")))
            self.addCleanup(network.assert_not_called)

    def run_cleanup(self, *, resume_stage="pending"):
        return cleanup.run_twofa_security_cleanup(
            self.driver, expected_email="owner@example.invalid", password="fixture-password",
            totp_secret="fixture-secret", resume_stage=resume_stage, checkpoint=self.checkpoint,
        )

    def assert_blocked(self, result, *, status="failed", passkeys_removed=False):
        self.assertEqual(result["status"], status)
        self.assertIs(result["passkeys_removed"], passkeys_removed)
        self.assertFalse(result["logout_all_confirmed"])
        self.assertFalse(result["retryable"])
        self.assertNotIn("fixture-password", repr(result))
        self.assertNotIn("fixture-window", repr(result))

    def test_real_identity_read_switching_tab_is_rejected(self):
        self.identity.side_effect = self.real_identity
        with patch.object(cleanup.browser_chatgpt_session, "_read_session_via_page") as read:
            def switch(*_args):
                self.driver.current_window_handle = "fixture-other"
                return {"user": {"email": "owner@example.invalid"}, "accessToken": "fixture"}
            read.side_effect = switch
            result = self.run_cleanup()
        self.assert_blocked(result)
        self.assertEqual(self.driver.urls, [])
        self.remove.assert_not_called()
        self.logout.assert_not_called()

    def test_tab_change_after_identity_blocks_navigation_and_actions(self):
        self.identity.side_effect = lambda *_args: setattr(self.driver, "current_window_handle", "fixture-other")
        result = self.run_cleanup()
        self.assert_blocked(result)
        self.assertEqual(self.driver.urls, [])
        self.remove.assert_not_called()
        self.logout.assert_not_called()
        self.checkpoint.assert_not_called()

    def test_real_identity_is_rechecked_on_each_security_view(self):
        self.identity.side_effect = self.real_identity
        session = {"user": {"email": "owner@example.invalid"}, "accessToken": "fixture"}
        with patch.object(cleanup.browser_chatgpt_session, "_read_session_via_page", return_value=session) as read:
            result = self.run_cleanup()
        self.assertEqual(result["status"], "complete")
        self.assertEqual([call.args[1] for call in read.call_args_list], [
            "https://chatgpt.com/", cleanup._PASSKEYS_URL, cleanup._SESSIONS_URL, cleanup._SESSIONS_URL,
        ])
        self.assertTrue(all(call.args[0] is self.driver for call in read.call_args_list))

    def test_same_tab_identity_change_after_passkey_navigation_blocks_actions(self):
        def verify(driver, _email):
            if driver.current_url == cleanup._PASSKEYS_URL:
                raise RuntimeError("mismatched identity with sensitive details")
        self.identity.side_effect = verify
        result = self.run_cleanup()
        self.assert_blocked(result)
        self.assertEqual(result["error"], "identity_verification_failed")
        self.assertEqual(self.driver.urls, [cleanup._PASSKEYS_URL])
        self.remove.assert_not_called()
        self.logout.assert_not_called()
        self.checkpoint.assert_not_called()

    def test_same_tab_identity_change_before_logout_blocks_action(self):
        def verify(driver, _email):
            if driver.current_url == cleanup._SESSIONS_URL:
                raise RuntimeError("mismatched identity with sensitive details")
        self.identity.side_effect = verify
        result = self.run_cleanup(resume_stage="passkeys_removed")
        self.assert_blocked(result, passkeys_removed=True)
        self.assertEqual(result["error"], "identity_verification_failed")
        self.assertEqual(self.inspect.call_count, 2)
        self.remove.assert_not_called()
        self.logout.assert_not_called()
        self.checkpoint.assert_not_called()

    def test_tab_change_during_passkey_navigation_blocks_actions(self):
        for kind in ("handle", "page", "exception"):
            with self.subTest(kind=kind):
                self.driver = _OfflineDriver()
                self.identity.reset_mock()
                self.remove.reset_mock()
                self.logout.reset_mock()
                def navigate(_url, kind=kind):
                    if kind == "page":
                        self.driver.page = object()
                    else:
                        self.driver.current_window_handle = "fixture-other"
                    if kind == "exception":
                        raise RuntimeError("sensitive browser details")
                self.driver.on_get = navigate
                result = self.run_cleanup()
                self.assert_blocked(result)
                self.remove.assert_not_called()
                self.logout.assert_not_called()
                self.checkpoint.assert_not_called()

    def test_tab_change_during_sessions_navigation_after_intent_is_uncertain(self):
        def remove(_driver, *, checkpoint, browser_context, **_kwargs):
            self.assertTrue(browser_context.is_current(self.driver))
            checkpoint("passkey_submitted", {"passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 0})
            checkpoint("passkeys_removed", {"passkeys_removed": True, "logout_all_confirmed": False, "removed_count": 1})
            return 1
        self.remove.side_effect = remove
        self.driver.on_get = lambda url: setattr(self.driver, "page", object()) if url == cleanup._SESSIONS_URL else None
        result = self.run_cleanup()
        self.assert_blocked(result, status="uncertain", passkeys_removed=True)
        self.assertEqual(result["error"], "action_uncertain")
        self.logout.assert_not_called()
        self.assertEqual([call.args[0] for call in self.checkpoint.call_args_list], ["passkey_submitted", "passkeys_removed"])

    def test_resume_rejects_nonempty_and_unsettled_passkey_states_without_checkpoint(self):
        bad_states = (
            {**_EMPTY, "rows": [{"key": "fixture"}], "empty": False},
            {**_EMPTY, "loaded": False}, {**_EMPTY, "loading": True},
            {**_EMPTY, "error": True}, {**_EMPTY, "ambiguous": True},
            {**_EMPTY, "ambiguous": None}, {key: value for key, value in _EMPTY.items() if key != "ambiguous"},
            {**_EMPTY, "rows": None}, {**_EMPTY, "rows": ()},
        )
        for bad in bad_states:
            for first_bad in (True, False):
                with self.subTest(bad=bad, first_bad=first_bad):
                    self.driver = _OfflineDriver()
                    self.inspect.reset_mock(side_effect=True)
                    self.inspect.side_effect = [bad] if first_bad else [dict(_EMPTY), bad]
                    result = self.run_cleanup(resume_stage="passkeys_removed")
                    self.assert_blocked(result)
                    self.assertEqual(result["error"], "passkey_state_unknown")
                    self.assertEqual(self.driver.urls, [cleanup._PASSKEYS_URL])
                    self.assertEqual(self.inspect.call_count, 1 if first_bad else 2)
                    self.remove.assert_not_called()
                    self.logout.assert_not_called()
                    self.checkpoint.assert_not_called()

    def test_tab_change_during_resume_inspection_blocks_logout(self):
        def inspect(_driver):
            self.driver.page = object()
            return dict(_EMPTY)
        self.inspect.side_effect = inspect
        result = self.run_cleanup(resume_stage="passkeys_removed")
        self.assert_blocked(result)
        self.remove.assert_not_called()
        self.logout.assert_not_called()
        self.checkpoint.assert_not_called()

    def test_empty_resume_checks_twice_and_passes_same_pin_to_logout(self):
        def logout(_driver, *, checkpoint, browser_context, **_kwargs):
            self.assertTrue(browser_context.is_current(self.driver))
            checkpoint("logout_submitted", {"passkeys_removed": True, "logout_all_confirmed": False, "removed_count": 0})
            self.driver.current_url = "https://auth.openai.com/login"
            self.assertTrue(browser_context.is_current(self.driver))
        self.logout.side_effect = logout
        result = self.run_cleanup(resume_stage="passkeys_removed")
        self.assertEqual(result["status"], "complete")
        self.assertTrue(result["passkeys_removed"])
        self.assertTrue(result["logout_all_confirmed"])
        self.assertEqual(self.inspect.call_count, 2)
        self.assertEqual(self.driver.urls, [cleanup._PASSKEYS_URL, cleanup._SESSIONS_URL])
        self.assertEqual([call.args[0] for call in self.checkpoint.call_args_list], ["logout_submitted", "complete"])
        self.remove.assert_not_called()

    def test_pending_cleanup_passes_identical_pin_to_both_actions(self):
        pins = []

        def remove(_driver, *, browser_context, **_kwargs):
            pins.append(browser_context)
            return 0

        def logout(_driver, *, browser_context, **_kwargs):
            pins.append(browser_context)

        self.remove.side_effect = remove
        self.logout.side_effect = logout
        self.assertEqual(self.run_cleanup()["status"], "complete")
        self.assertEqual(len(pins), 2)
        self.assertIs(pins[0], pins[1])
        self.assertTrue(pins[0].is_current(self.driver))

    def test_checkpoint_failure_still_propagates_before_click(self):
        click = Mock()

        def remove(_driver, *, checkpoint, **_kwargs):
            context._checkpoint(
                checkpoint, "passkey_submitted", passkeys_removed=False,
                logout_all_confirmed=False, removed_count=0,
            )
            click()

        self.remove.side_effect = remove
        self.checkpoint.side_effect = RuntimeError("persistence unavailable")
        with self.assertRaisesRegex(RuntimeError, "persistence unavailable"):
            self.run_cleanup()
        click.assert_not_called()
        self.logout.assert_not_called()

    def test_checkpoint_tab_change_after_intent_blocks_interaction(self):
        click = Mock()
        def remove(_driver, *, checkpoint, browser_context, **_kwargs):
            self.assertTrue(browser_context.is_current(self.driver))
            checkpoint("passkey_submitted", {"passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 0})
            click()
        self.remove.side_effect = remove
        self.checkpoint.side_effect = lambda *_args: setattr(self.driver, "page", object())
        result = self.run_cleanup()
        self.assert_blocked(result, status="uncertain")
        self.assertEqual(result["error"], "action_uncertain")
        click.assert_not_called()
        self.logout.assert_not_called()
        self.assertEqual([call.args[0] for call in self.checkpoint.call_args_list], ["passkey_submitted"])

    def test_tab_change_after_logout_submission_never_completes(self):
        def logout(_driver, *, checkpoint, browser_context, **_kwargs):
            self.assertTrue(browser_context.is_current(self.driver))
            checkpoint("logout_submitted", {"passkeys_removed": True, "logout_all_confirmed": False, "removed_count": 0})
            self.driver.current_window_handle = "fixture-other"
        self.logout.side_effect = logout
        result = self.run_cleanup(resume_stage="passkeys_removed")
        self.assert_blocked(result, status="uncertain", passkeys_removed=True)
        self.assertEqual(result["error"], "action_uncertain")
        self.assertEqual([call.args[0] for call in self.checkpoint.call_args_list], ["logout_submitted"])


if __name__ == "__main__":
    unittest.main()

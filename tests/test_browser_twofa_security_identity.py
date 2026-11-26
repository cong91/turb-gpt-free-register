"""Identity must be checked on the trusted active browser tab."""
from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from core import browser_twofa_security_cleanup as cleanup


class SecurityCleanupIdentityTests(unittest.TestCase):
    def setUp(self):
        self.driver = Mock()
        self.driver.current_url = "https://chatgpt.com/settings/security?view=passkeys"
        self.driver.current_window_handle = "synthetic-active"
        self.session = {"user": {"email": "owner@example.invalid"}, "accessToken": "synthetic"}

    def test_matching_identity_reads_only_current_trusted_tab(self):
        with patch.object(cleanup.browser_chatgpt_session, "_read_session_via_page", return_value=self.session) as read:
            cleanup._verify_active_identity(self.driver, "OWNER@example.invalid")
        self.assertIs(read.call_args.args[0], self.driver)
        self.assertEqual(read.call_args.args[1], self.driver.current_url)
        self.driver.get.assert_not_called()
        self.driver.switch_to.new_window.assert_not_called()
        self.driver.switch_to.window.assert_not_called()

    def test_untrusted_tab_is_rejected_before_any_session_read(self):
        for url in (
            "https://chatgpt.com.evil.invalid/settings",
            "http://chatgpt.com/settings",
            "https://auth.openai.com/login",
            "https://user@chatgpt.com/settings",
            "https://chatgpt.com:444/settings",
        ):
            with self.subTest(url=url):
                self.driver.current_url = url
                with (
                    patch.object(cleanup.browser_chatgpt_session, "_read_session_via_page") as read,
                    self.assertRaises(cleanup._CleanupError),
                ):
                    cleanup._verify_active_identity(self.driver, "owner@example.invalid")
                read.assert_not_called()
                self.driver.get.assert_not_called()

    def test_redirect_or_tab_switch_during_read_fails_closed(self):
        for change in ("url", "window"):
            with self.subTest(change=change):
                self.setUp()
                def read(*_args, **_kwargs):
                    if change == "url":
                        self.driver.current_url = "https://evil.invalid/"
                    else:
                        self.driver.current_window_handle = "synthetic-other"
                    return self.session
                with (
                    patch.object(cleanup.browser_chatgpt_session, "_read_session_via_page", side_effect=read),
                    self.assertRaises(cleanup._CleanupError),
                ):
                    cleanup._verify_active_identity(self.driver, "owner@example.invalid")
                self.driver.switch_to.new_window.assert_not_called()

    def test_missing_token_or_mismatched_identity_fails(self):
        for session in ({}, {"user": {"email": "wrong@example.invalid"}, "accessToken": "synthetic"}):
            with self.subTest(kind=bool(session)):
                with (
                    patch.object(cleanup.browser_chatgpt_session, "_read_session_via_page", return_value=session),
                    self.assertRaises(cleanup._CleanupError),
                ):
                    cleanup._verify_active_identity(self.driver, "owner@example.invalid")


if __name__ == "__main__":
    unittest.main()

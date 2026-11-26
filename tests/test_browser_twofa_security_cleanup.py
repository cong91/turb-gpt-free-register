from __future__ import annotations

import json
import shutil
import socket
import subprocess
import unittest
from unittest.mock import Mock, patch

from core import browser_twofa_security_cleanup as cleanup
from core import browser_twofa_security_logout as logout_ui
from core import browser_twofa_security_passkeys as passkey_ui
from core import browser_twofa_security_step_up as step_up


class _FakeElement:
    def __init__(self, label: str = "", on_click=None, *, displayed: bool = True, enabled: bool = True):
        self.text = label
        self._on_click = on_click
        self._displayed = displayed
        self._enabled = enabled
        self.clicks = 0

    def click(self):
        self.clicks += 1
        if self._on_click is not None:
            self._on_click()

    def is_displayed(self):
        return self._displayed

    def is_enabled(self):
        return self._enabled

    def get_attribute(self, _name):
        pass


class _FakeDriver:
    def __init__(self):
        self.current_url = "https://chatgpt.com/"
        self.current_window_handle = "fixture-window"
        self.page = None
        self.urls: list[str] = []
        self.scripts: list[str] = []
        self.passkey_clicks = 0
        self.logout_clicks = 0

    def get(self, url: str):
        self.urls.append(url)
        self.current_url = url

    def execute_script(self, script: str, *_args):
        self.scripts.append(script)


class BrowserTwofaSecurityCleanupTests(unittest.TestCase):
    def setUp(self):
        self.driver = _FakeDriver()
        self.identity = patch.object(cleanup, "_verify_active_identity")
        self.identity_mock = self.identity.start()
        self.addCleanup(self.identity.stop)
        self.network = patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network"))
        self.network_mock = self.network.start()
        self.addCleanup(self.network.stop)
        self.addCleanup(self.network_mock.assert_not_called)
        self.passkey_selection = object()
        self.selection_capture = patch.object(
            passkey_ui.selection_ui, "capture_selection", return_value=self.passkey_selection,
        )
        self.selection_capture_mock = self.selection_capture.start()
        self.addCleanup(self.selection_capture.stop)
        self.selection_bind_menu = patch.object(
            passkey_ui.selection_ui, "bind_menu", return_value=True,
        )
        self.selection_bind_menu_mock = self.selection_bind_menu.start()
        self.addCleanup(self.selection_bind_menu.stop)
        self.selection_verify = patch.object(
            passkey_ui.selection_ui, "verify_selection", return_value=True,
        )
        self.selection_verify_mock = self.selection_verify.start()
        self.addCleanup(self.selection_verify.stop)
        self.inspect_postcondition = patch.object(
            passkey_ui.selection_ui, "inspect_postcondition",
            side_effect=lambda driver, _selection: passkey_ui._inspect_passkey_view(driver),
        )
        self.inspect_postcondition_mock = self.inspect_postcondition.start()
        self.addCleanup(self.inspect_postcondition.stop)
        self.initial_control = patch.object(step_up, "verify_initial_control", return_value=True)
        self.initial_control_mock = self.initial_control.start()
        self.addCleanup(self.initial_control.stop)
        self.action_origin = patch.object(step_up, "capture_action_origin", return_value="fixture-origin")
        self.action_origin_mock = self.action_origin.start()
        self.addCleanup(self.action_origin.stop)

    def test_public_contract_has_only_safe_result_fields(self):
        result = cleanup.run_twofa_security_cleanup(
            self.driver,
            expected_email="owner@example.invalid",
            password="fixture-password",
            totp_secret="JBSWY3DPEHPK3PXP",
            checkpoint=Mock(),
            resume_stage="passkey_submitted",
        )

        self.assertEqual(
            set(result),
            {
                "status",
                "passkeys_removed",
                "logout_all_confirmed",
                "removed_count",
                "error",
                "retryable",
            },
        )
        self.assertEqual(result["status"], "uncertain")
        self.assertFalse(result["retryable"])
        self.identity_mock.assert_called_once_with(self.driver, "owner@example.invalid")
        self.assertEqual(self.driver.urls, [])

    def test_dom_cleanup_scripts_do_not_call_cleanup_apis(self):
        scripts = (
            passkey_ui._PASSKEY_VIEW_SCRIPT,
            logout_ui._SESSIONS_VIEW_SCRIPT,
            step_up._STEP_UP_SCRIPT,
            logout_ui._LOGGED_OUT_SCRIPT,
        )
        source = "\n".join(scripts).lower()
        self.assertNotRegex(source, r"\b(?:fetch|sendbeacon)\s*\(")
        self.assertNotRegex(source, r"\bnew\s+xmlhttprequest\s*\(")
        self.assertNotIn("/backend-api/", source)
        self.assertNotIn("/auth/logout", source)

    def test_identity_mismatch_fails_closed_without_browser_mutation(self):
        self.identity_mock.side_effect = RuntimeError("account mismatch fixture-password JBSWY3DPEHPK3PXP")
        checkpoint = Mock()

        result = cleanup.run_twofa_security_cleanup(
            self.driver,
            expected_email="owner@example.invalid",
            password="fixture-password",
            totp_secret="JBSWY3DPEHPK3PXP",
            checkpoint=checkpoint,
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "identity_verification_failed")
        self.assertFalse(result["retryable"])
        checkpoint.assert_not_called()
        self.assertEqual(self.driver.urls, [])
        self.assertEqual(self.driver.scripts, [])

    def test_missing_checkpoint_does_not_click_passkey(self):
        control = _FakeElement("Remove passkey", on_click=lambda: setattr(self.driver, "passkey_clicks", 1))
        with patch.object(
            passkey_ui,
            "_inspect_passkey_view",
            return_value={
                "loaded": True,
                "loading": False,
                "error": False,
                "ambiguous": False,
                "rows": [{"key": "passkey:row-a"}],
                "empty": False,
                "delete_control": control,
                "delete_key": "passkey:row-a",
                "target_label": "Fixture Key",
            },
        ):
            result = cleanup.run_twofa_security_cleanup(
                self.driver,
                expected_email="owner@example.invalid",
                password="fixture-password",
                totp_secret="JBSWY3DPEHPK3PXP",
            )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "checkpoint_required")
        self.assertEqual(self.driver.passkey_clicks, 0)
        self.assertEqual(control.clicks, 0)

    def test_checkpoint_exception_propagates_before_passkey_click(self):
        control = _FakeElement("Remove passkey", on_click=lambda: setattr(self.driver, "passkey_clicks", 1))
        checkpoint = Mock(side_effect=RuntimeError("persistence unavailable"))
        with patch.object(
            passkey_ui,
            "_inspect_passkey_view",
            return_value={
                "loaded": True,
                "loading": False,
                "error": False,
                "ambiguous": False,
                "rows": [{"key": "passkey:row-a"}],
                "empty": False,
                "delete_control": control,
                "delete_key": "passkey:row-a",
                "target_label": "Fixture Key",
            },
        ), self.assertRaisesRegex(RuntimeError, "persistence unavailable"):
            cleanup.run_twofa_security_cleanup(
                self.driver,
                expected_email="owner@example.invalid",
                password="fixture-password",
                totp_secret="JBSWY3DPEHPK3PXP",
                checkpoint=checkpoint,
            )

        self.assertEqual(control.clicks, 0)
        self.assertEqual(self.driver.passkey_clicks, 0)

    def test_loaded_page_with_no_rows_skips_deletion_and_continues_to_logout(self):
        logout = _FakeElement("Log out all devices")
        checkpoint = Mock()
        empty_state = {
            "loaded": True,
            "loading": False,
            "error": False,
            "ambiguous": False,
            "rows": [],
            "empty": True,
            "delete_control": None,
            "delete_key": None,
        }
        sessions_state = {
            "loaded": True,
            "loading": False,
            "error": False,
            "logout_control": logout,
            "logged_out": False,
        }
        with (
            patch.object(passkey_ui, "_inspect_passkey_view", return_value=empty_state),
            patch.object(logout_ui, "_inspect_sessions_view", return_value=sessions_state),
            patch.object(step_up, "confirm_current_action", return_value=True),
            patch.object(logout_ui, "_wait_for_logged_out_ui", return_value=True),
        ):
            result = cleanup.run_twofa_security_cleanup(
                self.driver,
                expected_email="owner@example.invalid",
                password="fixture-password",
                totp_secret="JBSWY3DPEHPK3PXP",
                checkpoint=checkpoint,
            )

        self.assertEqual(result["status"], "complete")
        self.assertTrue(result["passkeys_removed"])
        self.assertTrue(result["logout_all_confirmed"])
        self.assertEqual(result["removed_count"], 0)
        self.assertEqual(self.driver.urls, [
            "https://chatgpt.com/settings/security?view=passkeys",
            "https://chatgpt.com/settings/security?view=sessions",
        ])
        self.assertEqual([call.args[0] for call in checkpoint.call_args_list], [
            "passkeys_removed", "logout_submitted", "complete",
        ])

    def test_passkeys_are_removed_sequentially_then_logout_uses_real_ui(self):
        events: list[tuple[str, object]] = []
        rows = ["row-a", "row-b"]
        labels = {"row-a": "Fixture Key", "row-b": "Fixture Key 2"}
        controls: dict[str, _FakeElement] = {}

        def inspect_passkeys(_driver):
            if not rows:
                return {
                    "loaded": True,
                    "loading": False,
                    "error": False,
                    "ambiguous": False,
                    "rows": [],
                    "empty": True,
                    "delete_control": None,
                    "delete_key": None,
                }
            key = rows[0]
            control = controls.setdefault(
                key,
                _FakeElement("Remove passkey", on_click=lambda key=key: rows.remove(key)),
            )
            return {
                "loaded": True,
                "loading": False,
                "error": False,
                "ambiguous": False,
                "rows": [{"key": f"passkey:{item}"} for item in rows],
                "empty": False,
                "delete_control": control,
                "delete_key": f"passkey:{key}",
                "target_label": labels[key],
            }

        def inspect_sessions(_driver):
            logout = _FakeElement("Log out all devices", on_click=lambda: events.append(("logout_click", None)))
            return {
                "loaded": True,
                "loading": False,
                "error": False,
                "logout_control": logout,
                "logged_out": False,
            }

        def checkpoint(stage, facts):
            events.append((stage, dict(facts)))

        def confirm(_driver, *, password, totp_secret, origin_token, **_kwargs):
            self.assertEqual(password, "fixture-password")
            self.assertEqual(totp_secret, "JBSWY3DPEHPK3PXP")
            self.assertEqual(origin_token, "fixture-origin")
            return True

        with (
            patch.object(passkey_ui, "_inspect_passkey_view", side_effect=inspect_passkeys),
            patch.object(logout_ui, "_inspect_sessions_view", side_effect=inspect_sessions),
            patch.object(step_up, "capture_action_origin", return_value="fixture-origin") as capture,
            patch.object(step_up, "confirm_current_action", side_effect=confirm),
            patch.object(step_up, "verify_initial_control", return_value=True),
            patch.object(logout_ui, "_wait_for_logged_out_ui", return_value=True),
        ):
            result = cleanup.run_twofa_security_cleanup(
                self.driver,
                expected_email="owner@example.invalid",
                password="fixture-password",
                totp_secret="JBSWY3DPEHPK3PXP",
                checkpoint=checkpoint,
            )

        self.assertEqual(result["status"], "complete")
        self.assertIs(result["passkeys_removed"], True)
        self.assertIs(result["logout_all_confirmed"], True)
        self.assertEqual(result["removed_count"], 2)
        stages = [item[0] for item in events if item[0] != "logout_click"]
        self.assertEqual(
            stages,
            ["passkey_submitted", "pending", "passkey_submitted", "pending", "passkeys_removed", "logout_submitted", "complete"],
        )
        self.assertEqual(self.driver.urls, [
            "https://chatgpt.com/settings/security?view=passkeys",
            "https://chatgpt.com/settings/security?view=sessions",
        ])
        self.assertEqual([controls[key].clicks for key in ("row-a", "row-b")], [1, 1])
        self.assertEqual(capture.call_count, 3)
        self.assertEqual(capture.call_args_list[0], unittest.mock.call(
            self.driver, controls["row-a"], action="passkey", target_label="Fixture Key",
        ))
        self.assertEqual(capture.call_args_list[1], unittest.mock.call(
            self.driver, controls["row-b"], action="passkey", target_label="Fixture Key 2",
        ))
        self.assertEqual(capture.call_args_list[2], unittest.mock.call(
            self.driver, unittest.mock.ANY, action="logout",
        ))
        self.assertEqual(self.selection_capture_mock.call_args_list[0].kwargs, {
            "key": "passkey:row-a", "label": "Fixture Key", "keys": {"passkey:row-a", "passkey:row-b"},
        })
        self.assertEqual(self.selection_capture_mock.call_args_list[1].kwargs, {
            "key": "passkey:row-b", "label": "Fixture Key 2", "keys": {"passkey:row-b"},
        })

    def test_passkeys_removed_resume_skips_deletion_but_still_identity_checks_and_logs_out(self):
        checkpoint = Mock()
        logout = _FakeElement("Log out all devices")
        empty = {
            "loaded": True, "loading": False, "error": False, "ambiguous": False,
            "rows": [], "empty": True,
        }
        identity_urls = []
        self.identity_mock.side_effect = lambda driver, _email: identity_urls.append(driver.current_url)
        with (
            patch.object(cleanup.time, "sleep"),
            patch.object(logout_ui, "_inspect_sessions_view", return_value={
                "loaded": True,
                "loading": False,
                "error": False,
                "logout_control": logout,
                "logged_out": False,
            }),
            patch.object(step_up, "capture_action_origin", return_value="fixture-origin") as capture,
            patch.object(step_up, "confirm_current_action", return_value=True) as confirm,
            patch.object(logout_ui, "_wait_for_logged_out_ui", return_value=True),
            patch.object(passkey_ui, "_inspect_passkey_view", side_effect=[empty, empty]) as inspect_passkeys,
            patch.object(passkey_ui, "_delete_passkey") as delete_passkey,
        ):
            result = cleanup.run_twofa_security_cleanup(
                self.driver,
                expected_email="owner@example.invalid",
                password="fixture-password",
                totp_secret="JBSWY3DPEHPK3PXP",
                resume_stage="passkeys_removed",
                checkpoint=checkpoint,
            )

        self.assertEqual(result["status"], "complete")
        self.assertTrue(result["passkeys_removed"])
        self.assertTrue(result["logout_all_confirmed"])
        self.assertEqual(self.identity_mock.call_args_list, [
            unittest.mock.call(self.driver, "owner@example.invalid"),
        ] * 4)
        self.assertEqual(identity_urls, [
            "https://chatgpt.com/",
            "https://chatgpt.com/settings/security?view=passkeys",
            "https://chatgpt.com/settings/security?view=sessions",
            "https://chatgpt.com/settings/security?view=sessions",
        ])
        self.assertEqual(inspect_passkeys.call_args_list, [
            unittest.mock.call(self.driver), unittest.mock.call(self.driver),
        ])
        delete_passkey.assert_not_called()
        self.assertEqual(self.driver.urls, [
            "https://chatgpt.com/settings/security?view=passkeys",
            "https://chatgpt.com/settings/security?view=sessions",
        ])
        self.assertEqual([call.args[0] for call in checkpoint.call_args_list], ["logout_submitted", "complete"])
        capture.assert_called_once_with(self.driver, logout, action="logout")
        self.assertEqual(confirm.call_args.kwargs["origin_token"], "fixture-origin")
        self.assertEqual(logout.clicks, 1)

    def test_passkeys_removed_resume_rejects_zero_rows_without_empty_evidence(self):
        empty = {
            "loaded": True, "loading": False, "error": False, "ambiguous": False,
            "rows": [], "empty": False,
        }
        logout = _FakeElement("Log out all devices")
        checkpoint = Mock()
        with (
            patch.object(cleanup.time, "sleep"),
            patch.object(passkey_ui, "_inspect_passkey_view", side_effect=[empty, empty]),
            patch.object(logout_ui, "_inspect_sessions_view", return_value={
                "loaded": True,
                "loading": False,
                "error": False,
                "logout_control": logout,
                "logged_out": False,
            }),
            patch.object(step_up, "confirm_current_action", return_value=True),
            patch.object(logout_ui, "_wait_for_logged_out_ui", return_value=True),
        ):
            result = cleanup.run_twofa_security_cleanup(
                self.driver,
                expected_email="owner@example.invalid",
                password="fixture-password",
                totp_secret="JBSWY3DPEHPK3PXP",
                resume_stage="passkeys_removed",
                checkpoint=checkpoint,
            )

        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["passkeys_removed"])
        self.assertFalse(result["logout_all_confirmed"])
        self.assertEqual(result["removed_count"], 0)
        self.assertEqual(self.driver.urls, ["https://chatgpt.com/settings/security?view=passkeys"])
        checkpoint.assert_not_called()

    def test_passkeys_removed_resume_stops_if_second_empty_check_changes(self):
        empty = {
            "loaded": True, "loading": False, "error": False, "ambiguous": False,
            "rows": [], "empty": True,
        }
        changed_states = (
            {**empty, "rows": [{"key": "passkey:new"}], "empty": False},
            {**empty, "ambiguous": True},
            {**empty, "loading": True},
        )
        for changed in changed_states:
            with self.subTest(changed=changed):
                self.driver.urls.clear()
                checkpoint = Mock()
                with (
                    patch.object(cleanup.time, "sleep"),
                    patch.object(passkey_ui, "_inspect_passkey_view", side_effect=[empty, changed]) as inspect,
                    patch.object(passkey_ui, "_delete_passkey") as delete,
                    patch.object(logout_ui, "logout_all") as logout,
                ):
                    result = cleanup.run_twofa_security_cleanup(
                        self.driver,
                        expected_email="owner@example.invalid",
                        password="fixture-password",
                        totp_secret="JBSWY3DPEHPK3PXP",
                        resume_stage="passkeys_removed",
                        checkpoint=checkpoint,
                    )
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["error"], "passkey_state_unknown")
                self.assertFalse(result["retryable"])
                self.assertFalse(result["logout_all_confirmed"])
                self.assertEqual(inspect.call_count, 2)
                self.assertEqual(self.driver.urls, ["https://chatgpt.com/settings/security?view=passkeys"])
                checkpoint.assert_not_called()
                delete.assert_not_called()
                logout.assert_not_called()

    def test_logout_submitted_resume_is_uncertain_and_never_repeats_logout(self):
        with patch.object(logout_ui, "_inspect_sessions_view") as inspect_sessions:
            result = cleanup.run_twofa_security_cleanup(
                self.driver,
                expected_email="owner@example.invalid",
                password="fixture-password",
                totp_secret="JBSWY3DPEHPK3PXP",
                resume_stage="logout_submitted",
                checkpoint=Mock(),
            )

        self.assertEqual(result["status"], "uncertain")
        self.assertFalse(result["retryable"])
        self.assertFalse(result["logout_all_confirmed"])
        inspect_sessions.assert_not_called()
        self.assertEqual(self.driver.urls, [])

    def test_logout_checkpoint_failure_propagates_before_logout_click(self):
        logout = _FakeElement("Log out all devices")
        checkpoint = Mock(side_effect=[None, RuntimeError("logout checkpoint unavailable")])
        with (
            patch.object(passkey_ui, "_inspect_passkey_view", return_value={
                "loaded": True,
                "loading": False,
                "error": False,
                "ambiguous": False,
                "rows": [],
                "empty": True,
                "delete_control": None,
                "delete_key": None,
            }),
            patch.object(logout_ui, "_inspect_sessions_view", return_value={
                "loaded": True,
                "loading": False,
                "error": False,
                "logout_control": logout,
                "logged_out": False,
            }),
            self.assertRaisesRegex(RuntimeError, "logout checkpoint unavailable"),
        ):
            cleanup.run_twofa_security_cleanup(
                self.driver,
                expected_email="owner@example.invalid",
                password="fixture-password",
                totp_secret="JBSWY3DPEHPK3PXP",
                checkpoint=checkpoint,
            )

        self.assertEqual(logout.clicks, 0)
        self.assertEqual(
            [call.args[0] for call in checkpoint.call_args_list],
            ["passkeys_removed", "logout_submitted"],
        )

    def test_missing_or_timed_out_confirmation_never_uses_guest_page_as_proof(self):
        for code in ("confirmation_missing", "step_up_timeout"):
            with self.subTest(code=code):
                logout = _FakeElement(
                    "Log out all devices",
                    on_click=lambda: setattr(self.driver, "current_url", "https://chatgpt.com/"),
                )
                checkpoint = Mock()
                with (
                    patch.object(passkey_ui, "_inspect_passkey_view", return_value={
                        "loaded": True,
                        "loading": False,
                        "error": False,
                        "ambiguous": False,
                        "rows": [],
                        "empty": True,
                        "delete_control": None,
                        "delete_key": None,
                    }),
                    patch.object(logout_ui, "_inspect_sessions_view", return_value={
                        "loaded": True,
                        "loading": False,
                        "error": False,
                        "logout_control": logout,
                        "logged_out": False,
                    }),
                    patch.object(step_up, "capture_action_origin", return_value="fixture-origin"),
                    patch.object(step_up, "confirm_current_action", side_effect=cleanup._CleanupError(code)),
                    patch.object(logout_ui, "_wait_for_logged_out_ui", return_value=True) as wait_logged_out,
                ):
                    result = cleanup.run_twofa_security_cleanup(
                        self.driver,
                        expected_email="owner@example.invalid",
                        password="fixture-password",
                        totp_secret="JBSWY3DPEHPK3PXP",
                        checkpoint=checkpoint,
                    )

                self.assertEqual(result["status"], "uncertain")
                self.assertEqual(result["error"], code)
                self.assertFalse(result["logout_all_confirmed"])
                wait_logged_out.assert_not_called()
                self.assertEqual(logout.clicks, 1)

    def test_logout_requires_explicit_confirmation_result(self):
        logout = _FakeElement("Log out all devices")
        with (
            patch.object(passkey_ui, "_inspect_passkey_view", return_value={
                "loaded": True,
                "loading": False,
                "error": False,
                "ambiguous": False,
                "rows": [],
                "empty": True,
                "delete_control": None,
                "delete_key": None,
            }),
            patch.object(logout_ui, "_inspect_sessions_view", return_value={
                "loaded": True,
                "loading": False,
                "error": False,
                "logout_control": logout,
                "logged_out": False,
            }),
            patch.object(step_up, "capture_action_origin", return_value="fixture-origin"),
            patch.object(step_up, "confirm_current_action", return_value=None),
            patch.object(logout_ui, "_wait_for_logged_out_ui", return_value=True) as wait_logged_out,
        ):
            result = cleanup.run_twofa_security_cleanup(
                self.driver,
                expected_email="owner@example.invalid",
                password="fixture-password",
                totp_secret="JBSWY3DPEHPK3PXP",
                checkpoint=Mock(),
            )

        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(result["error"], "action_uncertain")
        self.assertFalse(result["logout_all_confirmed"])
        wait_logged_out.assert_not_called()
        self.assertEqual(logout.clicks, 1)

    def test_untrusted_redirect_is_rejected_before_ui_mutation(self):
        original_get = self.driver.get

        def redirecting_get(url):
            original_get(url)
            self.driver.current_url = "https://evil.example/settings/security?view=passkeys"

        self.driver.get = redirecting_get
        checkpoint = Mock()
        result = cleanup.run_twofa_security_cleanup(
            self.driver,
            expected_email="owner@example.invalid",
            password="fixture-password",
            totp_secret="JBSWY3DPEHPK3PXP",
            checkpoint=checkpoint,
        )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "untrusted_chatgpt_url")
        checkpoint.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for DOM inspector fixtures")
    def test_dom_inspector_finds_nested_passkey_row_and_observed_empty_view(self):
        script_json = json.dumps(passkey_ui._PASSKEY_VIEW_SCRIPT)
        harness = r"""
const Module = require('node:module');
const load = Module._load;
Module._load = function(name, ...args) {
  if (/^(?:node:)?(?:net|http|https|tls|dgram|dns|http2|child_process|cluster)$/.test(name)) {
    throw new Error('network and subprocess modules are blocked');
  }
  return load.call(this, name, ...args);
};
globalThis.fetch = () => { throw new Error('network is blocked'); };
const vm = require('node:vm');
const script = JSON.parse(process.argv[1]);
const makeNode = ({tag = 'DIV', text = '', attrs = {}, parent = null} = {}) => ({
  tagName: tag,
  _text: text,
  get textContent() { return this._text + this.children.map(child => child.textContent).join(''); },
  get innerText() { return this._text + this.children.map(child => child.innerText).join(' '); },
  parentElement: parent,
  children: [],
  disabled: false,
  readOnly: false,
  getAttribute(name) { return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null; },
  getBoundingClientRect() { return {width: 20, height: 20}; },
  getClientRects() { return [1]; },
  closest(selector) {
    let node = this;
    while (node) {
      if (selector.split(',').map(part => part.trim()).some(part =>
        part === 'section' && node.tagName === 'SECTION'
        || part === 'article' && node.tagName === 'ARTICLE'
        || part === 'ul' && node.tagName === 'UL'
        || part === 'ol' && node.tagName === 'OL'
        || part === '[role="list"]' && node.getAttribute('role') === 'list'
        || part === '[data-passkey-list]' && node.getAttribute('data-passkey-list') !== null
        || part === '[role="region"]' && node.getAttribute('role') === 'region'
        || part === '[role="listitem"]' && node.getAttribute('role') === 'listitem')) return node;
      node = node.parentElement;
    }
    return null;
  },
  querySelectorAll(selector) {
    const found = [];
    const visit = node => {
      for (const child of node.children) {
        if (selector.split(',').some(part => {
          const query = part.trim();
          return query === '*' || query === 'button' && child.tagName === 'BUTTON'
            || query === 'a[href]' && child.tagName === 'A' && child.getAttribute('href')
            || query === '[role="button"]' && child.getAttribute('role') === 'button'
            || query === 'input[type="button"]' && child.tagName === 'INPUT' && child.getAttribute('type') === 'button'
            || query === 'input[type="submit"]' && child.tagName === 'INPUT' && child.getAttribute('type') === 'submit'
            || query === 'ul' && child.tagName === 'UL' || query === 'ol' && child.tagName === 'OL'
            || query === '[role="list"]' && child.getAttribute('role') === 'list'
            || query === '[data-passkey-list]' && child.getAttribute('data-passkey-list') !== null
            || query.includes('data-testid*="passkey"') && /passkey/i.test(child.getAttribute('data-testid') || '')
            || query.includes('data-testid*="security-key"') && /security-key/i.test(child.getAttribute('data-testid') || '');
        })) found.push(child);
        visit(child);
      }
    };
    visit(this);
    return found;
  },
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; },
  contains(node) {
    let current = node;
    while (current) {
      if (current === this) return true;
      current = current.parentElement;
    }
    return false;
  },
  get parentElement() { return this._parent; },
  set parentElement(value) { this._parent = value; },
});
const append = (parent, child) => { child.parentElement = parent; parent.children.push(child); return child; };
const run = ({withRow}) => {
  const body = makeNode({tag: 'BODY'});
  const panel = append(body, makeNode({tag: 'SECTION', attrs: {id: 'passkey-panel'}}));
  append(panel, makeNode({tag: 'H2', text: 'Passkeys'}));
  append(panel, makeNode({tag: 'P', text: 'See all active passkeys and security keys'}));
  const list = append(panel, makeNode({tag: 'UL', attrs: {'data-passkey-list': 'true', 'aria-busy': 'false'}}));
  let deleteButton = null;
  if (withRow) {
    const row = append(list, makeNode({tag: 'LI', text: 'Passkey MacBook Pro', attrs: {'data-type': 'passkey'}}));
    deleteButton = append(row, makeNode({tag: 'BUTTON', text: 'Remove'}));
  }
  append(panel, makeNode({tag: 'BUTTON', text: 'Add passkey'}));
  const nodes = [];
  const collect = node => { nodes.push(node); for (const child of node.children) collect(child); };
  collect(body);
  const context = {
    document: {body, querySelectorAll(selector) {
      if (selector === '*') return nodes;
      return body.querySelectorAll(selector);
    }},
    location: {origin: 'https://chatgpt.com', pathname: '/settings/security', search: '?view=passkeys'},
    getComputedStyle: () => ({display: 'block', visibility: 'visible'}),
  };
  const result = vm.runInNewContext(`(function() {${script}\n})()`, context);
  return {loaded: result.loaded, empty: result.empty, rows: result.rows,
    deleteControl: result.delete_control !== null && result.delete_control === deleteButton};
};
process.stdout.write(JSON.stringify({empty: run({withRow: false}), populated: run({withRow: true})}));
"""
        completed = subprocess.run(
            ["node", "-e", harness, script_json],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        output = json.loads(completed.stdout)
        self.assertEqual(output["empty"], {"loaded": True, "empty": True, "rows": [], "deleteControl": False})
        self.assertEqual(output["populated"]["loaded"], True)
        self.assertEqual(output["populated"]["empty"], False)
        self.assertEqual(len(output["populated"]["rows"]), 1)
        self.assertTrue(output["populated"]["deleteControl"])



if __name__ == "__main__":
    unittest.main()

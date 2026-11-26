"""Offline DOM regressions for browser security step-up challenges."""
from __future__ import annotations

from unittest.mock import Mock, patch

from core import browser_twofa_security_logout as logout_ui
from core import browser_twofa_security_step_up as step_up
from core.browser_twofa_security_context import _CleanupError
from core.cloakbrowser_driver import BrowserElement, BrowserSeleniumDriver
from tests.browser_twofa_security_dom_fixture import (
    _BASE_URL,
    _PASSKEYS_PATH,
    _SESSIONS_PATH,
    SecurityDomFixture,
)

_AUTH_URL = "https://auth.openai.com/log-in?fixture=reauth"


class TwofaSecurityStepUpLiveDomTests(SecurityDomFixture):
    def _capture_initial_action(self, page, *, action="passkey"):
        target_url = _BASE_URL + (_PASSKEYS_PATH if action == "passkey" else _SESSIONS_PATH)
        if not page.url.startswith(_BASE_URL):
            markup = page.locator("body").inner_html()
            page.goto(target_url, wait_until="domcontentloaded")
            page.set_content(f"<!doctype html><meta charset='utf-8'><body>{markup}</body>")
        else:
            page.evaluate("url => history.replaceState(null, '', url)", target_url)
        page.evaluate("""action => {
          const initial = document.createElement('button');
          initial.id = 'fixture-initial-action';
          initial.type = 'button';
          initial.textContent = action === 'passkey' ? 'Remove passkey' : 'Log out all devices';
          document.body.prepend(initial);
        }""", action)
        driver = BrowserSeleniumDriver(self.browser, self.context, page)
        control = BrowserElement(page, locator=page.locator('#fixture-initial-action'))
        token = step_up.capture_action_origin(
            driver, control, action=action, target_label="Fixture Key" if action == "passkey" else None,
        )
        control.click()
        return driver, token

    def test_step_up_script_identifies_password_and_totp_on_synthetic_openai_auth_pages(self):
        password_page = self._page_at_url(
            _AUTH_URL,
            """
              <form>
                <h1>Verify it is you</h1>
                <input type="password" autocomplete="current-password">
                <button type="submit">Continue</button>
              </form>
            """,
        )
        password_state = password_page.evaluate(
            """({script, action}) => {
              const state = new Function(script)(action);
              return {
                hasPassword: state.password_input === document.querySelector('input[type="password"]'),
                hasOtp: state.otp_visible,
                hasSubmit: state.submit_control === document.querySelector('button[type="submit"]'),
              };
            }""",
            {"script": step_up._STEP_UP_SCRIPT, "action": "passkey"},
        )

        otp_page = self._page_at_url(
            _AUTH_URL,
            """
              <form>
                <h1>Enter authentication code</h1>
                <input name="code" inputmode="numeric" autocomplete="one-time-code">
                <button type="submit">Continue</button>
              </form>
            """,
        )
        otp_state = otp_page.evaluate(
            """({script, action}) => {
              const state = new Function(script)(action);
              return {
                hasPassword: state.password_input !== null,
                hasOtp: state.otp_visible,
                hasSubmit: state.submit_control === document.querySelector('button[type="submit"]'),
              };
            }""",
            {"script": step_up._STEP_UP_SCRIPT, "action": "passkey"},
        )

        self.assertEqual(
            password_state,
            {"hasPassword": True, "hasOtp": False, "hasSubmit": True},
        )
        self.assertEqual(
            otp_state,
            {"hasPassword": False, "hasOtp": True, "hasSubmit": True},
        )

    def test_step_up_script_identifies_email_only_and_authenticator_challenges(self):
        cases = (
            ("Enter the code sent to your email address", "code", True),
            ("We emailed you a one-time code", "code", True),
            ("Verify your email", "code", True),
            ("Check your email for a verification code", "code", True),
            ("Enter the verification code we sent to a***@example.com", "code", True),
            ("Enter the code from your authenticator app", "code", False),
            ("Enter authentication code", "code", False),
            ("Enter email verification code", "code", True),
            ("Enter verification code", "email_otp", True),
            ("Enter authentication code", "email_code", True),
            ("Nhập mã được gửi đến email của bạn", "code", True),
        )
        for label, name, email_only in cases:
            with self.subTest(label=label, name=name):
                page = self._page_at_url(
                    _AUTH_URL,
                    f"""
                      <form>
                        <h1>{label}</h1>
                        <input name="{name}" autocomplete="one-time-code">
                        <button type="submit">Continue</button>
                      </form>
                    """,
                )
                state = page.evaluate(
                    """script => {
                      const state = new Function(script)('passkey');
                      return {otp: state.otp_visible, emailOnly: state.otp_email_only};
                    }""",
                    step_up._STEP_UP_SCRIPT,
                )
                self.assertEqual(state, {"otp": True, "emailOnly": email_only})

    def test_recovery_code_challenge_is_rejected_before_totp_generation(self):
        page = self._page_at_url(
            _AUTH_URL,
            """
              <form>
                <h1>Enter verification code</h1>
                <input name="recovery_code" autocomplete="one-time-code">
                <button type="submit">Continue</button>
              </form>
            """,
        )
        driver, origin_token = self._capture_initial_action(page)
        checkpoint = Mock()
        with (
            patch.object(step_up, "generate_totp_code", create=True) as generate,
            patch("core.codex_login_credentials.generate_totp_code") as generate_shared,
            self.assertRaises(step_up.StepUpError) as error,
        ):
            step_up.confirm_current_action(
                driver,
                password="fixture-password",
                totp_secret="JBSWY3DPEHPK3PXP",
                action="passkey",
                checkpoint=checkpoint,
                origin_token=origin_token,
            )
        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        self.assertEqual(page.locator('input[name="recovery_code"]').input_value(), "")
        generate.assert_not_called()
        generate_shared.assert_not_called()
        checkpoint.assert_not_called()

    def test_sms_challenge_is_rejected_before_totp_generation(self):
        page = self._page_at_url(
            _AUTH_URL,
            """
              <form>
                <h1>Enter the code sent by SMS</h1>
                <input name="sms_code" type="tel" inputmode="numeric">
                <button type="submit">Continue</button>
              </form>
            """,
        )
        state = page.evaluate(
            """script => {
              const value = new Function(script)('passkey');
              return {
                otp: value.otp_visible,
                nonAuthenticator: value.otp_non_authenticator,
                authenticator: value.otp_authenticator,
              };
            }""",
            step_up._STEP_UP_SCRIPT,
        )
        self.assertEqual(state, {"otp": True, "nonAuthenticator": True, "authenticator": False})
        driver, origin_token = self._capture_initial_action(page)
        checkpoint = Mock()
        with (
            patch.object(step_up, "generate_totp_code", create=True) as generate,
            patch("core.codex_login_credentials.generate_totp_code") as generate_shared,
            self.assertRaises(step_up.StepUpError) as error,
        ):
            step_up.confirm_current_action(
                driver,
                password="fixture-password",
                totp_secret="JBSWY3DPEHPK3PXP",
                action="passkey",
                checkpoint=checkpoint,
                origin_token=origin_token,
            )
        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        self.assertEqual(page.locator('input[name="sms_code"]').input_value(), "")
        generate.assert_not_called()
        generate_shared.assert_not_called()
        checkpoint.assert_not_called()

    def test_email_challenge_heading_outside_form_is_not_treated_as_totp(self):
        for instruction in (
            "<h1>Check your email</h1><p>We sent a verification code to your email address.</p>",
            "<p>Enter the <strong>code</strong> sent to your <strong>email</strong>.</p>",
        ):
            with self.subTest(instruction=instruction):
                page = self._page_at_url(
                    _AUTH_URL,
                    f"""
                      <main>
                        {instruction}
                        <form>
                          <input name="code" autocomplete="one-time-code">
                          <button type="submit">Continue</button>
                        </form>
                      </main>
                    """,
                )
                state = page.evaluate(
                    """script => {
                      const value = new Function(script)('passkey');
                      return {otp: value.otp_visible, emailOnly: value.otp_email_only};
                    }""",
                    step_up._STEP_UP_SCRIPT,
                )
                self.assertEqual(state, {"otp": True, "emailOnly": True})
                driver, origin_token = self._capture_initial_action(page)
                checkpoint = Mock()
                with (
                    patch.object(step_up, "generate_totp_code", create=True) as generate,
                    patch("core.codex_login_credentials.generate_totp_code") as generate_shared,
                    self.assertRaises(step_up.StepUpError) as error,
                ):
                    step_up.confirm_current_action(
                        driver, password="fixture-password", totp_secret="JBSWY3DPEHPK3PXP",
                        action="passkey", checkpoint=checkpoint, origin_token=origin_token,
                    )
                self.assertEqual(error.exception.code, "action_uncertain")
                self.assertTrue(error.exception.submitted)
                self.assertEqual(page.locator('input[name="code"]').input_value(), "")
                generate.assert_not_called()
                generate_shared.assert_not_called()
                checkpoint.assert_not_called()

    def test_email_option_and_hidden_email_text_do_not_relabel_authenticator_challenge(self):
        for extra in (
            '<button type="button">Try email instead</button>',
            '<p hidden>Enter the code sent to your email address</p>',
            '<p>For the account email owner@example.invalid</p>',
        ):
            with self.subTest(extra=extra):
                page = self._page_at_url(
                    _AUTH_URL,
                    f"""
                      <form>
                        <h1>Enter the code from your authenticator app</h1>
                        <input name="code" autocomplete="one-time-code">
                        <button type="submit">Continue</button>
                        {extra}
                      </form>
                    """,
                )
                state = page.evaluate(
                    """script => {
                      const state = new Function(script)('passkey');
                      return {otp: state.otp_visible, emailOnly: state.otp_email_only};
                    }""",
                    step_up._STEP_UP_SCRIPT,
                )
                self.assertEqual(state, {"otp": True, "emailOnly": False})

    def test_disabled_otp_is_still_recognized_as_a_challenge(self):
        page = self._page_at_url(
            _AUTH_URL,
            """
              <div role="dialog">
                <h1>Enter a code from your authenticator app</h1>
                <input name="code" autocomplete="one-time-code" disabled>
                <button type="button">Remove</button>
              </div>
            """,
        )
        state = page.evaluate(
            """script => {
              const state = new Function(script)('passkey');
              return {otp: state.otp_visible, ready: state.otp_ready, count: state.otp_inputs.length};
            }""",
            step_up._STEP_UP_SCRIPT,
        )
        self.assertEqual(state, {"otp": True, "ready": False, "count": 0})

    def test_credential_challenge_never_types_or_adds_submit_or_confirmation_clicks(self):
        for challenge in ("password", "otp"):
            for mode in ("manual", "immediate", "delayed"):
                with self.subTest(challenge=challenge, mode=mode):
                    field = (
                        '<input type="password" autocomplete="current-password">'
                        if challenge == "password"
                        else '<input name="code" autocomplete="one-time-code">'
                    )
                    expected = "fixture-password" if challenge == "password" else "123456"
                    page = self._page_at_url(
                        _AUTH_URL,
                        f"""
                          <main id="fixture">
                            <form id="credential-form">
                              <h1>Enter an authenticator code or password</h1>
                              {field}
                              <button type="submit">Continue</button>
                            </form>
                          </main>
                          <script>
                            window.fixtureCounts = {{inputs: 0, submits: 0, buttonClicks: 0, confirmClicks: 0}};
                            const root = document.getElementById('fixture');
                            const form = document.getElementById('credential-form');
                            form.querySelector('button').addEventListener('click', () =>
                              window.fixtureCounts.buttonClicks++);
                            form.addEventListener('submit', event => {{
                              event.preventDefault();
                              window.fixtureCounts.submits++;
                              root.innerHTML = `<div role="dialog">
                                <h2>Remove passkey?</h2>
                                <button type="button" id="confirm">Remove</button>
                              </div>`;
                              document.getElementById('confirm').addEventListener('click', () =>
                                window.fixtureCounts.confirmClicks++);
                            }});
                            form.addEventListener('input', () => {{
                              window.fixtureCounts.inputs++;
                              if (form.querySelector('input').value !== '{expected}') return;
                              if ('{mode}' === 'immediate') form.requestSubmit();
                              if ('{mode}' === 'delayed') setTimeout(() => form.requestSubmit(), 1400);
                            }});
                          </script>
                        """,
                    )
                    driver, origin_token = self._capture_initial_action(page)
                    checkpoint = Mock()
                    with (
                        patch.object(step_up, "generate_totp_code", create=True) as generate,
                        patch("core.codex_login_credentials.generate_totp_code") as generate_shared,
                        self.assertRaises(step_up.StepUpError) as error,
                    ):
                        step_up.confirm_current_action(
                            driver,
                            password="fixture-password",
                            totp_secret="JBSWY3DPEHPK3PXP",
                            action="passkey",
                            checkpoint=checkpoint,
                            origin_token=origin_token,
                        )
                    self.assertEqual(error.exception.code, "action_uncertain")
                    self.assertTrue(error.exception.submitted)
                    self.assertEqual(page.locator('#credential-form input').input_value(), "")
                    self.assertEqual(page.evaluate("window.fixtureCounts"), {
                        "inputs": 0,
                        "submits": 0,
                        "buttonClicks": 0,
                        "confirmClicks": 0,
                    })
                    generate.assert_not_called()
                    generate_shared.assert_not_called()
                    checkpoint.assert_not_called()

    def test_segmented_otp_never_sends_a_partial_code(self):
        page = self._page_at_url(
            _AUTH_URL,
            """
              <form>
                <h1>Enter the code from your authenticator app</h1>
                <input name="code" inputmode="numeric" maxlength="1">
                <input name="code" inputmode="numeric" maxlength="1">
                <input name="code" inputmode="numeric" maxlength="1">
                <input name="code" inputmode="numeric" maxlength="1">
                <input name="code" inputmode="numeric" maxlength="1">
                <input name="code" inputmode="numeric" maxlength="1">
                <button type="submit">Continue</button>
              </form>
            """,
        )
        driver, origin_token = self._capture_initial_action(page)
        checkpoint = Mock()
        with (
            patch.object(step_up, "generate_totp_code", create=True) as generate,
            patch("core.codex_login_credentials.generate_totp_code") as generate_shared,
            self.assertRaises(step_up.StepUpError) as error,
        ):
            step_up.confirm_current_action(
                driver, password="fixture-password", totp_secret="JBSWY3DPEHPK3PXP",
                action="passkey", checkpoint=checkpoint, origin_token=origin_token,
            )
        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        self.assertEqual(page.locator("input").evaluate_all("nodes => nodes.map(node => node.value)"), [""] * 6)
        generate.assert_not_called()
        generate_shared.assert_not_called()
        checkpoint.assert_not_called()

    def test_direct_confirmation_without_credential_entry_remains_supported(self):
        for action, heading, label in (
            ("passkey", "Remove passkey Fixture Key?", "Remove"),
            ("logout", "Log out all sessions?", "Log out"),
        ):
            with self.subTest(action=action):
                page = self._page_at_url(
                    _AUTH_URL,
                    "<main><h1>Security settings</h1></main>",
                )
                driver, origin_token = self._capture_initial_action(page, action=action)
                page.evaluate("""({heading, label}) => {
                  window.fixtureConfirmClicks = 0;
                  const dialog = document.createElement('div');
                  dialog.setAttribute('role', 'dialog');
                  const title = document.createElement('h1');
                  title.textContent = heading;
                  const button = document.createElement('button');
                  button.type = 'button';
                  button.textContent = label;
                  button.addEventListener('click', () => window.fixtureConfirmClicks++);
                  dialog.append(title, button);
                  document.body.append(dialog);
                }""", {"heading": heading, "label": label})
                checkpoint = Mock()
                self.assertTrue(step_up.confirm_current_action(
                    driver, password="fixture-password", totp_secret="JBSWY3DPEHPK3PXP",
                    action=action, checkpoint=checkpoint, origin_token=origin_token,
                ))
                self.assertEqual(page.evaluate("window.fixtureConfirmClicks"), 1)
                checkpoint.assert_called_once_with()

    def test_reused_form_submit_event_does_not_authorize_confirmation(self):
        page = self._page_at_url(
            _BASE_URL + _PASSKEYS_PATH,
            """
              <main id="fixture">
                <form id="credential-form">
                  <h1>Verify your password</h1>
                  <input type="password" autocomplete="current-password">
                  <button type="submit">Continue</button>
                </form>
              </main>
              <script>
                window.fixtureCounts = {submits: 0, buttonClicks: 0, confirmClicks: 0};
                const root = document.getElementById('fixture');
                const form = document.getElementById('credential-form');
                form.querySelector('button').addEventListener('click', () =>
                  window.fixtureCounts.buttonClicks++);
                form.addEventListener('submit', event => {
                  event.preventDefault();
                  window.fixtureCounts.submits++;
                  if (window.fixtureCounts.submits === 1) return;
                  root.innerHTML = `<div role="dialog">
                    <h2>Remove passkey?</h2>
                    <button type="button" id="confirm">Remove</button>
                  </div>`;
                  document.getElementById('confirm').addEventListener('click', () =>
                    window.fixtureCounts.confirmClicks++);
                });
                form.querySelector('input').addEventListener('input', event => {
                  if (event.target.value === 'fixture-password') form.requestSubmit();
                });
              </script>
            """,
        )
        page.evaluate("script => new Function(script)('passkey')", step_up._STEP_UP_SCRIPT)
        page.evaluate("document.getElementById('credential-form').requestSubmit()")
        driver, origin_token = self._capture_initial_action(page)
        checkpoint = Mock()
        with self.assertRaises(step_up.StepUpError) as error:
            step_up.confirm_current_action(
                driver, password="fixture-password", totp_secret="JBSWY3DPEHPK3PXP",
                action="passkey", checkpoint=checkpoint, origin_token=origin_token,
            )
        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        self.assertEqual(page.locator('input[type="password"]').input_value(), "")
        self.assertEqual(page.evaluate("window.fixtureCounts"), {
            "submits": 1, "buttonClicks": 0, "confirmClicks": 0,
        })
        checkpoint.assert_not_called()

    def test_logout_initial_dialog_control_is_never_clicked_twice(self):
        page = self._page_with_markup(
            _SESSIONS_PATH,
            """
              <main role="dialog">
                <h1>Active sessions</h1>
                <button type="button" id="initial">Log out all devices</button>
              </main>
              <script>
                window.fixtureClicks = 0;
                document.getElementById('initial').addEventListener('click', () => window.fixtureClicks++);
              </script>
            """,
        )
        driver = BrowserSeleniumDriver(self.browser, self.context, page)
        checkpoint = Mock()
        with (
            patch.object(step_up, "_STEP_UP_WAIT_ATTEMPTS", 2),
            patch.object(step_up.time, "sleep"),
            patch.object(logout_ui, "_wait_for_logged_out_ui", return_value=False) as postcondition,
            self.assertRaises(_CleanupError) as error,
        ):
            logout_ui.logout_all(
                driver, password="fixture-password", totp_secret="fixture-secret",
                checkpoint=checkpoint, removed_count=0,
            )
        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        self.assertEqual(page.evaluate("window.fixtureClicks"), 1)
        self.assertEqual(checkpoint.call_count, 1)
        postcondition.assert_not_called()

    def test_logout_clicks_only_new_distinct_confirmation_dialog(self):
        page = self._page_with_markup(
            _SESSIONS_PATH,
            """
              <main role="dialog">
                <h1>Active sessions</h1>
                <button type="button" id="initial">Log out all devices</button>
              </main>
              <script>
                window.fixtureClicks = {initial: 0, confirm: 0};
                document.getElementById('initial').addEventListener('click', () => {
                  window.fixtureClicks.initial++;
                  const modal = document.createElement('div');
                  modal.setAttribute('role', 'dialog');
                  modal.innerHTML = '<h1>Log out all sessions?</h1><button id="confirm">Log out</button>';
                  document.body.append(modal);
                  modal.querySelector('button').addEventListener('click', () => window.fixtureClicks.confirm++);
                });
              </script>
            """,
        )
        driver = BrowserSeleniumDriver(self.browser, self.context, page)
        checkpoint = Mock()
        with patch.object(logout_ui, "_wait_for_logged_out_ui", return_value=True):
            logout_ui.logout_all(
                driver, password="fixture-password", totp_secret="fixture-secret",
                checkpoint=checkpoint, removed_count=0,
            )
        self.assertEqual(page.evaluate("window.fixtureClicks"), {"initial": 1, "confirm": 1})
        self.assertEqual(checkpoint.call_count, 2)

    def test_nested_dialog_replacing_initial_button_with_clone_is_not_confirmation(self):
        page = self._page_with_markup(
            _SESSIONS_PATH,
            """
              <main role="dialog">
                <h1>Active sessions</h1>
                <button type="button" id="initial">Log out all devices</button>
              </main>
              <script>
                window.fixtureClicks = {initial: 0, clone: 0};
                document.getElementById('initial').addEventListener('click', event => {
                  window.fixtureClicks.initial++;
                  const original = event.currentTarget;
                  const nested = document.createElement('div');
                  nested.setAttribute('role', 'dialog');
                  const clone = original.cloneNode(true);
                  clone.addEventListener('click', () => window.fixtureClicks.clone++);
                  nested.append(clone);
                  original.replaceWith(nested);
                });
              </script>
            """,
        )
        driver = BrowserSeleniumDriver(self.browser, self.context, page)
        checkpoint = Mock()
        with (
            patch.object(step_up, "_STEP_UP_WAIT_ATTEMPTS", 2),
            patch.object(step_up.time, "sleep"),
            patch.object(logout_ui, "_wait_for_logged_out_ui", return_value=False) as postcondition,
            self.assertRaises(_CleanupError) as error,
        ):
            logout_ui.logout_all(
                driver, password="fixture-password", totp_secret="fixture-secret",
                checkpoint=checkpoint, removed_count=0,
            )
        self.assertEqual(page.evaluate("window.fixtureClicks"), {"initial": 1, "clone": 0})
        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        checkpoint.assert_called_once()
        postcondition.assert_not_called()

    def test_document_replacement_invalidates_origin_before_confirmation(self):
        page = self._page_with_markup(
            _SESSIONS_PATH,
            """
              <main><h1>Active sessions</h1>
                <button type="button" id="initial">Log out all devices</button>
              </main>
            """,
        )
        driver = BrowserSeleniumDriver(self.browser, self.context, page)
        initial = BrowserElement(page, locator=page.locator('#initial'))
        origin_token = step_up.capture_action_origin(driver, initial, action="logout")
        initial.click()
        page.goto(_BASE_URL + _SESSIONS_PATH, wait_until="domcontentloaded")
        page.set_content("""<div role="dialog"><h1>Log out all sessions?</h1>
          <button id="confirm">Log out</button></div>
          <script>
            window.fixtureConfirmClicks = 0;
            document.getElementById('confirm').addEventListener('click', () => window.fixtureConfirmClicks++);
          </script>""")
        checkpoint = Mock()
        with self.assertRaises(step_up.StepUpError) as error:
            step_up.confirm_current_action(
                driver, password="fixture-password", totp_secret="fixture-secret",
                action="logout", checkpoint=checkpoint, origin_token=origin_token,
            )
        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        self.assertEqual(page.evaluate("window.fixtureConfirmClicks"), 0)
        checkpoint.assert_not_called()

    def test_confirmation_retargeted_during_checkpoint_is_not_clicked(self):
        page = self._page_with_markup(
            _SESSIONS_PATH,
            """
              <main><h1>Active sessions</h1>
                <button type="button" id="initial">Log out all devices</button>
              </main>
              <script>
                window.fixtureClicks = {initial: 0, confirmation: 0, retargeted: 0};
                document.getElementById('initial').addEventListener('click', () => {
                  window.fixtureClicks.initial++;
                  const modal = document.createElement('div');
                  modal.setAttribute('role', 'dialog');
                  modal.innerHTML = '<h1>Log out all sessions?</h1><button id="confirm">Log out</button>';
                  document.body.append(modal);
                  modal.querySelector('button').addEventListener('click', event => {
                    window.fixtureClicks[event.currentTarget.dataset.retargeted ? 'retargeted' : 'confirmation']++;
                  });
                });
              </script>
            """,
        )
        driver = BrowserSeleniumDriver(self.browser, self.context, page)
        checkpoints = []

        def checkpoint(stage, facts):
            checkpoints.append((stage, facts))
            if len(checkpoints) == 2:
                page.evaluate("""() => {
                  const button = document.getElementById('confirm');
                  button.dataset.retargeted = 'true';
                  button.textContent = 'Delete account';
                  button.closest('[role="dialog"]').querySelector('h1').textContent = 'Delete account?';
                }""")

        with (
            patch.object(logout_ui, "_wait_for_logged_out_ui", return_value=False) as postcondition,
            self.assertRaises(_CleanupError) as error,
        ):
            logout_ui.logout_all(
                driver, password="fixture-password", totp_secret="fixture-secret",
                checkpoint=checkpoint, removed_count=0,
            )
        self.assertEqual(page.evaluate("window.fixtureClicks"), {"initial": 1, "confirmation": 0, "retargeted": 0})
        self.assertEqual(error.exception.code, "action_uncertain")
        self.assertTrue(error.exception.submitted)
        self.assertEqual(len(checkpoints), 2)
        postcondition.assert_not_called()

    def test_step_up_script_recognizes_gofrom_passkey_removal_confirmation(self):
        page = self._page_with_markup(_PASSKEYS_PATH, "<main><h1>Security settings</h1></main>")
        driver, origin = self._capture_initial_action(page)
        page.evaluate("""() => {
          const dialog = document.createElement('div');
          dialog.setAttribute('role', 'dialog');
          dialog.innerHTML = '<h2>Xoá Fixture Key (passkey)?</h2>'
            + '<button type="button" id="fixture-remove-confirm">Gỡ</button>'
            + '<button type="button">Hủy</button>';
          document.body.append(dialog);
        }""")
        state = step_up._inspect_step_up(driver, "passkey", origin.token)
        self.assertTrue(state["confirm_distinct"])
        self.assertIsNotNone(state["confirm_control"])
        self.assertTrue(state["submit_is_confirm"])

"""Offline regressions for destructive security-action origin binding."""
from __future__ import annotations

from unittest.mock import Mock, patch

from core import browser_twofa_security_logout as logout_ui
from core import browser_twofa_security_step_up as step_up
from core.browser_twofa_security_context import _CleanupError
from core.cloakbrowser_driver import BrowserElement, BrowserSeleniumDriver
from tests.browser_twofa_security_dom_fixture import (
    _PASSKEYS_PATH,
    _SESSIONS_PATH,
    SecurityDomFixture,
)


class TwofaActionOriginTests(SecurityDomFixture):
    def _driver_and_control(self, markup, *, path=_SESSIONS_PATH):
        page = self._page_with_markup(path, markup)
        return page, BrowserSeleniumDriver(self.browser, self.context, page), BrowserElement(
            page, locator=page.locator('#initial'),
        )

    def _capture(self, driver, control, *, action='logout', target_label=None):
        return step_up.capture_action_origin(
            driver, control, action=action, target_label=target_label,
        )

    def _confirm(self, driver, origin, *, action='logout', checkpoint=None):
        with patch.object(step_up, '_STEP_UP_WAIT_ATTEMPTS', 1):
            return step_up.confirm_current_action(
                driver, password='unused-password', totp_secret='unused-secret', action=action,
                checkpoint=checkpoint or Mock(), origin_token=origin,
            )

    def _assert_uncertain(self, callback, *args, **kwargs):
        with self.assertRaises(step_up.StepUpError) as error:
            callback(*args, **kwargs)
        self.assertEqual(error.exception.code, 'action_uncertain')
        self.assertTrue(error.exception.submitted)

    def test_logout_accepts_new_explicit_all_modal_for_both_locales(self):
        for title, initial, confirm in (
            ('Log out all devices?', 'Log out all devices', 'Log out all devices'),
            ('Log out all sessions?', 'Log out all devices', 'Log out'),
            ('Đăng xuất tất cả?', 'Đăng xuất tất cả', 'Đăng xuất tất cả'),
        ):
            with self.subTest(title=title):
                page, driver, control = self._driver_and_control(
                    f'<main><h1>Active sessions</h1><button id="initial">{initial}</button></main>'
                )
                origin = self._capture(driver, control)
                control.click()
                page.evaluate('''({title, confirm}) => {
                  const dialog = document.createElement('div');
                  dialog.setAttribute('role', 'dialog');
                  const heading = document.createElement('h2');
                  heading.textContent = title;
                  const button = document.createElement('button');
                  button.id = 'confirmation'; button.textContent = confirm;
                  button.onclick = () => window.confirmClicks = (window.confirmClicks || 0) + 1;
                  dialog.append(heading, button); document.body.append(dialog);
                }''', {'title': title, 'confirm': confirm})
                checkpoint = Mock()
                self.assertTrue(self._confirm(driver, origin, checkpoint=checkpoint))
                checkpoint.assert_called_once_with()
                self.assertEqual(page.evaluate('window.confirmClicks'), 1)

    def test_current_session_or_generic_modal_never_confirms_logout_all(self):
        for heading, label in (
            ('Log out this session?', 'Log out'),
            ('Log out?', 'Log out'),
            ('Active sessions', 'Log out'),
            ('Đăng xuất phiên này?', 'Đăng xuất'),
            ('Log out all devices?', 'Log out this session'),
            ('Log out all devices except this session?', 'Log out'),
        ):
            with self.subTest(heading=heading, label=label):
                page, driver, control = self._driver_and_control(
                    '<main><h1>Active sessions</h1><button id="initial">Log out all devices</button></main>'
                )
                origin = self._capture(driver, control)
                control.click()
                page.evaluate('''({heading, label}) => {
                  const modal = document.createElement('div'); modal.setAttribute('role', 'dialog');
                  const title = document.createElement('h2'); title.textContent = heading;
                  const button = document.createElement('button'); button.textContent = label;
                  button.onclick = () => window.confirmClicks = (window.confirmClicks || 0) + 1;
                  modal.append(title, button); document.body.append(modal);
                }''', {'heading': heading, 'label': label})
                self._assert_uncertain(lambda driver=driver, origin=origin: self._confirm(driver, origin))
                self.assertIsNone(page.evaluate('window.confirmClicks'))

    def test_logout_all_heading_with_single_session_warning_is_not_confirmed(self):
        for warning in ('Only log out this device', 'Sign out of the current session'):
            with self.subTest(warning=warning):
                page, driver, control = self._driver_and_control(
                    '<main><h1>Active sessions</h1><button id="initial">Log out all devices</button></main>'
                )
                origin = self._capture(driver, control)
                control.click()
                page.evaluate('''warning => {
                  const dialog = document.createElement('div'); dialog.setAttribute('role', 'dialog');
                  dialog.innerHTML = '<h2>Log out all devices?</h2><p></p><button>Log out</button>';
                  dialog.querySelector('p').textContent = warning;
                  dialog.querySelector('button').onclick = () => window.confirmClicks = 1;
                  document.body.append(dialog);
                }''', warning)
                self._assert_uncertain(lambda driver=driver, origin=origin: self._confirm(driver, origin))
                self.assertIsNone(page.evaluate('window.confirmClicks'))

    def test_new_nested_clone_or_unchanged_dialog_is_never_clicked(self):
        for replace in (False, True):
            with self.subTest(replace=replace):
                page, driver, control = self._driver_and_control('''
                  <main role="dialog"><h1>Active sessions</h1>
                    <button id="initial">Log out all devices</button></main>
                  <script>
                    window.fixtureClicks = {initial: 0, clone: 0};
                    document.getElementById('initial').onclick = event => {
                      window.fixtureClicks.initial++;
                      const nested = document.createElement('div'); nested.setAttribute('role', 'dialog');
                      const clone = event.currentTarget.cloneNode(true);
                      clone.onclick = () => window.fixtureClicks.clone++;
                      nested.append(clone);
                      if (window.replaceOriginal) event.currentTarget.replaceWith(nested);
                      else event.currentTarget.parentElement.append(nested);
                    };
                  </script>
                ''')
                page.evaluate('(replace) => window.replaceOriginal = replace', replace)
                origin = self._capture(driver, control)
                control.click()
                self._assert_uncertain(lambda driver=driver, origin=origin: self._confirm(driver, origin))
                self.assertEqual(page.evaluate('window.fixtureClicks'), {'initial': 1, 'clone': 0})

    def test_document_open_and_spa_route_changes_invalidate_stored_origin(self):
        for mutation in (
            "document.open(); document.write('<html><body></body></html>'); document.close()",
            "history.pushState(null, '', '/settings/security?view=passkeys')",
        ):
            with self.subTest(mutation=mutation):
                page, driver, control = self._driver_and_control(
                    '<main><h1>Active sessions</h1><button id="initial">Log out all devices</button></main>'
                )
                origin = self._capture(driver, control)
                control.click()
                page.evaluate('mutation => { new Function(mutation)(); }', mutation)
                page.evaluate('''() => {
                  document.body.insertAdjacentHTML('beforeend', '<div role="dialog"><h2>Log out all devices?</h2><button id="confirmation">Log out</button></div>');
                  document.getElementById('confirmation').onclick = () => window.confirmClicks = 1;
                }''')
                checkpoint = Mock()
                self._assert_uncertain(lambda driver=driver, origin=origin, checkpoint=checkpoint: self._confirm(
                    driver, origin, checkpoint=checkpoint,
                ))
                checkpoint.assert_not_called()
                self.assertIsNone(page.evaluate('window.confirmClicks'))

    def test_checkpoint_cannot_retarget_replace_or_remove_confirmation(self):
        for mutation in (
            "button.textContent = 'Delete account'; button.closest('[role=dialog]').querySelector('h2').textContent = 'Delete account?'",
            "button.replaceWith(button.cloneNode(true))",
            "button.closest('[role=dialog]').remove()",
            "history.pushState(null, '', '/settings/security?view=passkeys')",
        ):
            with self.subTest(mutation=mutation):
                page, driver, control = self._driver_and_control(
                    '<main><h1>Active sessions</h1><button id="initial">Log out all devices</button></main>'
                )
                origin = self._capture(driver, control)
                control.click()
                page.evaluate('''() => {
                  document.body.insertAdjacentHTML('beforeend', '<div role="dialog"><h2>Log out all devices?</h2><button id="confirmation">Log out</button></div>');
                  document.getElementById('confirmation').onclick = () => window.confirmClicks = 1;
                }''')
                def checkpoint(page=page, mutation=mutation):
                    page.evaluate('''mutation => {
                      const button = document.getElementById('confirmation'); new Function('button', mutation)(button);
                    }''', mutation)
                self._assert_uncertain(lambda driver=driver, origin=origin, checkpoint=checkpoint: self._confirm(
                    driver, origin, checkpoint=checkpoint,
                ))
                self.assertIsNone(page.evaluate('window.confirmClicks'))

    def test_old_tab_control_cannot_capture_and_tab_switch_invalidates_origin(self):
        markup = '<main><h1>Active sessions</h1><button id="initial">Log out all devices</button></main>'
        page, driver, control = self._driver_and_control(markup)
        second = self._page_with_markup(_SESSIONS_PATH, markup)
        driver.page = second
        self._assert_uncertain(lambda: self._capture(driver, control))
        self.assertIsNone(page.evaluate('window.__securityCleanupActionOrigin'))
        driver.page = page
        origin = self._capture(driver, control)
        control.click()
        driver.page = second
        self._assert_uncertain(lambda driver=driver, origin=origin: self._confirm(driver, origin))

    def test_initial_checkpoint_cannot_retarget_logout_or_change_context(self):
        mutations = (
            "button.closest('main').querySelector('h1').textContent = 'Other sessions'",
            "button.closest('main').replaceWith(button.closest('main').cloneNode(true))",
            "button.setAttribute('aria-label', 'Log out this device')",
            (
                "document.getElementById('sessions-tab').setAttribute('aria-selected', 'false'); "
                "document.getElementById('other-tab').setAttribute('aria-selected', 'true')"
            ),
            "history.pushState(null, '', '/settings/security?view=passkeys')",
            "document.documentElement.replaceWith(document.documentElement.cloneNode(true))",
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                page, driver, _ = self._driver_and_control('''
                  <nav><button id="sessions-tab" role="tab" aria-selected="true">Sessions</button>
                    <button id="other-tab" role="tab" aria-selected="false">Other</button></nav>
                  <main><h1>Active sessions</h1><button id="initial">Log out all devices</button></main>
                  <script>window.initialClicks = 0;
                    document.addEventListener('click', event => {
                      if (event.target.id === 'initial') window.initialClicks++;
                    });</script>
                ''')
                def checkpoint(_stage, _facts, page=page, mutation=mutation):
                    page.evaluate('''mutation => {
                      const button = document.getElementById('initial');
                      new Function('button', mutation)(button);
                    }''', mutation)
                with (
                    patch.object(step_up, '_STEP_UP_WAIT_ATTEMPTS', 1),
                    patch.object(logout_ui, '_wait_for_logged_out_ui') as postcondition,
                    self.assertRaises(_CleanupError) as error,
                ):
                    logout_ui.logout_all(driver, password='unused', totp_secret='unused',
                                         checkpoint=checkpoint, removed_count=0)
                self.assertEqual(error.exception.code, 'action_uncertain')
                self.assertTrue(error.exception.submitted)
                self.assertEqual(page.evaluate('window.initialClicks'), 0)
                postcondition.assert_not_called()

    def test_repeated_or_nested_initial_action_is_not_a_confirmation(self):
        for placement in ('same-control', 'nested', 'cloned-ancestor'):
            with self.subTest(placement=placement):
                page, driver, control = self._driver_and_control('''
                  <main><h1>Active sessions</h1>
                    <div id="initial-container"><button id="initial">Log out all devices</button></div>
                  </main>
                  <script>window.fixtureClicks = {initial: 0, clone: 0};
                    document.getElementById('initial').onclick = () => window.fixtureClicks.initial++;
                  </script>
                ''')
                origin = self._capture(driver, control)
                control.click()
                page.evaluate('''placement => {
                  const initial = document.getElementById('initial');
                  const modal = document.createElement('div'); modal.setAttribute('role', 'dialog');
                  modal.innerHTML = '<h2>Log out all devices?</h2>';
                  if (placement === 'same-control') modal.append(initial);
                  else {
                    const node = placement === 'nested' ? initial : document.getElementById('initial-container').cloneNode(true);
                    if (placement === 'nested') node.append(modal);
                    const button = placement === 'nested' ? initial.cloneNode(true) : node.querySelector('button');
                    button.id = 'clone'; button.onclick = () => window.fixtureClicks.clone++;
                    modal.append(placement === 'nested' ? button : node);
                  }
                  if (placement === 'cloned-ancestor') document.getElementById('initial-container').append(modal);
                  else if (placement !== 'nested') document.body.append(modal);
                }''', placement)
                self._assert_uncertain(lambda driver=driver, origin=origin: self._confirm(driver, origin))
                self.assertEqual(page.evaluate('window.fixtureClicks'), {'initial': 1, 'clone': 0})

    def test_checkpoint_cannot_change_selected_tab_or_confirmation_ancestors(self):
        for mutation in (
            (
                "document.getElementById('sessions-tab').setAttribute('aria-selected', 'false'); "
                "document.getElementById('other-tab').setAttribute('aria-selected', 'true')"
            ),
            "button.parentElement.parentElement.dataset.target = 'other'",
            "button.parentElement.parentElement.replaceWith(button.parentElement.parentElement.cloneNode(true))",
        ):
            with self.subTest(mutation=mutation):
                page, driver, control = self._driver_and_control('''
                  <nav><button id="sessions-tab" role="tab" aria-selected="true">Sessions</button>
                    <button id="other-tab" role="tab" aria-selected="false">Other</button></nav>
                  <main><h1>Active sessions</h1><button id="initial">Log out all devices</button></main>
                ''')
                origin = self._capture(driver, control)
                control.click()
                page.evaluate('''() => {
                  document.body.insertAdjacentHTML('beforeend', '<section id="confirmation-root"><div role="dialog"><h2>Log out all devices?</h2><button id="confirmation">Log out</button></div></section>');
                  document.getElementById('confirmation').onclick = () => window.confirmClicks = 1;
                }''')
                def checkpoint(page=page, mutation=mutation):
                    page.evaluate('''mutation => {
                      const button = document.getElementById('confirmation'); new Function('button', mutation)(button);
                    }''', mutation)
                self._assert_uncertain(lambda driver=driver, origin=origin, checkpoint=checkpoint: self._confirm(
                    driver, origin, checkpoint=checkpoint,
                ))
                self.assertIsNone(page.evaluate('window.confirmClicks'))

    def test_passkey_confirmation_requires_exact_target_label(self):
        for heading, expected in (
            ('Delete passkey Fixture Key?', True),
            ('Delete passkey Different Key?', False),
            ('Delete passkey Fixture Key backup?', False),
            ('Delete passkey?', False),
            ('Delete MFA and passkey Fixture Key?', False),
        ):
            with self.subTest(heading=heading):
                page, driver, control = self._driver_and_control(
                    '<main><button id="initial">Delete</button></main>', path=_PASSKEYS_PATH,
                )
                origin = self._capture(driver, control, action='passkey', target_label='Fixture Key')
                control.click()
                page.evaluate('''heading => {
                  const modal = document.createElement('div'); modal.setAttribute('role', 'dialog');
                  const title = document.createElement('h2'); title.textContent = heading;
                  const button = document.createElement('button'); button.textContent = 'Delete';
                  button.onclick = () => window.confirmClicks = 1; modal.append(title, button);
                  document.body.append(modal);
                }''', heading)
                if expected:
                    self.assertTrue(self._confirm(driver, origin, action='passkey'))
                    self.assertEqual(page.evaluate('window.confirmClicks'), 1)
                else:
                    self._assert_uncertain(lambda driver=driver, origin=origin: self._confirm(
                        driver, origin, action='passkey',
                    ))
                    self.assertIsNone(page.evaluate('window.confirmClicks'))

    def test_password_and_otp_challenges_are_never_filled_or_submitted(self):
        for field in ('<input type="password">', '<input autocomplete="one-time-code">'):
            with self.subTest(field=field):
                page, driver, control = self._driver_and_control(
                    '<main><h1>Active sessions</h1><button id="initial">Log out all devices</button></main>'
                )
                origin = self._capture(driver, control)
                control.click()
                page.evaluate('''field => {
                  document.body.insertAdjacentHTML('beforeend', `<div role="dialog"><h2>Log out all devices?</h2>${field}<button id="confirmation">Log out</button></div>`);
                  document.getElementById('confirmation').onclick = () => window.confirmClicks = 1;
                }''', field)
                checkpoint = Mock()
                self._assert_uncertain(lambda driver=driver, origin=origin, checkpoint=checkpoint: self._confirm(
                    driver, origin, checkpoint=checkpoint,
                ))
                checkpoint.assert_not_called()
                self.assertEqual(page.locator('input').input_value(), '')
                self.assertIsNone(page.evaluate('window.confirmClicks'))

    def test_pinned_context_stops_before_checkpoint_or_after_checkpoint(self):
        for change_on_check, expected_code, checkpointed in (
            (1, 'action_uncertain', False),
            (3, 'identity_verification_failed', False),
            (6, 'action_uncertain', True),
        ):
            with self.subTest(change_on_check=change_on_check):
                page, driver, _ = self._driver_and_control('''
                  <main><h1>Active sessions</h1><button id="initial">Log out all devices</button></main>
                  <script>window.initialClicks = 0;
                    document.getElementById('initial').onclick = () => window.initialClicks++;</script>
                ''')
                pin = Mock()
                pin.is_current.side_effect = [True] * (change_on_check - 1) + [False]
                checkpoint = Mock()
                with self.assertRaises(_CleanupError) as error:
                    logout_ui.logout_all(driver, password='unused', totp_secret='unused',
                                         checkpoint=checkpoint, removed_count=0, browser_context=pin)
                self.assertEqual(error.exception.code, expected_code)
                self.assertIs(error.exception.submitted, checkpointed)
                self.assertEqual(page.evaluate('window.initialClicks'), 0)
                self.assertEqual(checkpoint.call_count, int(checkpointed))

    def test_postcondition_rejects_pin_changes_before_and_after_inspection(self):
        self._page_with_markup(_SESSIONS_PATH, '<main><h1>Active sessions</h1></main>')
        for change_after in (False, True):
            with self.subTest(change_after=change_after):
                pin = Mock()
                pin.is_current.side_effect = [True, False] if change_after else [False]
                with (
                    patch.object(logout_ui, '_inspect_logged_out_ui', return_value=True) as inspect,
                    self.assertRaises(_CleanupError) as error,
                ):
                    logout_ui._wait_for_logged_out_ui(Mock(), attempts=1, browser_context=pin)
                self.assertEqual(error.exception.code, 'action_uncertain')
                self.assertTrue(error.exception.submitted)
                self.assertEqual(inspect.call_count, int(change_after))

    def test_logout_requires_affirmative_confirmation_before_postcondition(self):
        _page, driver, _control = self._driver_and_control('''
          <main><h1>Active sessions</h1><button id="initial">Log out all devices</button></main>
          <script>document.getElementById('initial').onclick = () => {
            history.replaceState(null, '', '/');
            document.body.innerHTML = '<main><h1>Log in</h1><button>Log in</button><button>Sign up</button></main>';
          };</script>
        ''')
        with (
            patch.object(step_up, '_STEP_UP_WAIT_ATTEMPTS', 1),
            patch.object(logout_ui, '_wait_for_logged_out_ui') as postcondition,
            self.assertRaises(_CleanupError) as error,
        ):
            logout_ui.logout_all(driver, password='unused', totp_secret='unused', checkpoint=Mock(), removed_count=0)
        self.assertEqual(error.exception.code, 'action_uncertain')
        self.assertTrue(error.exception.submitted)
        postcondition.assert_not_called()
        self.assertTrue(logout_ui._inspect_logged_out_ui(driver))

"""Offline Chromium integration tests for the complete security cleanup UI."""
from __future__ import annotations

import socket
from contextlib import ExitStack
from unittest.mock import call, patch

from playwright.sync_api import APIRequestContext

from config import humanize
from core import browser_twofa_security_cleanup as cleanup
from core import browser_twofa_security_logout as logout_ui
from core import browser_twofa_security_passkeys as passkey_ui
from core import browser_twofa_security_step_up as step_up
from core.cloakbrowser_driver import BrowserSeleniumDriver
from tests.browser_twofa_security_dom_fixture import (
    _BASE_URL,
    _PASSKEYS_PATH,
    _SESSIONS_PATH,
    _SIGNED_IN_PATH,
    SecurityDomFixture,
)

_EVENT_RECORDER = """
<script>
document.addEventListener('click', event => {
  const target = event.target.closest('button, [role="menuitem"]');
  if (!target) return;
  const names = {
    'fixture-passkey-actions': 'passkey-menu',
    'fixture-passkey-delete': 'passkey-delete',
    'fixture-remove-confirm': 'passkey-confirm',
    'fixture-hidden-confirm': 'hidden-passkey-confirm',
    'fixture-logout-confirm': 'logout-confirm',
    'fixture-hidden-logout-confirm': 'hidden-logout-confirm'
  };
  const name = names[target.id] || target.dataset.fixtureControl;
  if (!name) return;
  const style = getComputedStyle(target);
  const rect = target.getBoundingClientRect();
  const events = JSON.parse(sessionStorage.getItem('fixture-events') || '[]');
  events.push({
    name,
    url: location.href,
    trusted: event.isTrusted,
    visible: style.display !== 'none' && style.visibility !== 'hidden'
      && (rect.width > 0 || rect.height > 0)
  });
  sessionStorage.setItem('fixture-events', JSON.stringify(events));
}, true);
</script>
"""


def _fixture_pages(locale: str, *, with_passkey: bool = True) -> dict[str, str]:
    if locale == 'vi':
        heading = 'Mã khóa truy cập và khóa bảo mật'
        description = 'Xem tất cả mã khóa bảo mật và mã khóa truy cập đang hoạt động'
        add_label = 'Thêm mã khoá truy cập hoặc mã khoá bảo mật'
        add_text, totp_name = 'Thêm', 'Ứng dụng xác thực'
        totp_action, passkey_action = 'Hành động cho ứng dụng xác thực', 'Hành động cho Fixture Key'
        rename, delete, confirm = 'Đặt lại tên', 'Xoá', 'Gỡ'
        session_heading, logout_one, logout_label = 'Phiên đang hoạt động', 'Đăng xuất', 'Đăng xuất tất cả'
        login_label, signup_label = 'Đăng nhập', 'Đăng ký'
    else:
        heading = 'Passkeys and security keys'
        description = 'See all active passkeys and security keys'
        add_label = 'Add a passkey or security key'
        add_text, totp_name = 'Add', 'Authenticator app'
        totp_action, passkey_action = 'Actions for authenticator app', 'Actions for Fixture Key'
        rename, delete, confirm = 'Rename', 'Delete', 'Delete'
        session_heading, logout_one, logout_label = 'Active sessions', 'Log out', 'Log out all devices'
        login_label, signup_label = 'Log in', 'Sign up'

    passkey_row = f"""
          <div class="@container/settings-row" data-type="passkey" data-passkey-id="fixture-key-1">
            <span>Fixture Key</span>
            <button type="button" id="fixture-passkey-actions" aria-haspopup="menu"
              aria-controls="fixture-passkey-menu" aria-label="{passkey_action}"><svg></svg></button>
            <div role="menu" id="fixture-passkey-menu" hidden>
              <div role="menuitem">{rename}</div>
              <div role="menuitem" id="fixture-passkey-delete">{delete}</div>
            </div>
          </div>
    """ if with_passkey else ''
    passkeys = f"""
      <main aria-busy="false"><div class="content-ymUHGU">
        <div class="headerRow"><h1>{heading}</h1><p>{description}</p>
          <button type="button" aria-label="{add_label}">{add_text}</button>
        </div>
        <div data-passkey-list="true" aria-busy="false">
          <div class="@container/settings-row" data-type="totp">
            <span>{totp_name}</span>
            <button type="button" id="fixture-totp-actions" aria-haspopup="menu"
              aria-controls="fixture-totp-menu" aria-label="{totp_action}"><svg></svg></button>
            <div role="menu" id="fixture-totp-menu" hidden><div role="menuitem">{delete}</div></div>
          </div>
          {passkey_row}
        </div>
      </div></main>
      <script>
        document.addEventListener('click', event => {{
          if (event.target.closest('#fixture-passkey-actions')) {{
            document.getElementById('fixture-passkey-menu').hidden = false;
          }} else if (event.target.closest('#fixture-passkey-delete')) {{
            const dialog = document.createElement('div');
            dialog.setAttribute('role', 'dialog');
            dialog.setAttribute('aria-modal', 'true');
            dialog.innerHTML = '<h2>{delete} passkey Fixture Key?</h2>'
              + '<button type="button" id="fixture-hidden-confirm" hidden>{confirm}</button>'
              + '<button type="button" id="fixture-remove-confirm">{confirm}</button>'
              + '<button type="button">Cancel</button>';
            document.body.append(dialog);
          }} else if (event.target.closest('#fixture-remove-confirm')) {{
            document.getElementById('fixture-passkey-actions').closest('[class="@container/settings-row"]').remove();
            event.target.closest('[role="dialog"]').remove();
          }}
        }});
      </script>
    """
    sessions = f"""
      <main class="scrolling-container"><div class="header-wrapper">
        <div class="headerRow"><h1>{session_heading}</h1></div>
        </div><div class="session-actions"><div class="session-row">
          <button type="button" data-fixture-control="logout-one">{logout_one}</button>
          <button type="button" data-fixture-control="logout-all">{logout_label}</button>
        </div></div>
      </main>
      <script>
        document.addEventListener('click', event => {{
          if (event.target.closest('[data-fixture-control="logout-all"]')) {{
            const dialog = document.createElement('div');
            dialog.setAttribute('role', 'dialog');
            dialog.setAttribute('aria-modal', 'true');
            dialog.innerHTML = '<h2>{logout_label}?</h2>'
              + '<button type="button" id="fixture-hidden-logout-confirm" hidden>{logout_label}</button>'
              + '<button type="button" id="fixture-logout-confirm">{logout_label}</button>'
              + '<button type="button">Cancel</button>';
            document.body.append(dialog);
          }} else if (event.target.closest('#fixture-logout-confirm')) {{
            history.replaceState(null, '', '/');
            document.body.innerHTML = '<main><h1>{login_label}</h1>'
              + '<button type="button">{login_label}</button>'
              + '<button type="button">{signup_label}</button></main>';
          }}
        }});
      </script>
    """
    return {
        _BASE_URL + _SIGNED_IN_PATH: '<main><h1>Synthetic signed-in page</h1></main>',
        _BASE_URL + _PASSKEYS_PATH: passkeys + _EVENT_RECORDER,
        _BASE_URL + _SESSIONS_PATH: sessions + _EVENT_RECORDER,
    }


class TwofaSecurityCleanupBrowserIntegrationTests(SecurityDomFixture):
    def setUp(self):
        super().setUp()
        self.pages: dict[str, str] = {}
        self.requests: list[tuple[str, str, str]] = []
        self.context.unroute('**/*', self._route_offline_fixture)
        self.context.route('**/*', self._route_security_fixture)
        self.context.route_web_socket('**/*', lambda websocket: websocket.close())

    def _route_security_fixture(self, route):
        request = route.request
        self.request_urls.append(request.url)
        self.requests.append((request.method, request.resource_type, request.url))
        if request.method == 'GET' and request.resource_type == 'document' and request.url in self.pages:
            route.fulfill(
                status=200,
                content_type='text/html; charset=utf-8',
                body='<!doctype html><meta charset="utf-8">' + self.pages[request.url],
            )
        else:
            route.abort('blockedbyclient')

    def _run_complete_cleanup(self, locale: str):
        self.pages = _fixture_pages(locale)
        page = self.context.new_page()
        self.addCleanup(page.close)
        page.goto(_BASE_URL + _SIGNED_IN_PATH, wait_until='domcontentloaded')
        driver = BrowserSeleniumDriver(self.browser, self.context, page)
        checkpoints = []

        def checkpoint(stage, facts):
            checkpoints.append({
                'stage': stage,
                'facts': dict(facts),
                'page': driver.page,
                'url': page.url,
                'events': page.evaluate("JSON.parse(sessionStorage.getItem('fixture-events') || '[]')"),
                'passkey_rows': page.locator('#fixture-passkey-actions').count(),
                'totp_rows': page.locator('#fixture-totp-actions').count(),
                'dialogs': page.locator('[role="dialog"]:visible').count(),
            })

        # Browser traffic is routed above and the context is offline. Guard Python
        # sockets too, so a future non-browser cleanup path cannot reach a service.
        blocked = AssertionError('Unexpected Python network access in offline cleanup')
        with (
            ExitStack() as guards,
            patch.object(cleanup, '_verify_active_identity') as verify_identity,
            patch.object(humanize, 'ENABLE_HUMANIZE_DELAY', False),
            patch.object(socket.socket, 'connect', side_effect=blocked) as connect,
            patch.object(socket.socket, 'connect_ex', side_effect=blocked) as connect_ex,
            patch.object(socket, 'getaddrinfo', side_effect=blocked) as resolve,
            patch.object(driver, 'execute_script', wraps=driver.execute_script) as scripts,
        ):
            # APIRequestContext bypasses browser routing and offline mode.
            api_calls = [guards.enter_context(patch.object(APIRequestContext, method, side_effect=blocked))
                         for method in ('fetch', 'get', 'post', 'put', 'patch', 'delete', 'head')]
            result = cleanup.run_twofa_security_cleanup(
                driver,
                expected_email='owner@example.invalid',
                password='fixture-password',
                totp_secret='JBSWY3DPEHPK3PXP',
                checkpoint=checkpoint,
            )

        self.assertEqual(verify_identity.call_args_list, [call(driver, 'owner@example.invalid')] * 4)
        for network_call in (connect, connect_ex, resolve, *api_calls):
            network_call.assert_not_called()
        self.assertEqual(result, {
            'status': 'complete', 'passkeys_removed': True,
            'logout_all_confirmed': True, 'removed_count': 1,
            'error': None, 'retryable': False,
        })
        self.assertIs(driver.page, page)
        self.assertEqual(self.context.pages, [page])
        self.assertTrue(all(snapshot['page'] is page for snapshot in checkpoints))
        self.assertEqual(page.url, _BASE_URL + '/')
        self.assertEqual(page.get_by_role('button', name='Đăng nhập' if locale == 'vi' else 'Log in').count(), 1)
        self.assertEqual(page.get_by_role('button', name='Đăng ký' if locale == 'vi' else 'Sign up').count(), 1)

        self.assertEqual([item['stage'] for item in checkpoints], [
            'passkey_submitted', 'passkey_submitted', 'passkey_submitted', 'pending', 'passkeys_removed',
            'logout_submitted', 'logout_submitted', 'complete',
        ])
        self.assertEqual([item['facts'] for item in checkpoints], [
            {'passkeys_removed': False, 'logout_all_confirmed': False, 'removed_count': 0},
            {'passkeys_removed': False, 'logout_all_confirmed': False, 'removed_count': 0},
            {'passkeys_removed': False, 'logout_all_confirmed': False, 'removed_count': 0},
            {'passkeys_removed': False, 'logout_all_confirmed': False, 'removed_count': 1},
            {'passkeys_removed': True, 'logout_all_confirmed': False, 'removed_count': 1},
            {'passkeys_removed': True, 'logout_all_confirmed': False, 'removed_count': 1},
            {'passkeys_removed': True, 'logout_all_confirmed': False, 'removed_count': 1},
            {'passkeys_removed': True, 'logout_all_confirmed': True, 'removed_count': 1},
        ])
        self.assertEqual([[event['name'] for event in item['events']] for item in checkpoints], [
            [],
            ['passkey-menu'],
            ['passkey-menu', 'passkey-delete'],
            ['passkey-menu', 'passkey-delete', 'passkey-confirm'],
            ['passkey-menu', 'passkey-delete', 'passkey-confirm'],
            ['passkey-menu', 'passkey-delete', 'passkey-confirm'],
            ['passkey-menu', 'passkey-delete', 'passkey-confirm', 'logout-all'],
            ['passkey-menu', 'passkey-delete', 'passkey-confirm', 'logout-all', 'logout-confirm'],
        ])
        self.assertEqual([item['passkey_rows'] for item in checkpoints[:5]], [1, 1, 1, 0, 0])
        self.assertEqual([item['totp_rows'] for item in checkpoints[:5]], [1, 1, 1, 1, 1])
        self.assertEqual([item['dialogs'] for item in checkpoints], [0, 0, 1, 0, 0, 0, 1, 0])
        self.assertEqual([item['url'] for item in checkpoints], [
            *([_BASE_URL + _PASSKEYS_PATH] * 5),
            *([_BASE_URL + _SESSIONS_PATH] * 2),
            _BASE_URL + '/',
        ])
        events = checkpoints[-1]['events']
        self.assertTrue(all(event['trusted'] and event['visible'] for event in events))
        self.assertEqual([event['url'] for event in events], [
            *([_BASE_URL + _PASSKEYS_PATH] * 3),
            *([_BASE_URL + _SESSIONS_PATH] * 2),
        ])
        self.assertEqual(self.requests, [
            ('GET', 'document', _BASE_URL + _SIGNED_IN_PATH),
            ('GET', 'document', _BASE_URL + _PASSKEYS_PATH),
            ('GET', 'document', _BASE_URL + _SESSIONS_PATH),
        ])

        # Inspect both every executed driver script and all cleanup script constants,
        # including the menu and step-up scripts, for prohibited network operations.
        sources = [call.args[0] for call in scripts.call_args_list]
        sources.extend(value for module in (passkey_ui, logout_ui, step_up)
                       for name, value in vars(module).items()
                       if name.endswith('_SCRIPT') and isinstance(value, str))
        self.assertTrue(sources)
        for source in sources:
            with self.subTest(script=source[:40]):
                self.assertNotRegex(source, r'(?i)\bfetch\s*\(|\bnew\s+XMLHttpRequest\s*\(|\bsendBeacon\s*\(')
                self.assertNotRegex(source, r'(?i)/(?:backend-api|api|auth/logout)(?:/|\b)')
                self.assertNotRegex(source, r'(?i)/(?:logout|log[-_]?out|sign[-_]?out)(?:/|\b)')

    def test_vietnamese_roxy_security_cleanup_uses_visible_controls(self):
        self._run_complete_cleanup('vi')

    def test_english_roxy_security_cleanup_uses_visible_controls(self):
        self._run_complete_cleanup('en')

    def test_selection_mutation_after_checkpoint_blocks_destructive_passkey_click(self):
        markup = """
          <main aria-busy="false"><div class="content-ymUHGU">
            <div class="headerRow"><h1>Passkeys and security keys</h1>
              <p>See all active passkeys and security keys</p>
              <button type="button" aria-label="Add a passkey or security key">Add</button>
            </div>
            <div data-passkey-list="true" aria-busy="false">
              <div class="@container/settings-row" data-type="passkey" data-passkey-id="fixture-key-1">
                <span>Fixture Key</span>
                <button type="button" id="fixture-passkey-actions" aria-haspopup="menu"
                  aria-controls="fixture-passkey-menu" aria-label="Actions for Fixture Key"><svg></svg></button>
                <div role="menu" id="fixture-passkey-menu" hidden>
                  <div role="menuitem" id="fixture-passkey-delete">Delete</div>
                </div>
              </div>
            </div>
          </div></main>
          <script>
            window.fixtureDeleteClicks = 0;
            document.addEventListener('click', event => {
              if (event.target.closest('#fixture-passkey-actions')) {
                document.getElementById('fixture-passkey-menu').hidden = false;
              } else if (event.target.closest('#fixture-passkey-delete')) {
                window.fixtureDeleteClicks++;
              }
            });
          </script>
        """
        for mutation in ("identity", "menu"):
            with self.subTest(mutation=mutation):
                self.pages = {_BASE_URL + _PASSKEYS_PATH: markup}
                page = self._page_with_markup(_PASSKEYS_PATH, markup)
                driver = BrowserSeleniumDriver(self.browser, self.context, page)
                initial_state = passkey_ui._inspect_passkey_view(driver)
                self.assertTrue(initial_state.get('loaded'), initial_state)
                self.assertEqual(initial_state['target_label'], 'Fixture Key', repr(initial_state))
                self.assertEqual(initial_state['delete_key'], 'passkey:fixture-key-1')
                checkpoints = 0
                blocked = AssertionError('Unexpected Python network access in offline selection test')

                def checkpoint(_stage, _facts, *, _mutation=mutation, _page=page):
                    nonlocal checkpoints
                    checkpoints += 1
                    if checkpoints != 2:
                        return
                    if _mutation == "identity":
                        _page.locator('[data-passkey-id]').evaluate(
                            "row => row.setAttribute('data-passkey-id', 'fixture-key-2')",
                        )
                    else:
                        _page.locator('#fixture-passkey-actions').evaluate(
                            "trigger => trigger.setAttribute('aria-controls', 'other-menu')",
                        )

                with (
                    ExitStack() as guards,
                    patch.object(humanize, 'ENABLE_HUMANIZE_DELAY', False),
                    patch.object(socket.socket, 'connect', side_effect=blocked) as connect,
                    patch.object(socket.socket, 'connect_ex', side_effect=blocked) as connect_ex,
                    patch.object(socket, 'getaddrinfo', side_effect=blocked) as resolve,
                ):
                    api_calls = [guards.enter_context(patch.object(APIRequestContext, method, side_effect=blocked))
                                 for method in ('fetch', 'get', 'post', 'put', 'patch', 'delete', 'head')]
                    with self.assertRaises(cleanup._CleanupError) as error:
                        passkey_ui._delete_passkey(
                            driver,
                            password='fixture-password',
                            totp_secret='JBSWY3DPEHPK3PXP',
                            checkpoint=checkpoint,
                            removed_count=0,
                        )

                self.assertEqual(error.exception.code, 'action_uncertain')
                self.assertTrue(error.exception.submitted)
                self.assertEqual(checkpoints, 2)
                self.assertEqual(page.evaluate('window.fixtureDeleteClicks'), 0)
                self.assertEqual(page.locator('#fixture-passkey-actions').count(), 1)
                for network_call in (connect, connect_ex, resolve, *api_calls):
                    network_call.assert_not_called()

    def test_logout_control_mutation_after_checkpoint_blocks_click(self):
        for mutation in ('disable', 'replace', 'relabel', 'navigate'):
            with self.subTest(mutation=mutation):
                request_start = len(self.requests)
                self.pages = _fixture_pages('en', with_passkey=False)
                page = self.context.new_page()
                try:
                    page.goto(_BASE_URL + _SIGNED_IN_PATH, wait_until='domcontentloaded')
                    driver = BrowserSeleniumDriver(self.browser, self.context, page)
                    checkpoints = []
                    blocked = AssertionError('Unexpected Python network access in offline logout test')

                    def checkpoint(stage, facts, *, captured_page=page, captured_mutation=mutation, snapshots=checkpoints):
                        snapshots.append((stage, dict(facts)))
                        if stage != 'logout_submitted':
                            return
                        control = captured_page.locator('[data-fixture-control="logout-all"]')
                        if captured_mutation == 'disable':
                            control.evaluate('button => { button.disabled = true; }')
                        elif captured_mutation == 'replace':
                            control.evaluate('button => button.replaceWith(button.cloneNode(true))')
                        elif captured_mutation == 'relabel':
                            control.evaluate("button => { button.textContent = 'Changed action'; }")
                        else:
                            captured_page.evaluate("history.replaceState(null, '', '/settings/profile')")

                    with (
                        ExitStack() as guards,
                        patch.object(cleanup, '_verify_active_identity') as verify_identity,
                        patch.object(humanize, 'ENABLE_HUMANIZE_DELAY', False),
                        patch.object(socket.socket, 'connect', side_effect=blocked) as connect,
                        patch.object(socket.socket, 'connect_ex', side_effect=blocked) as connect_ex,
                        patch.object(socket, 'getaddrinfo', side_effect=blocked) as resolve,
                        patch.object(step_up, 'verify_initial_control', wraps=step_up.verify_initial_control) as verify,
                        patch.object(step_up, 'confirm_current_action', wraps=step_up.confirm_current_action) as confirm,
                        patch.object(logout_ui, '_wait_for_logged_out_ui', wraps=logout_ui._wait_for_logged_out_ui) as wait,
                    ):
                        api_calls = [guards.enter_context(patch.object(APIRequestContext, method, side_effect=blocked))
                                     for method in ('fetch', 'get', 'post', 'put', 'patch', 'delete', 'head')]
                        result = cleanup.run_twofa_security_cleanup(
                            driver,
                            expected_email='owner@example.invalid',
                            password='fixture-password',
                            totp_secret='JBSWY3DPEHPK3PXP',
                            resume_stage='passkeys_removed',
                            checkpoint=checkpoint,
                        )

                    self.assertEqual(verify_identity.call_args_list, [call(driver, 'owner@example.invalid')] * 4)
                    for network_call in (connect, connect_ex, resolve, *api_calls):
                        network_call.assert_not_called()
                    self.assertEqual(result, {
                        'status': 'uncertain', 'passkeys_removed': True,
                        'logout_all_confirmed': False, 'removed_count': 0,
                        'error': 'action_uncertain', 'retryable': False,
                    })
                    self.assertEqual(checkpoints, [('logout_submitted', {
                        'passkeys_removed': True, 'logout_all_confirmed': False, 'removed_count': 0,
                    })])
                    self.assertEqual(page.evaluate("JSON.parse(sessionStorage.getItem('fixture-events') || '[]')"), [])
                    self.assertEqual(page.locator('[role="dialog"]').count(), 0)
                    verify.assert_called_once()
                    confirm.assert_not_called()
                    wait.assert_not_called()
                    self.assertEqual(page.url, _BASE_URL + (
                        _SIGNED_IN_PATH if mutation == 'navigate' else _SESSIONS_PATH
                    ))
                    self.assertEqual(self.requests[request_start:], [
                        ('GET', 'document', _BASE_URL + _SIGNED_IN_PATH),
                        ('GET', 'document', _BASE_URL + _PASSKEYS_PATH),
                        ('GET', 'document', _BASE_URL + _SESSIONS_PATH),
                    ])
                finally:
                    page.close()

    def test_expired_session_guest_page_without_confirmation_is_uncertain(self):
        self.pages = _fixture_pages('en', with_passkey=False)
        self.pages[_BASE_URL + _SESSIONS_PATH] = '''
          <main><h1>Active sessions</h1>
            <button type="button" data-fixture-control="logout-all">Log out all devices</button>
          </main>
          <script>
            document.addEventListener('click', event => {
              if (!event.target.closest('[data-fixture-control="logout-all"]')) return;
              history.replaceState(null, '', '/auth/login');
              document.body.innerHTML = '<main><h1>Log in</h1>'
                + '<form><input type="email" autocomplete="username"></form>'
                + '<button type="button">Log in</button>'
                + '<button type="button">Sign up</button></main>';
            });
          </script>
        '''
        page = self.context.new_page()
        self.addCleanup(page.close)
        page.goto(_BASE_URL + _SIGNED_IN_PATH, wait_until='domcontentloaded')
        driver = BrowserSeleniumDriver(self.browser, self.context, page)
        checkpoints = []
        blocked = AssertionError('Unexpected Python network access in offline cleanup')
        with (
            ExitStack() as guards,
            patch.object(cleanup, '_verify_active_identity') as verify_identity,
            patch.object(humanize, 'ENABLE_HUMANIZE_DELAY', False),
            patch.object(socket.socket, 'connect', side_effect=blocked) as connect,
            patch.object(socket.socket, 'connect_ex', side_effect=blocked) as connect_ex,
            patch.object(socket, 'getaddrinfo', side_effect=blocked) as resolve,
            patch.object(step_up, '_STEP_UP_WAIT_ATTEMPTS', 1),
            patch.object(step_up.time, 'sleep'),
        ):
            api_calls = [guards.enter_context(patch.object(APIRequestContext, method, side_effect=blocked))
                         for method in ('fetch', 'get', 'post', 'put', 'patch', 'delete', 'head')]
            result = cleanup.run_twofa_security_cleanup(
                driver,
                expected_email='owner@example.invalid',
                password='fixture-password',
                totp_secret='JBSWY3DPEHPK3PXP',
                resume_stage='passkeys_removed',
                checkpoint=lambda stage, facts: checkpoints.append((stage, dict(facts))),
            )

        self.assertEqual(verify_identity.call_args_list, [call(driver, 'owner@example.invalid')] * 4)
        for network_call in (connect, connect_ex, resolve, *api_calls):
            network_call.assert_not_called()
        self.assertEqual(result['status'], 'uncertain')
        self.assertEqual(result['error'], 'action_uncertain')
        self.assertTrue(logout_ui._inspect_logged_out_ui(driver))
        self.assertFalse(result['logout_all_confirmed'])
        self.assertEqual([stage for stage, _facts in checkpoints], ['logout_submitted'])
        self.assertEqual(page.url, _BASE_URL + '/auth/login')
        self.assertEqual(self.requests, [
            ('GET', 'document', _BASE_URL + _SIGNED_IN_PATH),
            ('GET', 'document', _BASE_URL + _PASSKEYS_PATH),
            ('GET', 'document', _BASE_URL + _SESSIONS_PATH),
        ])

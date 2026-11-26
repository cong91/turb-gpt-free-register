"""Offline DOM regressions for the observed ChatGPT security settings views."""
from __future__ import annotations

from unittest.mock import Mock, patch

from core import browser_twofa_security_logout as logout_ui
from core import browser_twofa_security_passkeys as passkey_ui
from core.cloakbrowser_driver import BrowserSeleniumDriver
from tests.browser_twofa_security_dom_fixture import (
    _PASSKEYS_PATH,
    _SESSIONS_PATH,
    _SIGNED_IN_PATH,
    SecurityDomFixture,
)


def _passkeys_markup(locale: str, *, loading: bool = False) -> str:
    if locale == "vi":
        heading = "Mã khóa truy cập và khóa bảo mật"
        description = "Xem tất cả mã khóa bảo mật và mã khóa truy cập đang hoạt động"
        add_label = "Thêm mã khoá truy cập hoặc mã khoá bảo mật"
        add_text = "Thêm"
        sidebar_heading = "Khóa bảo mật"
        sidebar_button = "Xóa YubiKey"
        loading_text = "Đang tải..."
    else:
        heading = "Passkeys and security keys"
        description = "See all active passkeys and security keys"
        add_label = "Add a passkey or security key"
        add_text = "Add"
        sidebar_heading = "Security keys"
        sidebar_button = "Remove YubiKey"
        loading_text = "Loading..."

    loading_contents = f"<span>{loading_text}</span>" if loading else ""
    busy_attribute = ' aria-busy="true"' if loading else ""
    root_busy = "true" if loading else "false"
    return f"""
      <div>
        <aside>
          <h2>{sidebar_heading}</h2>
          <button type="button">{sidebar_button}</button>
        </aside>
        <main aria-busy="{root_busy}">
          <div class="content-ymUHGU">
            <div class="headerRow">
              <h1>{heading}</h1>
              <p>{description}</p>
              <button type="button" aria-label="{add_label}">{add_text}</button>
            </div>
            <div data-passkey-list="true" aria-busy="{'true' if loading else 'false'}"{busy_attribute}>{loading_contents}</div>
          </div>
        </main>
      </div>
    """


def _populated_passkeys_markup(locale: str) -> tuple[str, dict[str, str]]:
    if locale == "vi":
        heading = "Mã khóa truy cập và khóa bảo mật"
        description = "Xem tất cả mã khóa bảo mật và mã khóa truy cập đang hoạt động"
        add_label = "Thêm mã khoá truy cập hoặc mã khoá bảo mật"
        add_text = "Thêm"
        totp_name = "Ứng dụng xác thực"
        totp_action = "Hành động cho ứng dụng xác thực"
        passkey_action = "Hành động cho Fixture Key"
        rename = "Đặt lại tên"
        delete = "Xoá"
        confirm_heading = "Xoá mã khóa truy cập Fixture Key?"

        confirm = "Gỡ"
    else:
        heading = "Passkeys and security keys"
        description = "See all active passkeys and security keys"
        add_label = "Add a passkey or security key"
        add_text = "Add"
        totp_name = "Authenticator app"
        totp_action = "Actions for authenticator app"
        passkey_action = "Actions for Fixture Key"
        rename = "Rename"
        delete = "Delete"
        confirm_heading = "Delete passkey Fixture Key?"
        confirm = "Delete"

    markup = f''' 
      <main>
        <div class="content-ymUHGU">
          <div class="headerRow">
            <h1>{heading}</h1>
            <p>{description}</p>
            <button type="button" aria-label="{add_label}">{add_text}</button>
          </div>
          <div data-passkey-list="true" aria-busy="false">
            <div class="@container/settings-row" data-type="totp">
              <span>{totp_name}</span>
              <button type="button" id="fixture-totp-actions" aria-haspopup="menu" aria-controls="fixture-totp-menu" aria-label="{totp_action}"><svg aria-hidden="true"></svg></button>
              <div role="menu" id="fixture-totp-menu" hidden>
                <div role="menuitem">{rename}</div>
                <div role="menuitem">{delete}</div>
              </div>
            </div>
            <div class="@container/settings-row" data-type="passkey">
              <span>Fixture Key</span>
              <button type="button" id="fixture-passkey-actions" aria-haspopup="menu" aria-controls="fixture-passkey-menu" aria-label="{passkey_action}"><svg aria-hidden="true"></svg></button>
              <div role="menu" id="fixture-passkey-menu" hidden>
                <div role="menuitem" id="fixture-passkey-rename">{rename}</div>
                <div role="menuitem" id="fixture-passkey-delete">{delete}</div>
              </div>
            </div>
          </div>
        </div>
      </main>
      <script>
        document.addEventListener('click', event => {{
          const deleteItem = event.target.closest('#fixture-passkey-delete');
          if (deleteItem) {{
            const dialog = document.createElement('div');
            dialog.setAttribute('role', 'dialog');
            dialog.setAttribute('aria-modal', 'true');
            dialog.innerHTML = '<h2>{confirm_heading}</h2>'
              + '<button type="button" id="fixture-remove-confirm">{confirm}</button>'
              + '<button type="button">Hủy</button>';
            document.body.append(dialog);
            return;
          }}
          const confirmButton = event.target.closest('#fixture-remove-confirm');
          if (confirmButton) {{
            const row = document.getElementById('fixture-passkey-actions')
              .closest('[class="@container/settings-row"]');
            if (row) row.remove();
            const dialog = confirmButton.closest('[role="dialog"]');
            if (dialog) dialog.remove();
            return;
          }}
          const action = event.target.closest('button[aria-label]');
          if (!action) return;
          const row = action.closest('[class="@container/settings-row"]');
          if (row) row.querySelector('[role="menu"]').hidden = false;
        }});
      </script>
    '''
    return markup, {
        "rename": rename,
        "delete": delete,
        "passkey_action": passkey_action,
        "confirm": confirm,
    }


def _sessions_markup(locale: str, *, logout_all_label: str | None = None) -> str:
    if locale == "vi":
        heading = "Phiên đang hoạt động"
        logout_label = "Đăng xuất"
        logout_all_label = logout_all_label or "Đăng xuất tất cả"
    else:
        heading = "Active sessions"
        logout_label = "Log out"
        logout_all_label = logout_all_label or "Log out all devices"

    return f"""
      <main class="scrolling-container">
        <div class="header-wrapper">
          <div class="headerRow"><h1>{heading}</h1></div>
        </div>
        <div class="session-actions">
          <div class="session-row">
            <button type="button" data-fixture-control="logout-one">{logout_label}</button>
            <button type="button" data-fixture-control="logout-all">{logout_all_label}</button>
          </div>
        </div>
      </main>
    """


class _PageDriver:
    def __init__(self, page):
        self.page = page

    @property
    def current_url(self):
        return self.page.url

    def execute_script(self, script, *_args):
        return self.page.evaluate("script => new Function(script)()", script)


class TwofaSecurityLiveDomTests(SecurityDomFixture):
    @staticmethod
    def _passkey_state(page):
        return page.evaluate(
            """script => {
              const state = new Function(script)();
              return {
                loaded: state.loaded,
                loading: state.loading,
                error: state.error,
                ambiguous: state.ambiguous,
                empty: state.empty,
                rows: state.rows,
              };
            }""",
            passkey_ui._PASSKEY_VIEW_SCRIPT,
        )

    def test_observed_empty_passkey_view_is_recognized_in_vietnamese_and_english(self):
        for locale in ("vi", "en"):
            with self.subTest(locale=locale):
                page = self._page_with_markup(_PASSKEYS_PATH, _passkeys_markup(locale))
                self.assertEqual(page.locator("ul, ol, [role='list']").count(), 0)

                state = self._passkey_state(page)

                self.assertTrue(state["loaded"])
                self.assertFalse(state["loading"])
                self.assertFalse(state["error"])
                self.assertTrue(state["empty"])
                self.assertEqual(state["rows"], [])

    def test_unrecognized_visible_passkey_row_is_not_reported_as_empty(self):
        for locale in ("vi", "en"):
            with self.subTest(locale=locale):
                markup = _passkeys_markup(locale).replace(
                    '<div data-passkey-list="true" aria-busy="false"></div>',
                    '<div data-passkey-list="true" aria-busy="false">'
                    '<div class="@container/settings-row"><span>Unknown Key</span>'
                    '<button type="button" aria-label="Manage credential">⋯</button></div></div>',
                )
                page = self._page_with_markup(_PASSKEYS_PATH, markup)
                state = self._passkey_state(page)
                self.assertTrue(state["loaded"])
                self.assertFalse(state["empty"])
                self.assertEqual(state["rows"], [])

    def test_nested_unknown_credentials_and_conflicting_empty_text_fail_closed(self):
        cases = (
            ('<div><p>No passkeys</p><div>YubiKey security key'
             '<button type="button">Manage</button></div></div>'),
            ('<div><p>No passkeys</p><div><button type="button" aria-label="">'
             '<svg aria-hidden="true"></svg></button></div></div>'),
            '<div>No passkeys backup key<button type="button">Manage</button></div>',
            ('<div data-type="totp" data-passkey-id="fixture">Security key'
             '<button type="button">Manage</button></div>'),
            ('<div data-testid="totp-group"><div>Authenticator app</div>'
             '<div>YubiKey security key<button type="button">Manage</button></div></div>'),
            ('<div data-type="totp" class="settings-row"><span>Authenticator app</span>'
             '<div>Unidentified device</div></div>'),
            '<p data-passkey-id="fixture">No passkeys</p>',
            '<span data-credential-id="fixture">No passkeys</span>',
            '<p><span data-passkey-id="fixture">No passkeys</span></p>',
            '<p><span data-testid="passkey-row">No passkeys</span></p>',
            ('<div data-type="totp" class="settings-row">'
             '<span data-credential-type="webauthn">Authenticator app</span></div>'),
            ('<div data-type="totp" data-kind="passkey" class="settings-row">'
             '<span>Authenticator app</span><button aria-label="Actions for authenticator app"></button></div>'),
            ('<div data-type="passkey" class="settings-row"><span>Known passkey</span>'
             '<button>Remove</button><div data-credential-type="webauthn">YubiKey</div></div>'),
            ('<div data-type="passkey" class="settings-row"><span>Known passkey</span>'
             '<button>Remove</button><div>Unidentified device</div></div>'),
            ('<div data-type="passkey" data-credential-type="totp" class="settings-row">'
             '<span>Known passkey</span><button>Remove</button></div>'),
            ('<div data-type="passkey" data-kind="recovery" class="settings-row">'
             '<span>Recovery factor</span><button aria-label="Remove recovery factor">Remove</button></div>'),
            ('<div data-passkey-id="fixture" data-kind="password" class="settings-row">'
             '<span>Password</span><button aria-label="Remove password">Remove</button></div>'),
            ('<div class="settings-row"><span>Recovery factor</span>'
             '<button aria-label="Remove recovery factor">Remove</button>'
             '<div>Passkey on YubiKey</div></div>'),
            ('<div data-type="passkey" class="settings-row"><span>Known passkey</span>'
             '<button>Remove</button><span role="link">Other action</span></div>'),
            ('<div data-type="totp" class="settings-row"><span>Authenticator app</span>'
             'YubiKey device <button aria-label="Actions for authenticator app"></button></div>'),
            ('<div data-type="totp" class="settings-row" data-testid="passkey-row">'
             '<span>Authenticator app</span><button aria-label="Actions for authenticator app"></button></div>'),
            '<p aria-label="YubiKey credential">No passkeys</p>',
            ('<div data-type="passkey" class="settings-row"><span>Known passkey</span>'
             '<button>Remove</button> YubiKey security key</div>'),
        )
        for contents in cases:
            with self.subTest(contents=contents):
                markup = _passkeys_markup("en").replace(
                    '<div data-passkey-list="true" aria-busy="false"></div>',
                    f'<div data-passkey-list="true" aria-busy="false">{contents}</div>',
                )
                state = self._passkey_state(self._page_with_markup(_PASSKEYS_PATH, markup))
                self.assertTrue(state["ambiguous"])
                self.assertFalse(state["empty"])

    def test_passkey_identity_is_stable_across_name_changes(self):
        markup = _passkeys_markup("en").replace(
            '<div data-passkey-list="true" aria-busy="false"></div>',
            '<div data-passkey-list="true" aria-busy="false">'
            '<div data-type="passkey" data-passkey-id="fixture-a"><span>First key</span>'
            '<button type="button">Remove</button></div>'
            '<div data-type="passkey" data-passkey-id="fixture-b"><span>Second key</span>'
            '<button type="button">Remove</button></div></div>',
        )
        page = self._page_with_markup(_PASSKEYS_PATH, markup)
        driver = BrowserSeleniumDriver(self.browser, self.context, page)
        before = self._passkey_state(page)
        self.assertFalse(before["ambiguous"])
        keys = {row["key"] for row in before["rows"]}
        target_key = before["rows"][0]["key"]
        page.locator('[data-passkey-id="fixture-b"]').evaluate("node => node.remove()")
        page.locator('[data-passkey-id="fixture-a"] span').evaluate(
            "node => { node.textContent = 'First key renamed'; }"
        )
        with patch.object(passkey_ui.time, "sleep"):
            self.assertFalse(passkey_ui._wait_for_passkey_state(
                driver, target_key=target_key, before_keys=keys, expect_empty=False, attempts=1,
            ))
        self.assertEqual(page.locator('[data-passkey-id="fixture-a"]').count(), 1)

    def test_replacing_passkey_list_never_proves_deletion(self):
        for remaining in (False, True):
            with self.subTest(remaining=remaining):
                rows = (
                    '<div data-type="passkey" data-passkey-id="fixture-a"><span>First key</span>'
                    '<button type="button">Remove</button></div>'
                )
                if remaining:
                    rows += (
                        '<div data-type="passkey" data-passkey-id="fixture-b"><span>Second key</span>'
                        '<button type="button">Remove</button></div>'
                    )
                markup = _passkeys_markup("en").replace(
                    '<div data-passkey-list="true" aria-busy="false"></div>',
                    f'<div data-passkey-list="true" aria-busy="false">{rows}</div>',
                )
                page = self._page_with_markup(_PASSKEYS_PATH, markup)
                driver = BrowserSeleniumDriver(self.browser, self.context, page)
                state = passkey_ui._inspect_passkey_view(driver)
                before_keys = {row["key"] for row in state["rows"]}
                selected = passkey_ui.selection_ui.capture_selection(
                    driver, state["delete_control"], key=state["delete_key"],
                    label=state["target_label"], keys=before_keys,
                )
                self.assertIsNotNone(selected)
                page.locator('[data-passkey-list]').evaluate(
                    """(list, keep) => {
                      const replacement = list.cloneNode(false);
                      if (keep) replacement.append(list.querySelector('[data-passkey-id="fixture-b"]').cloneNode(true));
                      list.replaceWith(replacement);
                    }""",
                    remaining,
                )
                with patch.object(passkey_ui.time, "sleep"):
                    self.assertFalse(passkey_ui._wait_for_passkey_state(
                        driver, target_key=state["delete_key"], before_keys=before_keys,
                        expect_empty=False, attempts=1, selection=selected,
                    ))

    def test_target_must_be_the_only_identity_that_disappears(self):
        markup = _passkeys_markup("en").replace(
            '<div data-passkey-list="true" aria-busy="false"></div>',
            '<div data-passkey-list="true" aria-busy="false">'
            '<div data-type="passkey" data-passkey-id="fixture-a"><span>First key</span>'
            '<button type="button">Remove</button></div>'
            '<div data-type="passkey" data-passkey-id="fixture-b"><span>Second key</span>'
            '<button type="button">Remove</button></div>'
            '<div data-type="passkey" data-passkey-id="fixture-c"><span>Third key</span>'
            '<button type="button">Remove</button></div></div>',
        )
        page = self._page_with_markup(_PASSKEYS_PATH, markup)
        driver = BrowserSeleniumDriver(self.browser, self.context, page)
        before = self._passkey_state(page)
        keys = {row["key"] for row in before["rows"]}
        target_key = before["rows"][0]["key"]
        page.locator('[data-passkey-id="fixture-a"]').evaluate("node => node.remove()")
        page.locator('[data-passkey-id="fixture-b"]').evaluate("node => node.remove()")
        with patch.object(passkey_ui.time, "sleep"):
            self.assertFalse(passkey_ui._wait_for_passkey_state(
                driver, target_key=target_key, before_keys=keys, expect_empty=False, attempts=1,
            ))

    def test_multiple_passkeys_without_stable_ids_are_not_clicked(self):
        markup = _passkeys_markup("en").replace(
            '<div data-passkey-list="true" aria-busy="false"></div>',
            '<div data-passkey-list="true" aria-busy="false">'
            '<div data-type="passkey"><span>First key</span><button type="button">Remove</button></div>'
            '<div data-type="passkey"><span>Second key</span><button type="button">Remove</button></div>'
            '</div><script>window.fixtureClicks = 0; document.addEventListener("click", () => window.fixtureClicks++);</script>',
        )
        page = self._page_with_markup(_PASSKEYS_PATH, markup)
        driver = BrowserSeleniumDriver(self.browser, self.context, page)
        checkpoint = Mock()
        with self.assertRaises(passkey_ui._CleanupError) as error:
            passkey_ui.remove_all_passkeys(
                driver, password="fixture-password", totp_secret="fixture-totp",
                checkpoint=checkpoint, progress=None,
            )
        self.assertEqual(error.exception.code, "passkey_state_unknown")
        checkpoint.assert_not_called()
        self.assertEqual(page.evaluate("window.fixtureClicks"), 0)

    def test_unrecognized_list_never_checkpoints_passkeys_removed(self):
        markup = _passkeys_markup("en").replace(
            '<div data-passkey-list="true" aria-busy="false"></div>',
            '<div data-passkey-list="true" aria-busy="false"><div><p>No passkeys</p>'
            '<div>YubiKey security key<button type="button">Manage</button></div></div></div>',
        )
        page = self._page_with_markup(_PASSKEYS_PATH, markup)
        checkpoint = Mock()
        with self.assertRaises(passkey_ui._CleanupError) as error:
            passkey_ui.remove_all_passkeys(
                _PageDriver(page), password="fixture-password", totp_secret="fixture-totp",
                checkpoint=checkpoint, progress=None,
            )
        self.assertEqual(error.exception.code, "passkey_state_unknown")
        checkpoint.assert_not_called()
        self.assertEqual(page.get_by_text("YubiKey security key").count(), 1)

    def test_nested_known_and_unknown_siblings_remain_ambiguous_after_known_removal(self):
        contents = (
            '<div><p>No passkeys</p><div id="known" data-type="passkey">Known passkey'
            '<button type="button">Remove</button></div>'
            '<div>YubiKey security key<button type="button">Manage</button></div></div>'
        )
        markup = _passkeys_markup("en").replace(
            '<div data-passkey-list="true" aria-busy="false"></div>',
            f'<div data-passkey-list="true" aria-busy="false">{contents}</div>',
        )
        page = self._page_with_markup(_PASSKEYS_PATH, markup)
        self.assertTrue(self._passkey_state(page)["ambiguous"])
        page.locator("#known").evaluate("node => node.remove()")
        after = self._passkey_state(page)
        self.assertTrue(after["ambiguous"])
        self.assertFalse(after["empty"])

    def test_settled_header_or_unknown_list_cannot_prove_empty(self):
        contents = (
            ('<header data-testid="passkey-header" aria-busy="false"></header>'
             '<div>YubiKey security key<button type="button">Manage</button></div>'),
            ('<div data-testid="passkey-items" aria-busy="false">'
             '<div>YubiKey security key<button type="button">Manage</button></div></div>'),
            '<div data-passkey-list aria-busy="false" data-credential-id="fixture">YubiKey</div>',
            '<div data-testid="passkey-list-item" aria-busy="false" data-credential-id="fixture">YubiKey</div>',
            '<div data-passkey-list aria-busy="false" data-type="passkey" style="height:20px"></div>',
            '<div data-passkey-list aria-busy="false" role="button" style="height:20px"></div>',
            ('<div data-passkey-list aria-busy="false"></div>'
             '<div data-passkey-list aria-busy="false" data-credential-type="webauthn" style="height:20px"></div>'),
            ('<div data-passkey-list aria-busy="false"></div>'
             '<div data-passkey-list aria-busy="false" data-credential-id="fixture">YubiKey</div>'),
        )
        for content in contents:
            with self.subTest(content=content):
                markup = _passkeys_markup("en").replace(
                    '<div data-passkey-list="true" aria-busy="false"></div>', content,
                )
                state = self._passkey_state(self._page_with_markup(_PASSKEYS_PATH, markup))
                self.assertFalse(state["empty"])

    def test_heading_and_add_control_cannot_hide_credential_markers(self):
        cases = (
            ('<h1>Passkeys and security keys</h1>',
             '<h1>Passkeys and security keys <span data-credential-id="fixture">YubiKey</span></h1>'),
            ('<h1>Passkeys and security keys</h1>',
             '<h1 data-passkey-id="fixture">Passkeys and security keys</h1>'),
            ('<button type="button" aria-label="Add a passkey or security key">Add</button>',
             ('<button type="button" aria-label="Add a passkey or security key">'
              'Add <span data-credential-id="fixture">YubiKey</span></button>')),
        )
        for old, replacement in cases:
            with self.subTest(old=old, replacement=replacement):
                markup = _passkeys_markup("en").replace(old, replacement)
                state = self._passkey_state(self._page_with_markup(_PASSKEYS_PATH, markup))
                self.assertFalse(state["empty"])

    def test_description_cannot_hide_an_unrecognized_credential(self):
        markup = _passkeys_markup("en").replace(
            '<p>See all active passkeys and security keys</p>',
            '<p>See all active passkeys and security keys '
            '<span data-credential-id="fixture">YubiKey</span></p>',
        )
        state = self._passkey_state(self._page_with_markup(_PASSKEYS_PATH, markup))
        self.assertFalse(state["empty"])

    def test_decorative_icon_and_exact_empty_message_allow_empty(self):
        markup = _passkeys_markup("en").replace(
            '<div data-passkey-list="true" aria-busy="false"></div>',
            '<div data-passkey-list="true" aria-busy="false">'
            '<svg aria-hidden="true" width="24" height="24"></svg>'
            '<p>No passkeys</p></div>',
        )
        state = self._passkey_state(self._page_with_markup(_PASSKEYS_PATH, markup))
        self.assertFalse(state["ambiguous"])
        self.assertTrue(state["empty"])

    def test_passkey_row_and_credential_markers_without_actions_are_ambiguous(self):
        for marker in (
            'data-testid="passkey-row"',
            'data-credential-id="fixture-credential"',
        ):
            with self.subTest(marker=marker):
                markup = _passkeys_markup("en").replace(
                    '<div data-passkey-list="true" aria-busy="false"></div>',
                    f'<div data-passkey-list="true" aria-busy="false"><div {marker}>'
                    '<span>Stored credential</span></div></div>',
                )
                page = self._page_with_markup(_PASSKEYS_PATH, markup)
                state = self._passkey_state(page)
                self.assertTrue(state["loaded"])
                self.assertTrue(state["ambiguous"])
                self.assertFalse(state["empty"])
                self.assertEqual(state["rows"], [])

    def test_unrecognized_credential_candidate_blocks_other_known_actions(self):
        markup, _ = _populated_passkeys_markup("en")
        markup = markup.replace(
            "          </div>\n        </div>\n      </main>",
            '            <div data-testid="passkey-row"><span>Unknown credential</span></div>'
            "          </div>\n        </div>\n      </main>",
        )
        page = self._page_with_markup(_PASSKEYS_PATH, markup)
        state = self._passkey_state(page)
        self.assertTrue(state["loaded"])
        self.assertTrue(state["ambiguous"])
        self.assertFalse(state["empty"])

    def test_totp_testid_row_is_not_mistaken_for_unknown_passkey(self):
        markup = _passkeys_markup("en").replace(
            '<div></div>',
            '<div><div data-testid="totp-row"><span>Authenticator app</span></div></div>',
        )
        page = self._page_with_markup(_PASSKEYS_PATH, markup)
        state = self._passkey_state(page)
        self.assertTrue(state["loaded"])
        self.assertFalse(state["ambiguous"])
        self.assertTrue(state["empty"])

    def test_totp_words_in_passkey_name_cannot_create_false_empty_state(self):
        for name in ("My Authenticator", "2FA Key", "TOTP backup"):
            with self.subTest(name=name):
                markup, _ = _populated_passkeys_markup("en")
                markup = markup.replace("Fixture Key", name)
                page = self._page_with_markup(_PASSKEYS_PATH, markup)
                state = self._passkey_state(page)
                self.assertTrue(state["loaded"])
                self.assertFalse(state["empty"])
                self.assertEqual(state["rows"], [])

    def test_loading_passkey_view_is_not_reported_as_empty(self):
        for locale in ("vi", "en"):
            with self.subTest(locale=locale):
                page = self._page_with_markup(
                    _PASSKEYS_PATH,
                    _passkeys_markup(locale, loading=True),
                )

                state = self._passkey_state(page)

                self.assertTrue(state["loaded"])
                self.assertTrue(state["loading"])
                self.assertFalse(state["empty"])

    def test_populated_div_rows_open_and_identify_localized_passkey_delete(self):
        for locale in ("vi", "en"):
            with self.subTest(locale=locale):
                markup, labels = _populated_passkeys_markup(locale)
                page = self._page_with_markup(_PASSKEYS_PATH, markup)
                self.assertEqual(page.locator("ul, ol, [role='list']").count(), 0)
                self.assertEqual(page.locator("[class='@container/settings-row']").count(), 2)
                self.assertEqual(
                    page.get_by_text("Authenticator app", exact=True).count()
                    + page.get_by_text("Ứng dụng xác thực", exact=True).count(),
                    1,
                )

                row_state = page.evaluate(
                    """script => {
                      const state = new Function(script)();
                      return {
                        loaded: state.loaded,
                        rows: state.rows,
                        selectedPasskeyAction: state.delete_control === document.getElementById(
                          'fixture-passkey-actions'
                        ),
                        selectedTotpAction: state.delete_control === document.getElementById(
                          'fixture-totp-actions'
                        ),
                      };
                    }""",
                    passkey_ui._PASSKEY_VIEW_SCRIPT,
                )
                self.assertTrue(row_state["selectedPasskeyAction"])
                self.assertFalse(row_state["selectedTotpAction"])
                self.assertTrue(row_state["loaded"])
                self.assertIn("fixture key", " ".join(item["key"] for item in row_state["rows"]).casefold())

                page.get_by_role("button", name=labels["passkey_action"]).click()
                page.get_by_role("menuitem", name=labels["delete"]).wait_for(state="visible")
                menu_state = page.evaluate(
                    """script => {
                      const trigger = document.getElementById('fixture-passkey-actions');
                      const state = new Function(script)(trigger);
                      return {
                        selectedDelete: state === document.getElementById('fixture-passkey-delete'),
                        selectedTotpDelete: state === document.querySelector(
                          '#fixture-totp-menu [role="menuitem"]:last-child'
                        ),
                      };
                    }""",
                    passkey_ui._PASSKEY_MENU_SCRIPT,
                )
                self.assertTrue(menu_state["selectedDelete"])
                self.assertFalse(menu_state["selectedTotpDelete"])

                page.get_by_role("menuitem", name=labels["delete"]).click()
                page.get_by_role("dialog").get_by_role(
                    "button", name=labels["confirm"]
                ).click()
                self.assertEqual(page.locator("#fixture-passkey-actions").count(), 0)
                self.assertEqual(page.get_by_text("Fixture Key", exact=True).count(), 0)

    def test_logout_all_finds_the_exact_sibling_control_in_both_locales(self):
        for locale in ("vi", "en"):
            with self.subTest(locale=locale):
                page = self._page_with_markup(_SESSIONS_PATH, _sessions_markup(locale))
                state = page.evaluate(
                    """script => {
                      const state = new Function(script)();
                      return {
                        loaded: state.loaded,
                        loading: state.loading,
                        error: state.error,
                        foundLogoutAll: state.logout_control === document.querySelector(
                          '[data-fixture-control="logout-all"]'
                        ),
                        foundLogoutOne: state.logout_control === document.querySelector(
                          '[data-fixture-control="logout-one"]'
                        ),
                      };
                    }""",
                    logout_ui._SESSIONS_VIEW_SCRIPT,
                )

                self.assertTrue(state["loaded"])
                self.assertFalse(state["loading"])
                self.assertFalse(state["error"])
                self.assertTrue(state["foundLogoutAll"])
                self.assertFalse(state["foundLogoutOne"])

    def test_logout_all_accepts_english_sign_out_variants(self):
        for label in (
            "Log out all devices",
            "Log out of all devices",
            "Sign out all devices",
            "Sign out of all sessions",
        ):
            with self.subTest(label=label):
                page = self._page_with_markup(
                    _SESSIONS_PATH,
                    _sessions_markup("en", logout_all_label=label),
                )
                state = page.evaluate(
                    """script => {
                      const state = new Function(script)();
                      return {
                        loaded: state.loaded,
                        loading: state.loading,
                        error: state.error,
                        foundLogoutAll: state.logout_control === document.querySelector(
                          '[data-fixture-control="logout-all"]'
                        ),
                      };
                    }""",
                    logout_ui._SESSIONS_VIEW_SCRIPT,
                )

                self.assertTrue(state["loaded"])
                self.assertFalse(state["loading"])
                self.assertFalse(state["error"])
                self.assertTrue(state["foundLogoutAll"])









    def test_arbitrary_signed_in_page_is_not_reported_as_logged_out(self):
        markup = """
          <header>
            <span>owner@example.invalid</span>
            <button type="button">Log out all devices</button>
          </header>
          <main><h1>Settings</h1><p>Your account is signed in.</p></main>
        """
        page = self._page_with_markup(_SIGNED_IN_PATH, markup)

        logged_out = logout_ui._inspect_logged_out_ui(_PageDriver(page))

        self.assertIs(logged_out, False)

    def test_live_chatgpt_empty_passkey_view_with_yubikey_promo_is_settled_empty(self):
        markup = """
          <div class="flex-1 scrollbar-stable overflow-y-auto">
            <div class="shell-yWQKe6"><div class="content-ymUHGU">
              <div class="headerRow-4OaZM9">
                <div class="title-x3JvHx"><div class="titleContent-nEpGod">
                  <h1 class="text-default heading-xl">Mã khóa truy cập và khóa bảo mật</h1>
                  <div class="text-base leading-6 text-balance text-secondary">Xem tất cả mã khóa bảo mật và mã khóa truy cập đang hoạt động</div>
                </div></div>
                <div class="actions-hHaS5d"><div class="pageActions-Q2Fd0B">
                  <button type="button" aria-label="Thêm mã khoá truy cập hoặc mã khóa bảo mật">Thêm</button>
                </div></div>
              </div>
            </div></div>
            <div class="group/settings">
              <div id="security-yubikey" data-settings-search-entry="security-yubikey" role="group" aria-label="Mua bộ YubiKey">
                <aside>
                  <h3>Mua bộ YubiKey</h3>
                  <div>Mã khóa bảo mật phần cứng mang đến khả năng bảo vệ mạnh mẽ nhất</div>
                  <button type="button">Đặt mua YubiKey</button>
                </aside>
              </div>
            </div>
          </div>
        """
        page = self._page_with_markup(_PASSKEYS_PATH, markup)
        state = self._passkey_state(page)
        self.assertTrue(state["loaded"])
        self.assertFalse(state["loading"])
        self.assertFalse(state["error"])
        self.assertFalse(state["ambiguous"])
        self.assertTrue(state["empty"])
        self.assertEqual(state["rows"], [])

    def test_live_chatgpt_populated_passkey_row_and_vietnamese_logout_modal(self):
        passkeys_markup = """
          <div class="flex-1 scrollbar-stable overflow-y-auto">
            <div class="shell-yWQKe6"><div class="content-ymUHGU">
              <div class="headerRow-4OaZM9">
                <div class="title-x3JvHx"><div class="titleContent-nEpGod">
                  <h1 class="text-default heading-xl">Passkeys &amp; security keys</h1>
                  <div class="text-base">See all the active security keys and passkeys</div>
                </div></div>
                <div class="actions-hHaS5d"><div class="pageActions-Q2Fd0B">
                  <button type="button" aria-label="Add a passkey or security key">Add</button>
                </div></div>
              </div>
            </div></div>
            <div class="group/settings">
              <div class="flex flex-col">
                <div class="row-doxw6j" id="live-passkey-row">
                  <span class="icon-PS1yxX" aria-hidden="true"></span>
                  <div class="body-Fzy8zZ">
                    <div class="title-fjlFiD">iCloud Keychain</div>
                    <div class="details-zWpYbV"><span>Đã thêm: 25 thg 11, 2026</span></div>
                  </div>
                  <div class="controls-YmDqjc">
                    <button type="button" id="live-passkey-trigger" aria-haspopup="menu" aria-label="Hành động cho iCloud Keychain"></button>
                  </div>
                </div>
              </div>
              <div id="security-yubikey" data-settings-search-entry="security-yubikey">
                <aside><h3>Get a YubiKey bundle</h3><button type="button">Order a YubiKey</button></aside>
              </div>
            </div>
          </div>
          <script>
            document.getElementById('live-passkey-row')['__reactFiber$test'] = {key: 'factor-pk-1', return: null};
          </script>
        """
        page = self._page_with_markup(_PASSKEYS_PATH, passkeys_markup)
        state = self._passkey_state(page)
        self.assertTrue(state["loaded"])
        self.assertFalse(state["ambiguous"])
        self.assertFalse(state["empty"])
        self.assertEqual(state["rows"], [{"key": "passkey:factor-pk-1"}])

        sessions_markup = _sessions_markup("vi", logout_all_label="Đăng xuất tất cả")
        sessions_page = self._page_with_markup(_SESSIONS_PATH, sessions_markup)
        sessions_driver = BrowserSeleniumDriver(self.browser, self.context, sessions_page)
        sessions_state = logout_ui._inspect_sessions_view(sessions_driver)
        self.assertTrue(sessions_state["loaded"])
        self.assertIsNotNone(sessions_state["logout_control"])
        from core import browser_twofa_security_step_up as step_up
        origin = step_up.capture_action_origin(sessions_driver, sessions_state["logout_control"], action="logout")
        sessions_page.evaluate("""() => {
          const dialog = document.createElement('div');
          dialog.setAttribute('role', 'dialog');
          dialog.className = 'codex-dialog heightAnimated-LhPH1S';
          dialog.setAttribute('data-dialog-height-ready', 'true');
          dialog.innerHTML = '<form><h2>Đăng xuất khỏi mọi thiết bị?</h2>'
            + '<button type="button">Huỷ</button>'
            + '<button type="submit">Đăng xuất khỏi mọi thiết bị</button></form>';
          document.body.append(dialog);
        }""")
        modal_state = step_up._inspect_step_up(sessions_driver, "logout", origin.token)
        self.assertTrue(modal_state["origin_valid"])
        self.assertTrue(modal_state["confirm_distinct"])
        self.assertIsNotNone(modal_state["confirm_control"])

    def test_live_chatgpt_japanese_passkeys_and_sessions_ui_recognized(self):
        empty_ja_markup = """
          <div class="flex-1 scrollbar-stable overflow-y-auto">
            <div class="shell-yWQKe6"><div class="content-ymUHGU">
              <div class="headerRow-4OaZM9">
                <div class="title-x3JvHx"><div class="titleContent-nEpGod">
                  <h1 class="text-default heading-xl">パスキーとセキュリティキー</h1>
                  <div class="text-base leading-6 text-balance text-secondary">有効なセキュリティキーとパスキーをすべて表示</div>
                </div></div>
                <div class="actions-hHaS5d"><div class="pageActions-Q2Fd0B">
                  <button type="button" aria-label="パスキーまたはセキュリティキーを追加">追加</button>
                </div></div>
              </div>
            </div></div>
            <div class="group/settings">
              <div id="security-yubikey" data-settings-search-entry="security-yubikey">
                <aside>
                  <h3>YubiKeyセットを入手</h3>
                  <div>ハードウェアセキュリティキーは最も強力な保護を提供します</div>
                  <button type="button">YubiKeyを注文する</button>
                </aside>
              </div>
            </div>
          </div>
        """
        page = self._page_with_markup(_PASSKEYS_PATH, empty_ja_markup)
        state = self._passkey_state(page)
        self.assertTrue(state["loaded"])
        self.assertFalse(state["loading"])
        self.assertFalse(state["error"])
        self.assertFalse(state["ambiguous"])
        self.assertTrue(state["empty"])
        self.assertEqual(state["rows"], [])

        populated_ja_markup = """
          <div class="flex-1 scrollbar-stable overflow-y-auto">
            <div class="shell-yWQKe6"><div class="content-ymUHGU">
              <div class="headerRow-4OaZM9">
                <div class="title-x3JvHx"><div class="titleContent-nEpGod">
                  <h1 class="text-default heading-xl">パスキーとセキュリティキー</h1>
                  <div class="text-base leading-6 text-balance text-secondary">有効なセキュリティキーとパスキーをすべて表示</div>
                </div></div>
                <div class="actions-hHaS5d"><div class="pageActions-Q2Fd0B">
                  <button type="button" aria-label="パスキーまたはセキュリティキーを追加">追加</button>
                </div></div>
              </div>
            </div></div>
            <div class="group/settings">
              <div class="flex flex-col">
                <div class="row-doxw6j" id="live-ja-passkey-row">
                  <div class="body-Fzy8zZ">
                    <div class="title-fjlFiD">iCloud キーチェーン</div>
                    <div class="details-zWpYbV"><span>追加日: 2026年11月25日</span></div>
                  </div>
                  <div class="controls-YmDqjc">
                    <button type="button" id="live-ja-passkey-trigger" aria-haspopup="menu" aria-label="iCloud キーチェーンのアクション"></button>
                  </div>
                </div>
              </div>
              <div id="security-yubikey" data-settings-search-entry="security-yubikey">
                <aside><h3>YubiKeyセットを入手</h3><button type="button">YubiKeyを注文する</button></aside>
              </div>
            </div>
          </div>
          <script>
            document.getElementById('live-ja-passkey-row')['__reactFiber$test'] = {key: 'factor-ja-1', return: null};
          </script>
        """
        pop_page = self._page_with_markup(_PASSKEYS_PATH, populated_ja_markup)
        pop_state = self._passkey_state(pop_page)
        self.assertTrue(pop_state["loaded"])
        self.assertFalse(pop_state["ambiguous"])
        self.assertFalse(pop_state["empty"])
        self.assertEqual(pop_state["rows"], [{"key": "passkey:factor-ja-1"}])

        from core import browser_twofa_security_step_up as step_up
        pop_driver = BrowserSeleniumDriver(self.browser, self.context, pop_page)
        pk_view = passkey_ui._inspect_passkey_view(pop_driver)
        pk_origin = step_up.capture_action_origin(
            pop_driver,
            pk_view["delete_control"],
            action="passkey",
            target_label="iCloud キーチェーン",
        )
        pop_page.evaluate("""() => {
          const dialog = document.createElement('div');
          dialog.setAttribute('role', 'dialog');
          dialog.className = 'codex-dialog heightAnimated-LhPH1S';
          dialog.setAttribute('data-dialog-height-ready', 'true');
          dialog.innerHTML = '<form><h2>「iCloud キーチェーン」を削除しますか？</h2>'
            + '<button type="button">キャンセル</button>'
            + '<button type="submit">削除</button></form>';
          document.body.append(dialog);
        }""")
        pk_modal = step_up._inspect_step_up(pop_driver, "passkey", pk_origin.token)
        self.assertTrue(pk_modal["origin_valid"])
        self.assertTrue(pk_modal["confirm_distinct"])
        self.assertIsNotNone(pk_modal["confirm_control"])

        sessions_ja_markup = """
          <div class="app-shell">
            <aside id="sidebar-loader">プロジェクトを読み込んでいます…</aside>
            <main class="scrolling-container">
              <div class="header-wrapper"><div class="headerRow"><h1>デバイス</h1></div></div>
              <div class="session-actions">
                <button type="button">ログアウト</button>
                <button type="button" id="ja-logout-all">すべてのデバイスからログアウト</button>
              </div>
            </main>
          </div>
        """
        sess_page = self._page_with_markup(_SESSIONS_PATH, sessions_ja_markup)
        sess_driver = BrowserSeleniumDriver(self.browser, self.context, sess_page)
        sess_state = logout_ui._inspect_sessions_view(sess_driver)
        self.assertTrue(sess_state["loaded"])
        self.assertIsNotNone(sess_state["logout_control"])
        sess_origin = step_up.capture_action_origin(sess_driver, sess_state["logout_control"], action="logout")
        # Unrelated async sidebar updates during DB checkpointing must not invalidate initial origin.
        sess_page.evaluate("""() => {
          document.getElementById('sidebar-loader').textContent = 'チャットを読み込み完了';
        }""")
        self.assertTrue(step_up.verify_initial_control(sess_driver, sess_origin, sess_state["logout_control"]))
        sess_page.evaluate("""() => {
          const dialog = document.createElement('div');
          dialog.setAttribute('role', 'dialog');
          dialog.innerHTML = '<form><h2>すべてのデバイスからログアウトしますか？</h2>'
            + '<button type="button">キャンセル</button>'
            + '<button type="submit">すべてのデバイスからログアウト</button></form>';
          document.body.append(dialog);
        }""")
        sess_modal = step_up._inspect_step_up(sess_driver, "logout", sess_origin.token)
        self.assertTrue(sess_modal["origin_valid"])
        self.assertTrue(sess_modal["confirm_distinct"])
        self.assertIsNotNone(sess_modal["confirm_control"])
        # Unrelated sidebar mutation before confirm click must not invalidate confirmation origin.
        sess_page.evaluate("""() => {
          document.getElementById('sidebar-loader').textContent = 'JT';
        }""")
        self.assertIs(
            sess_driver.execute_script(
                step_up._VALIDATE_CONFIRMATION_SCRIPT,
                sess_modal["confirm_control"],
                sess_origin.token,
                "logout",
            ),
            True,
        )
        # Signed-in general-settings without session-expired modal must NOT count as logged out.
        sess_page.evaluate("""() => {
          history.replaceState(null, '', '/settings/general-settings');
          document.body.innerHTML = '<main><h1>一般</h1><button type="button">ログアウト</button></main>';
        }""")
        self.assertFalse(logout_ui._inspect_logged_out_ui(sess_driver))
        # ChatGPT force-login session-expired modal on /settings/general-settings MUST count as logged out.
        sess_page.evaluate("""() => {
          document.body.innerHTML = '<div role="dialog"><h2>セッションの有効期限が切れました</h2>'
            + '<p>アプリの利用を続けるには、もう一度ログインしてください。</p>'
            + '<button type="button">ログイン</button></div>';
        }""")
        self.assertTrue(logout_ui._inspect_logged_out_ui(sess_driver))



"""Bind a passkey row and its action to the current browser document."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlsplit


@dataclass(frozen=True, repr=False)
class Selection:
    token: str = field(repr=False)
    window_handle: str = field(repr=False)
    url: str = field(repr=False)
    page: Any = field(repr=False)


_CAPTURE_SCRIPT = r"""
return (() => {
  const [control, token, viewScript, key, label, keys] = arguments;
  if (location.origin !== 'https://chatgpt.com' || location.pathname !== '/settings/security'
    || location.search !== '?view=passkeys' || !control || !control.isConnected
    || control.ownerDocument !== document || !token || !key || !label || !Array.isArray(keys)) return false;
  const state = new Function(viewScript)();
  const current = Array.isArray(state.rows) ? state.rows.map(item => item.key).sort() : [];
  if (state.loaded !== true || state.loading || state.error || state.ambiguous !== false
    || state.delete_control !== control || state.delete_key !== key || state.target_label !== label
    || !state.target_row || !state.target_row.contains(control) || !state.view_root
    || !Array.isArray(state.list_roots) || state.list_roots.length !== 1
    || !state.list_roots[0].contains(state.target_row)
    || JSON.stringify(current) !== JSON.stringify([...keys].sort())) return false;
  const rowSignature = row => {
    const clone = row.cloneNode(true);
    for (const menu of clone.querySelectorAll('[role="menu"]')) menu.remove();
    for (const node of clone.querySelectorAll('[aria-expanded]')) node.removeAttribute('aria-expanded');
    return clone.outerHTML;
  };
  const old = globalThis.__securityCleanupPasskeySelection;
  if (old && old.observer) old.observer.disconnect();
  const selected = {
    token, document, root: document.documentElement, url: location.href,
    viewRoot: state.view_root, listRoot: state.list_roots[0],
    row: state.target_row, trigger: control, key, label, keys: [...keys].sort(),
    rowMarkup: state.target_row.outerHTML, rowSignature: rowSignature(state.target_row),
    triggerMarkup: control.outerHTML,
    triggerId: control.getAttribute('id'), triggerLabel: control.getAttribute('aria-label'),
    triggerControls: control.getAttribute('aria-controls'), triggerText: control.textContent,
    menuControl: null, menu: null, menuMarkup: null, changes: [],
  };
  selected.observer = new MutationObserver(records => selected.changes.push(...records));
  selected.observer.observe(document.documentElement, {
    attributes: true, characterData: true, childList: true, subtree: true,
  });
  globalThis.__securityCleanupPasskeySelection = selected;
  return true;
})()
"""

_BIND_MENU_SCRIPT = r"""
return (() => {
  const [control, token, menuScript] = arguments;
  const s = globalThis.__securityCleanupPasskeySelection;
  if (!s || s.token !== token || s.document !== document || s.root !== document.documentElement
    || s.url !== location.href || !s.row.isConnected || !s.trigger.isConnected
    || !s.row.contains(s.trigger) || !control || !control.isConnected
    || control.ownerDocument !== document) return false;
  const menu = control.closest('[role="menu"]');
  if (!menu || new Function(menuScript)(s.trigger) !== control) return false;
  const clone = s.row.cloneNode(true);
  for (const element of clone.querySelectorAll('[role="menu"]')) element.remove();
  for (const element of clone.querySelectorAll('[aria-expanded]')) element.removeAttribute('aria-expanded');
  if (clone.outerHTML !== s.rowSignature || s.trigger.getAttribute('id') !== s.triggerId
    || s.trigger.getAttribute('aria-label') !== s.triggerLabel
    || s.trigger.getAttribute('aria-controls') !== s.triggerControls
    || s.trigger.textContent !== s.triggerText) return false;
  const changes = [...s.changes, ...s.observer.takeRecords()];
  if (changes.some(record => !(
    record.target === s.trigger || s.trigger.contains(record.target)
    || record.target === menu || menu.contains(record.target)
    || record.type === 'childList' && [...record.addedNodes].length > 0
      && [...record.addedNodes].every(node => node === menu || menu.contains(node)
        || (node.nodeType === 1 && (node.contains(menu) || node.hasAttribute('data-radix-focus-guard'))))
      && record.removedNodes.length === 0
  ))) return false;
  s.changes.length = 0;
  s.triggerMarkup = s.trigger.outerHTML;
  s.rowMarkup = s.row.outerHTML;
  s.menuControl = control;
  s.menu = menu;
  s.menuMarkup = menu.outerHTML;
  return true;
})()
"""

_POSTCONDITION_SCRIPT = r"""
return (() => {
  const s = globalThis.__securityCleanupPasskeySelection;
  const samePasskeyUrl = (expectedUrl, currentUrl) => {
    if (expectedUrl === currentUrl) return true;
    try {
      const e = new URL(expectedUrl), c = new URL(currentUrl);
      if (e.origin !== c.origin || e.pathname !== c.pathname || c.hash) return false;
      const p = c.searchParams;
      const allowed = new Set(['view', 'action', 'factor', 'factor_id', 'action_attempt_id']);
      return p.get('view') === 'passkeys' && [...p.keys()].every(k => allowed.has(k))
        && (!p.has('action') || (p.get('action') === 'disable' && p.get('factor') === 'passkey' && !!String(p.get('factor_id') || '').trim()));
    } catch { return false; }
  };
  if (!s || s.token !== String(arguments[0] || '') || s.document !== document
    || s.root !== document.documentElement || !samePasskeyUrl(s.url, location.href)
    || !s.viewRoot.isConnected || !s.listRoot.isConnected
    || !s.viewRoot.contains(s.listRoot)) return null;
  const state = new Function(arguments[1])();
  if (!state || state.view_root !== s.viewRoot || !Array.isArray(state.list_roots)
    || state.list_roots.length !== 1 || state.list_roots[0] !== s.listRoot) return null;
  return {
    loaded: state.loaded, loading: state.loading, error: state.error,
    ambiguous: state.ambiguous, rows: state.rows, empty: state.empty,
  };
})()
"""

_VERIFY_SCRIPT = r"""
return (() => {
  const [control, token, viewScript, menuScript, menu] = arguments;
  const s = globalThis.__securityCleanupPasskeySelection;
  if (!s || s.token !== token || s.document !== document || s.root !== document.documentElement
    || s.url !== location.href || s.changes.length || s.observer.takeRecords().length || !s.row.isConnected
    || !s.trigger.isConnected || !s.row.contains(s.trigger) || !control || !control.isConnected
    || control.ownerDocument !== document || s.row.outerHTML !== s.rowMarkup
    || s.trigger.outerHTML !== s.triggerMarkup) return false;
  if (menu) return control === s.menuControl && s.menu && s.menu.isConnected
    && s.menu.contains(control) && s.menu.outerHTML === s.menuMarkup
    && new Function(menuScript)(s.trigger) === control;
  const state = new Function(viewScript)();
  const keys = Array.isArray(state.rows) ? state.rows.map(item => item.key).sort() : [];
  return state.loaded === true && !state.loading && !state.error && state.ambiguous === false
    && state.target_row === s.row && state.delete_control === control && control === s.trigger
    && state.delete_key === s.key && state.target_label === s.label
    && JSON.stringify(keys) === JSON.stringify(s.keys);
})()
"""


def _same_passkey_url(expected_url: object, current_url: object) -> bool:
    expected = str(expected_url or "")
    current = str(current_url or "")
    if expected == current:
        return True
    try:
        orig_parsed = urlsplit(expected)
        curr_parsed = urlsplit(current)
    except ValueError:
        return False
    if (
        orig_parsed.scheme != "https"
        or orig_parsed.hostname != "chatgpt.com"
        or orig_parsed.path != "/settings/security"
        or curr_parsed.scheme != "https"
        or curr_parsed.hostname != "chatgpt.com"
        or curr_parsed.port != orig_parsed.port
        or curr_parsed.username is not None
        or curr_parsed.password is not None
        or curr_parsed.path != "/settings/security"
        or curr_parsed.fragment
    ):
        return False
    params = dict(parse_qsl(curr_parsed.query, keep_blank_values=True))
    allowed = {"view", "action", "factor", "factor_id", "action_attempt_id"}
    return (
        params.get("view") == "passkeys"
        and set(params) <= allowed
        and (
            "action" not in params
            or (
                params.get("action") == "disable"
                and params.get("factor") == "passkey"
                and bool(str(params.get("factor_id") or "").strip())
            )
        )
    )


def _same_context(driver: Any, selection: Selection, control: Any = None, *, allow_passkey_disable: bool = False) -> bool:
    try:
        if driver.current_window_handle != selection.window_handle:
            return False
        if allow_passkey_disable:
            if not _same_passkey_url(selection.url, driver.current_url):
                return False
        elif driver.current_url != selection.url:
            return False
        if selection.page is not None and driver.page is not selection.page:
            return False
        if control is not None and hasattr(control, "page"):
            return selection.page is not None and control.page is selection.page
        return True
    except Exception:  # noqa: BLE001 - inaccessible browser state is not trustworthy.
        return False


def capture_selection(driver: Any, control: Any, *, key: str, label: str, keys: set[str]) -> Selection | None:
    """Capture a freshly re-inspected row before any checkpoint or click."""
    from core.browser_twofa_security_passkeys import _PASSKEY_VIEW_SCRIPT

    if not key or not label or not keys or key not in keys:
        return None
    try:
        selection = Selection(uuid.uuid4().hex, driver.current_window_handle, driver.current_url,
                              getattr(driver, "page", None))
        if not _same_context(driver, selection, control):
            return None
        captured = driver.execute_script(_CAPTURE_SCRIPT, control, selection.token,
                                         _PASSKEY_VIEW_SCRIPT, key, label, sorted(keys))
        return selection if captured is True and _same_context(driver, selection, control) else None
    except Exception:  # noqa: BLE001 - fail closed without exposing DOM contents.
        return None


def bind_menu(driver: Any, selection: Selection, control: Any) -> bool:
    """Bind the row-owned menu item after the menu trigger has been clicked."""
    from core.browser_twofa_security_passkeys import _PASSKEY_MENU_SCRIPT

    try:
        return bool(
            isinstance(selection, Selection) and _same_context(driver, selection, control)
            and driver.execute_script(_BIND_MENU_SCRIPT, control, selection.token, _PASSKEY_MENU_SCRIPT) is True
            and _same_context(driver, selection, control)
        )
    except Exception:  # noqa: BLE001 - fail closed without exposing DOM contents.
        return False


def inspect_postcondition(driver: Any, selection: Selection) -> dict[str, object] | None:
    """Read the captured list's state without accepting a replacement view."""
    from core.browser_twofa_security_passkeys import _PASSKEY_VIEW_SCRIPT

    try:
        if not isinstance(selection, Selection) or not _same_context(driver, selection, allow_passkey_disable=True):
            return None
        state = driver.execute_script(_POSTCONDITION_SCRIPT, selection.token, _PASSKEY_VIEW_SCRIPT)
        if not _same_context(driver, selection, allow_passkey_disable=True) or not isinstance(state, dict):
            return None
        return state
    except Exception:  # noqa: BLE001 - an unverifiable document must fail closed.
        return None


def verify_selection(driver: Any, selection: Selection, control: Any, *, menu: bool) -> bool:
    """Revalidate the captured row and control immediately before a click."""
    from core.browser_twofa_security_passkeys import (
        _PASSKEY_MENU_SCRIPT,
        _PASSKEY_VIEW_SCRIPT,
    )

    try:
        return bool(
            isinstance(selection, Selection) and _same_context(driver, selection, control)
            and driver.execute_script(_VERIFY_SCRIPT, control, selection.token,
                                      _PASSKEY_VIEW_SCRIPT, _PASSKEY_MENU_SCRIPT, menu) is True
            and _same_context(driver, selection, control)
        )
    except Exception:  # noqa: BLE001 - fail closed without exposing DOM contents.
        return False

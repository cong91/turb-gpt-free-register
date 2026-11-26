"""Remove passkeys through the current browser Security view."""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from core import browser_twofa_security_selection as selection_ui
from core import browser_twofa_security_step_up
from core.browser_twofa_security_context import (
    _checkpoint,
    _CheckpointCallbackFailure,
    _CleanupError,
    _report_progress,
    _wait_for_security_view,
)

_MAX_PASSKEY_ACTIONS = 50
_STATE_POLL_ATTEMPTS = 80
_PASSKEY_MENU_WAIT_ATTEMPTS = 80
_POLL_DELAY_SECONDS = 0.25


_PASSKEY_VIEW_SCRIPT = r"""
return (() => {
  const visible = el => {
    if (!el) return false;
    const style = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    return style.display !== 'none' && style.visibility !== 'hidden'
      && (rect.width > 0 || rect.height > 0 || el.getClientRects().length > 0);
  };
  const enabled = el => visible(el) && !el.disabled
    && String(el.getAttribute('aria-disabled') || '').toLowerCase() !== 'true';
  const norm = value => String(value || '').normalize('NFKD')
    .replace(/[\u0300-\u036f]/g, '').replace(/[đĐ]/g, 'd').normalize('NFKC')
    .replace(/\s+/g, ' ').trim().toLowerCase();
  const attrs = el => [el?.textContent, el?.getAttribute('aria-label'),
    el?.getAttribute('title'), el?.getAttribute('data-testid'),
    el?.getAttribute('data-dd-action-name'), el?.getAttribute('name'),
    el?.getAttribute('value')].map(norm).join(' ');
  const isHeading = el => ['H1', 'H2', 'H3', 'H4', 'H5', 'H6'].includes(el?.tagName)
    || el?.getAttribute('role') === 'heading';
  const passkeyWord = /passkey|passkeys|security[- ]key|khoa truy cap|khoa bao mat|パスキー|セキュリティ[\s-]*キー/;
  const loadingWord = /loading|dang tai|please wait|cho mot chut|読み込み中|ロード中|お待ちください/;
  const errorWord = /something went wrong|unable to load|failed to load|error|khong the tai|da xay ra loi|エラー|読み込めません|問題が発生/;
  const emptyWord = /^(?:no passkeys?|khong co khoa truy cap|chua co khoa truy cap|chua them khoa truy cap|パスキー(?:は|が)?ありません|パスキーはまだありません)[.!。]?$/;
  const deleteWord = /remove|delete|revoke|xoa|go bo|thu hoi|削除|消去|取り消し|撤回/;
  const nonPasskeyWord = /totp|authenticator|authentication app|multi[- ]factor|two[- ]factor|\bmfa\b|2fa|ma xac thuc|ung dung xac thuc|認証アプリ|多要素|二要素|ワンタイム/;
  const passkeyRow = (row, control = null) => {
    const types = ['data-type', 'data-kind', 'data-credential-type']
      .map(name => norm(row.getAttribute(name))).filter(Boolean);
    const marker = ['data-testid', 'class']
      .map(name => norm(row.getAttribute(name))).join(' ');
    const controlLabel = control ? attrs(control) : '';
    const isPasskeyType = value => /^(?:passkey|security[-_ ]key|webauthn)$/.test(value);
    const identified = row.getAttribute('data-passkey-id') !== null
      || types.some(isPasskeyType)
      || /(?:passkey|security[-_]key)[-_]row/.test(marker)
      || passkeyWord.test(`${marker} ${rowLabel(row)} ${controlLabel}`);
    return identified && types.every(isPasskeyType)
      && !nonPasskeyWord.test(`${types.join(' ')} ${marker} ${rowLabel(row)} ${controlLabel}`);
  };
  const controls = root => [...root.querySelectorAll(
    'button, a[href], [role="button"], input[type="button"], input[type="submit"]'
  )].filter(enabled);
  const rowAncestor = (control, root) => {
    let current = control.parentElement;
    while (current && current !== root) {
      const marker = [current.getAttribute('data-testid'), current.getAttribute('data-type'),
        current.getAttribute('data-kind'), current.getAttribute('id'),
        current.getAttribute('role'), current.getAttribute('class')].map(norm).join(' ');
      if (['LI', 'TR', 'ARTICLE'].includes(current.tagName)
        || current.getAttribute('role') === 'listitem'
        || /passkey|security-key|credential|webauthn|settings-row/.test(marker)
        || /(?:^|\s)row-[a-z0-9_-]+/i.test(String(current.getAttribute('class') || ''))) return current;
      current = current.parentElement;
    }
    return null;
  };
  const reactKey = node => {
    for (const prop of Object.keys(node || {})) {
      if (!prop.startsWith('__reactFiber$')) continue;
      let fiber = node[prop];
      for (let depth = 0; depth < 4 && fiber; depth += 1, fiber = fiber.return) {
        if (fiber.key != null && String(fiber.key).trim()) return String(fiber.key).trim();
      }
    }
    return '';
  };
  const rowLabel = row => norm(row.innerText || row.textContent || '')
    .replace(/(?:actions? for|hanh dong cho|cac hanh dong cho|thao tac voi) [^ ]+(?: [^ ]+)*/g, ' ')
    .replace(/(?:「[^」\n]+」|パスキー|セキュリティ[\s-]*キー)(?:のアクション|の操作)/g, ' ')
    .replace(/\b(remove|delete|revoke|rename|edit|xoa|go bo|thu hoi)\b|削除|消去|取り消し|撤回/g, ' ')
    .replace(/\s+/g, ' ').trim();
  const rowKey = row => {
    const identity = String(row.getAttribute('data-passkey-id') || '').trim() || reactKey(row);
    return identity ? `passkey:${identity}` : rowLabel(row);
  };
  const rowTitleEl = (row, control) => {
    const titles = [...row.querySelectorAll('[class*="title-" i]')].filter(el => visible(el)
      && el !== control && !control.contains(el) && norm(el.innerText || el.textContent || ''));
    return titles.length === 1 ? titles[0] : null;
  };
  const targetLabel = (row, control) => {
    const titleEl = rowTitleEl(row, control);
    if (titleEl) return String(titleEl.innerText || titleEl.textContent || '').trim();
    const labels = [...row.querySelectorAll('*')].filter(el => visible(el)
      && el !== control && !control.contains(el)
      && ![...el.children].some(visible)
      && norm(el.innerText || el.textContent || ''));
    const own = row.childNodes
      ? [...row.childNodes].filter(child => child.nodeType === 3)
        .map(child => child.textContent || '').join(' ').trim()
      : String(row._text || '').trim();
    if (own && labels.length === 0) return own;
    return !own && labels.length === 1 ? String(labels[0].innerText || labels[0].textContent || '').trim() : '';
  };
  const parseQuery = search => {
    const out = {};
    const raw = String(search || '').replace(/^\?/, '');
    if (!raw) return out;
    for (const part of raw.split('&')) {
      const idx = part.indexOf('=');
      const k = decodeURIComponent((idx === -1 ? part : part.slice(0, idx)).replace(/\+/g, ' '));
      const v = idx === -1 ? '' : decodeURIComponent(part.slice(idx + 1).replace(/\+/g, ' '));
      out[k] = v;
    }
    return out;
  };
  const viewParams = parseQuery(location.search);
  const viewKeys = Object.keys(viewParams);
  const allowedPasskeyParams = new Set(['view', 'action', 'factor', 'factor_id', 'action_attempt_id']);
  const validPasskeySearch = viewParams.view === 'passkeys'
    && viewKeys.every(k => allowedPasskeyParams.has(k))
    && (!Object.prototype.hasOwnProperty.call(viewParams, 'action') || (
      viewParams.action === 'disable'
      && viewParams.factor === 'passkey'
      && !!String(viewParams.factor_id || '').trim()
    ));
  if (location.origin !== 'https://chatgpt.com' || location.pathname !== '/settings/security'
    || !validPasskeySearch) return {
    loaded: false, loading: false, error: false, rows: [], empty: false,
    delete_control: null, delete_key: null,
  };
  const all = [...document.querySelectorAll('*')].filter(visible);
  const headings = all.filter(el => isHeading(el) && passkeyWord.test(attrs(el)));
  const inView = el => {
    for (let parent = el.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
      if (parent.tagName === 'MAIN' || parent.getAttribute('role') === 'main'
        || /(?:^|\s)overflow-y-auto(?:\s|$)/.test(String(parent.getAttribute('class') || ''))) return true;
    }
    return false;
  };
  const heading = headings.find(inView) || headings[0];
  if (!heading) return {
    loaded: false, loading: false, error: false, rows: [], empty: false,
    delete_control: null, delete_key: null,
  };
  const addWord = /^(add|add (a )?(passkey|security key)( or (a )?(passkey|security key))?|them|them (ma )?(passkey|khoa truy cap|khoa bao mat)( hoac (ma )?(khoa truy cap|khoa bao mat))?|パスキー(?:またはセキュリティキー)?を追加|追加)$/;
  const descriptionWord = /see all (?:the )?active (?:passkeys(?: and| or) security keys|security keys(?: and| or) passkeys).*|xem tat ca.*khoa.*dang hoat dong|(?:すべての)?(?:アクティブな|有効な)?(?:パスキー.*セキュリティキー|セキュリティキー.*パスキー).*表示/;
  const descriptionExact = /^(?:see all (?:the )?active (?:passkeys and security keys|security keys and passkeys)|xem tat ca ma khoa bao mat va ma khoa truy cap dang hoat dong|(?:アクティブな|有効な)(?:パスキーとセキュリティキー|セキュリティキーとパスキー)をすべて表示)[.!。]?$/;
  const unsupportedExact = /^(?:your browser doesn.?t support passkeys|trinh duyet cua ban khong ho tro ma khoa truy cap|お使いのブラウザー?はパスキーに対応していません)[.!。]?$/;
  const yubikeyOrderWord = /^(?:order a yubikey|dat mua yubikey|get a yubikey(?: bundle)?|mua bo yubikey|yubikeyを注文する|yubikeyセットを入手)[.!。]?$/;
  const actionsWord = /^(?:actions? for |hanh dong cho |cac hanh dong cho |thao tac voi |パスキー.*操作|セキュリティキー.*操作|操作|その他のオプション|オプション)|^.+の(?:アクション|操作)/;
  const loadingSelector = '[aria-busy="true"], [role="progressbar"], '
    + '[data-testid*="loading" i], [data-testid*="skeleton" i], [class*="skeleton" i]';
  const passkeyListSelector = 'ul, ol, [role="list"], [data-passkey-list], '
    + '[data-testid="passkey-list" i], [data-testid="security-key-list" i], '
    + '[id="passkey-list" i], [id="security-key-list" i], '
    + '[class~="passkey-list" i], [class~="security-key-list" i]';
  const inspectRows = (root, heading, addControl) => {
    const rows = [];
    const seen = new Set();
    for (const control of controls(root)) {
      const label = attrs(control);
      const menu = control.getAttribute('aria-haspopup') === 'menu' && actionsWord.test(label.trim());
      if ((!deleteWord.test(label) && !menu) || /\ball\b|tat ca/.test(label)) continue;
      const row = rowAncestor(control, root);
      if (!row || row === root || !visible(row)) continue;
      const types = ['data-type', 'data-kind', 'data-credential-type']
        .map(name => norm(row.getAttribute(name))).filter(Boolean);
      const marker = ['data-testid', 'class'].map(name => norm(row.getAttribute(name))).join(' ');
      const isPasskeyType = value => /^(?:passkey|security[-_ ]key|webauthn)$/.test(value);
      const menuIdentified = menu && types.every(isPasskeyType)
        && !nonPasskeyWord.test(`${types.join(' ')} ${marker} ${rowLabel(row)} ${label}`);
      if ((!passkeyRow(row, control) && !menuIdentified) || seen.has(row)) continue;
      const key = rowKey(row);
      const name = targetLabel(row, control);
      if (!key || !name) return {rows: [], ambiguous: true};
      seen.add(row);
      rows.push({key, name, row, delete_control: control, menu,
        stable: (String(row.getAttribute('data-passkey-id') || '').trim() || reactKey(row)).length > 0});
    }
    const lists = [...root.querySelectorAll(passkeyListSelector)].filter(visible);
    const listSet = new Set(lists);
    const rowSelector = 'li, tr, article, [role="listitem"], [data-passkey-id], '
      + '[data-credential-id], [data-type="mfa"], [data-kind="mfa"], '
      + '[data-testid*="mfa" i], [data-testid*="passkey-row" i], '
      + '[data-testid*="security-key-row" i], [data-testid*="credential" i], '
      + '[data-testid*="webauthn" i], [data-kind*="passkey" i], '
      + '[data-kind*="security-key" i], [data-kind*="credential" i], '
      + '[data-kind*="webauthn" i], [data-type*="passkey" i], '
      + '[data-type*="security-key" i], [data-type*="credential" i], '
      + '[data-type*="webauthn" i], [class*="passkey-row" i], '
      + '[class*="security-key-row" i], [class*="settings-row" i]';
    const candidates = new Set([...root.querySelectorAll(rowSelector)].filter(visible));
    const allControls = node => [...node.querySelectorAll(
      'button, a[href], [role="button"], [role="link"], input, select, textarea'
    )].filter(visible);
    const credentialWord = /passkey|security[-_ ]key|webauthn|credential|khoa truy cap|khoa bao mat/;
    const markers = node => [
      node.getAttribute('data-passkey-id'), node.getAttribute('data-credential-id'),
      node.getAttribute('data-type'), node.getAttribute('data-kind'),
      node.getAttribute('data-credential-type'), node.getAttribute('data-testid'),
    ].map(norm).join(' ');
    const descendantMarker = node => [...node.querySelectorAll('*')].some(child => visible(child)
      && (child.getAttribute('data-passkey-id') !== null
        || child.getAttribute('data-credential-id') !== null
        || credentialWord.test(markers(child))
        || /(?:^|[-_\s])(?:totp|authenticator)(?:[-_\s]|$)/.test(markers(child))));
    const ownText = node => node.childNodes
      ? [...node.childNodes].filter(child => child.nodeType === 3)
        .map(child => child.textContent || '').join(' ')
      : node._text || '';
    const isTotpRow = node => {
      const types = ['data-type', 'data-kind', 'data-credential-type']
        .map(name => norm(node.getAttribute(name))).filter(Boolean);
      const testId = norm(node.getAttribute('data-testid'));
      const className = norm(node.getAttribute('class'));
      const identified = /^(totp|authenticator)([-_]row)?$/.test(testId)
        || types.some(type => /^(totp|authenticator)$/.test(type)) && /settings-row/.test(className);
      if (!identified || types.some(type => !/^(totp|authenticator)$/.test(type))
        || node.getAttribute('data-passkey-id') !== null
        || node.getAttribute('data-credential-id') !== null || descendantMarker(node)
        || credentialWord.test(`${testId} ${className} ${norm(node.innerText || node.textContent || '')}`)) return false;
      const directText = norm(ownText(node));
      if (directText && !/^(?:authenticator app|authentication app|totp|ung dung xac thuc)$/.test(directText)) return false;
      if ([...node.querySelectorAll(rowSelector)].some(visible)) return false;
      const actions = allControls(node);
      if (actions.length > 1 || actions.some(control =>
        !/totp|authenticator|authentication|xac thuc/.test(attrs(control)))) return false;
      const labels = [node, ...node.querySelectorAll('*')].filter(el => visible(el)
        && el !== node && !actions.some(control => control === el || control.contains(el))
        && ![...el.children].some(visible));
      return labels.every(label => {
        const text = norm(label.innerText || label.textContent || '');
        return !text || /^(?:authenticator app|authentication app|totp|ung dung xac thuc)$/.test(text);
      });
    };
    const isKnownRow = node => {
      const item = rows.find(row => row.row === node);
      if (!item || listSet.has(node) || descendantMarker(node)) return false;
      const actions = allControls(node);
      if (actions.length !== 1 || actions[0] !== item.delete_control
        || [...node.querySelectorAll(rowSelector)].some(visible)) return false;
      const titleEl = rowTitleEl(node, item.delete_control);
      const detailsContainers = [...node.querySelectorAll('[class*="details-" i]')].filter(visible);
      const labels = [...node.querySelectorAll('*')].filter(el => visible(el)
        && el !== item.delete_control && !item.delete_control.contains(el)
        && ![...el.children].some(visible)
        && norm(el.innerText || el.textContent || ''));
      const directText = norm(ownText(node));
      if (titleEl && /(?:^|\s)row-[a-z0-9_-]+/i.test(String(node.getAttribute('class') || ''))) {
        return !directText && labels.every(label => label === titleEl || titleEl.contains(label)
          || detailsContainers.some(container => container === label || container.contains(label)));
      }
      return labels.length <= 1 && (!directText || labels.length === 0);
    };
    const isYubikeyPromo = node => {
      if (node.getAttribute('id') !== 'security-yubikey'
        && node.getAttribute('data-settings-search-entry') !== 'security-yubikey') return false;
      if (node.getAttribute('data-passkey-id') !== null
        || node.getAttribute('data-credential-id') !== null
        || ['data-type', 'data-kind', 'data-credential-type'].some(name => norm(node.getAttribute(name)))
        || descendantMarker(node) || [...node.querySelectorAll(rowSelector)].some(visible)) return false;
      const promoControls = allControls(node);
      return promoControls.length <= 1 && promoControls.every(control =>
        yubikeyOrderWord.test(norm(control.innerText || control.textContent || control.getAttribute('aria-label') || '')));
    };
    const emptyMarkers = [];
    const settledPromoMarkers = [];
    const inspect = node => {
      if (!visible(node)) return false;
      if (node === heading || node === addControl) {
        return node.getAttribute('data-passkey-id') !== null
          || node.getAttribute('data-credential-id') !== null
          || ['data-type', 'data-kind', 'data-credential-type'].some(name => norm(node.getAttribute(name)))
          || descendantMarker(node) || allControls(node).length > 0;
      }
      if (seen.has(node)) return !isKnownRow(node);
      if (isTotpRow(node)) return false;
      const inList = lists.some(list => list.contains(node));
      if (!inList && isYubikeyPromo(node)) {
        settledPromoMarkers.push(node);
        return false;
      }
      const role = norm(node.getAttribute('role'));
      const text = norm(ownText(node));
      const label = norm(node.getAttribute('aria-label') || node.getAttribute('title'));
      const children = [...node.children].filter(visible);
      const exactEmpty = (node.tagName === 'P' || role === 'status')
        && !candidates.has(node) && !descendantMarker(node)
        && !/passkey|security[-_ ]key|webauthn|credential|totp|authenticator/.test(markers(node))
        && ![node, ...node.querySelectorAll('*')].some(el => visible(el)
          && (norm(el.getAttribute('aria-label')) || norm(el.getAttribute('title'))))
        && allControls(node).length === 0
        && emptyWord.test(norm(node.innerText || node.textContent || ''));
      if (exactEmpty) {
        emptyMarkers.push(node);
        return false;
      }
      if (!inList && (node.tagName === 'P' || node.tagName === 'DIV') && allControls(node).length === 0
        && !descendantMarker(node) && (
          descriptionExact.test(norm(node.innerText || node.textContent || ''))
          || unsupportedExact.test(norm(node.innerText || node.textContent || ''))
        )) return false;
      if (node !== root) {
        if (node.getAttribute('data-passkey-id') !== null
          || node.getAttribute('data-credential-id') !== null || text || label
          || ['BUTTON', 'A', 'INPUT', 'SELECT', 'TEXTAREA'].includes(node.tagName)
          || ['button', 'menuitem', 'link'].includes(role)) return true;
        if (listSet.has(node)) {
          if (['data-type', 'data-kind', 'data-credential-type']
            .some(name => norm(node.getAttribute(name)))) return true;
        } else if (
          candidates.has(node)
          || /passkey|security[-_ ]key|webauthn|credential|(?:^|\s)(?:totp|authenticator)(?:\s|$)/.test(markers(node))
        ) return true;
      }
      return children.some(inspect);
    };
    const unknown = inspect(root);
    const derivedLists = lists.length > 0
      ? lists
      : (rows.length > 0 && rows.every(item => item.row.parentElement === rows[0].row.parentElement
          && rows[0].row.parentElement && root.contains(rows[0].row.parentElement) && rows[0].row.parentElement !== root)
        ? [rows[0].row.parentElement]
        : []);
    const emptyEvidence = lists.length > 0
      ? lists.every(list => String(list.getAttribute('aria-busy') || '').toLowerCase() === 'false'
        || emptyMarkers.some(marker => list.contains(marker)))
      : (emptyMarkers.length > 0 || settledPromoMarkers.length > 0);
    return {
      rows,
      ambiguous: unknown || new Set(rows.map(item => item.key)).size !== rows.length
        || (rows.length > 1 && rows.some(item => !item.stable)),
      emptyEvidence,
      listRoots: derivedLists,
    };
  };

  let root = null;
  let rows = [];
  let listRoots = [];
  let empty = false;
  let ambiguous = false;
  let loading = false;
  let error = false;
  for (let candidate = heading.parentElement; candidate && candidate !== document.body;
    candidate = candidate.parentElement) {
    if (!visible(candidate)) continue;
    const text = norm(candidate.innerText || candidate.textContent || '');
    const candidateControls = controls(candidate);
    const addControl = candidateControls.find(control => [control.innerText, control.textContent,
      control.getAttribute('aria-label'), control.getAttribute('title'), control.getAttribute('data-testid')]
      .some(value => addWord.test(norm(value))));
    const hasDescription = descriptionWord.test(text);
    const readyHeader = !!addControl && hasDescription;
    if (!readyHeader) continue;
    root = candidate;
    const isViewRoot = el => el.tagName === 'MAIN' || el.getAttribute('role') === 'main'
      || /(?:^|\s)overflow-y-auto(?:\s|$)/.test(String(el.getAttribute('class') || ''));
    while (root.parentElement && root.parentElement !== document.body && !isViewRoot(root)) {
      root = root.parentElement;
    }
    const rowResult = inspectRows(root, heading, addControl);
    rows = rowResult.rows;
    listRoots = rowResult.listRoots || [];
    ambiguous = rowResult.ambiguous;
    const rootText = norm(root.innerText || root.textContent || '');
    const loadingNodes = [root, ...root.querySelectorAll(loadingSelector)];
    loading = loadingWord.test(rootText) || loadingNodes.some(el => visible(el) && (
      String(el.getAttribute('aria-busy') || '').toLowerCase() === 'true'
      || el.getAttribute('role') === 'progressbar'
      || /loading|skeleton/.test([el.getAttribute('data-testid'), el.getAttribute('class')].map(norm).join(' '))
    ));
    error = errorWord.test(rootText);
    empty = rows.length === 0 && !ambiguous && !loading && !error
      && rowResult.emptyEvidence === true;
    break;
  }
  if (!root) return {
    loaded: false, loading: false, error: false, rows: [], empty: false,
    delete_control: null, delete_key: null,
  };
  const first = rows[0];
  return {
    loaded: true,
    loading,
    error,
    ambiguous,
    rows: rows.map(item => ({key: item.key})),
    empty,
    view_root: root,
    list_roots: listRoots,
    delete_control: first ? first.delete_control : null,
    target_row: first ? first.row : null,
    delete_key: first ? first.key : null,
    target_label: first ? first.name : null,
    opens_menu: first ? first.menu === true : false,
  };
})()
"""

_PASSKEY_MENU_SCRIPT = r"""
const suppliedTrigger = arguments[0];
const visible = el => {
  if (!el || el.nodeType !== 1) return false;
  const style = getComputedStyle(el);
  const rect = el.getBoundingClientRect();
  return style.display !== 'none' && style.visibility !== 'hidden'
    && (rect.width > 0 || rect.height > 0 || el.getClientRects().length > 0);
};
const norm = value => String(value || '').normalize('NFKD')
  .replace(/[\u0300-\u036f]/g, '').replace(/[đĐ]/g, 'd').normalize('NFKC')
  .replace(/\s+/g, ' ').trim().toLowerCase();
const trigger = suppliedTrigger && suppliedTrigger.nodeType === 1
  ? suppliedTrigger
  : typeof suppliedTrigger === 'string' ? document.getElementById(suppliedTrigger) : null;
if (location.origin !== 'https://chatgpt.com' || !trigger || !visible(trigger)) return null;
const menus = [...document.querySelectorAll('[role="menu"]')].filter(visible);
const controlled = String(trigger.getAttribute('aria-controls') || '').split(/\s+/).filter(Boolean);
const triggerId = trigger.getAttribute('id');
const row = typeof trigger.closest === 'function'
  ? trigger.closest('li, tr, article, [role="listitem"], [data-testid*="settings-row" i], [class*="settings-row" i], [class*="row-" i]')
  : null;
const relatedMenus = menus.filter(menu => {
  if (controlled.length) return controlled.includes(menu.id);
  const labelledBy = String(menu.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
  return (triggerId && labelledBy.includes(triggerId)) || !!row && row.contains(menu);
});
const menu = relatedMenus.length === 1 ? relatedMenus[0] : null;
if (!menu) return null;
const choices = [...menu.querySelectorAll('[role="menuitem"]')].filter(el => visible(el)
  && el.getAttribute('aria-disabled') !== 'true'
  && [el.innerText, el.textContent, el.getAttribute('aria-label'), el.getAttribute('title')]
    .map(norm).some(label => /^(delete|remove|revoke|xoa|go|go bo|thu hoi|削除|消去|取り消し|撤回)$/.test(label)));
return choices.length === 1 ? choices[0] : null;
"""

def _inspect_passkey_view(driver: Any) -> dict[str, object]:
    try:
        result = driver.execute_script(_PASSKEY_VIEW_SCRIPT)
    except Exception:  # noqa: BLE001 - an unreadable DOM is an unknown state.
        return {
            "loaded": False,
            "loading": False,
            "error": False,
            "rows": [],
            "empty": False,
            "delete_control": None,
            "delete_key": None,
        }
    return result if isinstance(result, dict) else {
        "loaded": False,
        "loading": False,
        "error": False,
        "rows": [],
        "empty": False,
        "delete_control": None,
        "delete_key": None,
    }


def _wait_for_passkey_delete_control(
    driver: Any, trigger: Any, *, browser_context: Any | None = None,
) -> Any | None:
    """Wait for the visible destructive menu item owned by a row trigger."""
    for attempt in range(_PASSKEY_MENU_WAIT_ATTEMPTS):
        if not _context_is_current(driver, browser_context):
            return None
        try:
            control = driver.execute_script(_PASSKEY_MENU_SCRIPT, trigger)
        except Exception:  # noqa: BLE001 - an unreadable menu is an unknown state.
            control = None
        if not _context_is_current(driver, browser_context):
            return None
        if control is not None:
            return control
        if attempt + 1 < _PASSKEY_MENU_WAIT_ATTEMPTS:
            time.sleep(_POLL_DELAY_SECONDS)
    return None


def _context_is_current(driver: Any, browser_context: Any | None) -> bool:
    if browser_context is None:
        return True
    try:
        return browser_context.is_current(driver) is True
    except Exception:  # noqa: BLE001 - unverifiable context must not authorize an action.
        return False


def _is_settled_passkey_state(state: object) -> bool:
    """Return whether the passkey view has enough evidence for an action."""
    if not isinstance(state, dict):
        return False
    if (
        state.get("loaded") is not True
        or state.get("loading")
        or state.get("error")
        or state.get("ambiguous") is not False
    ):
        return False
    rows = state.get("rows")
    if not isinstance(rows, list):
        return False
    if not rows:
        return True
    keys = [
        item.get("key")
        for item in rows
        if isinstance(item, dict)
    ]
    return (
        len(keys) == len(rows)
        and all(isinstance(key, str) and key for key in keys)
        and len(set(keys)) == len(keys)
    )


def _wait_for_passkey_state(
    driver: Any,
    *,
    target_key: str | None,
    before_keys: set[str],
    expect_empty: bool,
    attempts: int = _STATE_POLL_ATTEMPTS,
    browser_context: Any | None = None,
    selection: selection_ui.Selection | None = None,
) -> bool:
    for _ in range(max(1, int(attempts))):
        if not _context_is_current(driver, browser_context):
            return False
        state = (
            selection_ui.inspect_postcondition(driver, selection)
            if selection is not None else _inspect_passkey_view(driver)
        )
        if not _context_is_current(driver, browser_context) or not isinstance(state, dict):
            return False
        if (
            state.get("loaded") is True
            and not state.get("loading")
            and not state.get("error")
            and state.get("ambiguous") is False
        ):
            rows = state.get("rows")
            if isinstance(rows, list):
                keys = {
                    str(item["key"])
                    for item in rows
                    if isinstance(item, dict) and isinstance(item.get("key"), str) and item["key"]
                }
                if len(keys) == len(rows):
                    if expect_empty:
                        if not keys:
                            return True
                    elif (
                        target_key is not None
                        and target_key in before_keys
                        and keys == before_keys - {target_key}
                    ):
                        return True
        time.sleep(_POLL_DELAY_SECONDS)
    return False


def _delete_passkey(
    driver: Any,
    *,
    password: str,
    totp_secret: str,
    checkpoint: Callable[[str, dict[str, object]], object] | None,
    removed_count: int,
    browser_context: Any | None = None,
) -> bool:
    if not _context_is_current(driver, browser_context):
        raise _CleanupError("identity_verification_failed")
    state = _inspect_passkey_view(driver)
    if (
        not _context_is_current(driver, browser_context)
        or state.get("loaded") is not True
        or state.get("loading")
        or state.get("error")
        or state.get("ambiguous") is not False
        or not isinstance(state.get("rows"), list)
        or not state.get("rows")
        or state.get("delete_control") is None
        or not isinstance(state.get("delete_key"), str)
        or not isinstance(state.get("target_label"), str)
        or not state["target_label"].strip()
    ):
        raise _CleanupError("passkey_state_unknown")
    before_keys = {
        item["key"] for item in state["rows"]
        if isinstance(item, dict) and isinstance(item.get("key"), str) and item["key"]
    }
    if len(before_keys) != len(state["rows"]) or state["delete_key"] not in before_keys:
        raise _CleanupError("passkey_state_unknown")
    target_key = state["delete_key"]
    target_label = state["target_label"]
    delete_control = state["delete_control"]
    selected = selection_ui.capture_selection(
        driver, delete_control, key=target_key, label=target_label, keys=before_keys,
    )
    if selected is None or not _context_is_current(driver, browser_context):
        raise _CleanupError("passkey_state_unknown")

    opens_menu = state.get("opens_menu") is True
    if opens_menu:
        _checkpoint(
            checkpoint,
            "passkey_submitted",
            passkeys_removed=False,
            logout_all_confirmed=False,
            removed_count=removed_count,
        )
        if not _context_is_current(driver, browser_context) or not selection_ui.verify_selection(
            driver, selected, delete_control, menu=False,
        ):
            raise _CleanupError("action_uncertain", submitted=True)
        try:
            delete_control.click()
        except Exception as exc:  # The click may have reached the page.
            raise _CleanupError("action_uncertain", submitted=True) from exc
        if not _context_is_current(driver, browser_context):
            raise _CleanupError("action_uncertain", submitted=True)
        delete_control = _wait_for_passkey_delete_control(
            driver, delete_control, browser_context=browser_context,
        )
        if (
            delete_control is None or not _context_is_current(driver, browser_context)
            or not selection_ui.bind_menu(driver, selected, delete_control)
        ):
            raise _CleanupError("action_uncertain", submitted=True)

    try:
        origin_token = browser_twofa_security_step_up.capture_action_origin(
            driver, delete_control, action="passkey", target_label=target_label,
        )
    except browser_twofa_security_step_up.StepUpError as exc:
        raise _CleanupError("action_uncertain", submitted=opens_menu) from exc
    _checkpoint(
        checkpoint,
        "passkey_submitted",
        passkeys_removed=False,
        logout_all_confirmed=False,
        removed_count=removed_count,
    )
    if not _context_is_current(driver, browser_context) or not selection_ui.verify_selection(
        driver, selected, delete_control, menu=opens_menu,
    ):
        raise _CleanupError("action_uncertain", submitted=True)
    if (
        not browser_twofa_security_step_up.verify_initial_control(driver, origin_token, delete_control)
        or not _context_is_current(driver, browser_context)
    ):
        raise _CleanupError("action_uncertain", submitted=True)
    try:
        delete_control.click()
    except Exception as exc:  # A submitted action must not be retried.
        raise _CleanupError("action_uncertain", submitted=True) from exc

    try:
        if not _context_is_current(driver, browser_context):
            raise _CleanupError("action_uncertain", submitted=True)
        browser_twofa_security_step_up.confirm_current_action(
            driver,
            password=password,
            totp_secret=totp_secret,
            action="passkey",
            origin_token=origin_token,
            checkpoint=lambda: _checkpoint(
                checkpoint,
                "passkey_submitted",
                passkeys_removed=False,
                logout_all_confirmed=False,
                removed_count=removed_count,
            ),
        )
        if not _wait_for_passkey_state(
            driver,
            target_key=target_key,
            before_keys=before_keys,
            expect_empty=False,
            browser_context=browser_context,
            selection=selected,
        ):
            raise _CleanupError("passkey_postcondition_unknown", submitted=True)
    except _CheckpointCallbackFailure:
        raise
    except (_CleanupError, browser_twofa_security_step_up.StepUpError) as exc:
        if exc.code in {"confirmation_missing", "step_up_timeout"}:
            if not _wait_for_passkey_state(
                driver,
                target_key=target_key,
                before_keys=before_keys,
                expect_empty=False,
                browser_context=browser_context,
                selection=selected,
            ):
                raise _CleanupError("passkey_postcondition_unknown", submitted=True) from exc
        elif exc.code != "passkey_postcondition_unknown":
            raise _CleanupError(exc.code, submitted=True) from exc
        else:
            raise _CleanupError(exc.code, submitted=True) from exc
    except Exception as exc:  # The submitted intent is now uncertain.
        raise _CleanupError("passkey_postcondition_unknown", submitted=True) from exc
    return True


def remove_all_passkeys(
    driver: Any,
    *,
    password: str,
    totp_secret: str,
    checkpoint: Callable[[str, dict[str, object]], object] | None,
    progress: Callable[..., object] | None,
    browser_context: Any | None = None,
) -> int:
    removed_count = 0
    action_count = 0
    empty_reads = 0
    last_wait_ready = False

    def wait_ready(state: dict[str, object]) -> bool:
        nonlocal empty_reads, last_wait_ready
        if not _is_settled_passkey_state(state):
            empty_reads = 0
            last_wait_ready = False
            return False
        rows = state.get("rows")
        if rows or state.get("empty") is True:
            empty_reads = 0
            last_wait_ready = True
            return True
        empty_reads += 1
        last_wait_ready = empty_reads >= 2
        return last_wait_ready

    def wait_for_passkey_view() -> dict[str, object]:
        nonlocal last_wait_ready
        last_wait_ready = False
        state = _wait_for_security_view(
            _inspect_passkey_view,
            driver,
            browser_context=browser_context,
            settled=wait_ready,
        )
        if not last_wait_ready:
            raise _CleanupError("passkey_state_unknown")
        return state

    while True:
        if not _context_is_current(driver, browser_context):
            raise _CleanupError("identity_verification_failed")
        state = wait_for_passkey_view()
        if not _context_is_current(driver, browser_context):
            raise _CleanupError("identity_verification_failed")
        rows = state.get("rows")
        if not isinstance(rows, list):
            raise _CleanupError("passkey_state_unknown")
        if not rows:
            time.sleep(_POLL_DELAY_SECONDS)
            confirmed = wait_for_passkey_view()
            if not _context_is_current(driver, browser_context):
                raise _CleanupError("identity_verification_failed")
            if confirmed.get("rows"):
                continue
            _checkpoint(
                checkpoint,
                "passkeys_removed",
                passkeys_removed=True,
                logout_all_confirmed=False,
                removed_count=removed_count,
            )
            if not _context_is_current(driver, browser_context):
                raise _CleanupError("identity_verification_failed")
            return removed_count
        if action_count >= _MAX_PASSKEY_ACTIONS:
            raise _CleanupError("passkey_action_limit")
        _report_progress(progress, "removing passkey")
        _delete_passkey(
            driver,
            password=password,
            totp_secret=totp_secret,
            checkpoint=checkpoint,
            removed_count=removed_count,
            browser_context=browser_context,
        )
        if not _context_is_current(driver, browser_context):
            raise _CleanupError("action_uncertain", submitted=True)
        action_count += 1
        removed_count += 1
        _checkpoint(
            checkpoint,
            "pending",
            passkeys_removed=False,
            logout_all_confirmed=False,
            removed_count=removed_count,
        )
        if not _context_is_current(driver, browser_context):
            raise _CleanupError("action_uncertain", submitted=True)



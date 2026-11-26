"""Inspect and confirm browser security step-up challenges."""
from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlsplit

_STEP_UP_WAIT_ATTEMPTS = 80
_POLL_DELAY_SECONDS = 0.25


class StepUpError(RuntimeError):
    """Step-up failure with a public-safe code and action state."""

    def __init__(self, code: str, *, submitted: bool = False):
        self.code = code
        self.submitted = submitted is True
        super().__init__(code)


@dataclass(frozen=True, repr=False)
class ActionOrigin:
    """Browser context and opaque token captured before a destructive action."""

    token: str = field(repr=False)
    action: str
    window_handle: str = field(repr=False)
    url: str = field(repr=False)
    page: Any = field(repr=False)


_CAPTURE_ACTION_ORIGIN_SCRIPT = r"""
return (() => {
  const control = arguments[0];
  const token = String(arguments[1] || '');
  const action = String(arguments[2] || '');
  const targetLabel = String(arguments[3] || '').trim();
  const visible = el => {
    const style = getComputedStyle(el), rect = el.getBoundingClientRect();
    return style.display !== 'none' && style.visibility !== 'hidden'
      && (rect.width > 0 || rect.height > 0 || el.getClientRects().length > 0);
  };
  if (location.origin !== 'https://chatgpt.com' || location.pathname !== '/settings/security'
    || location.search !== (action === 'logout' ? '?view=sessions' : '?view=passkeys')
    || !['logout', 'passkey'].includes(action) || action === 'passkey' && !targetLabel
    || !control || !control.isConnected || control.ownerDocument !== document || !token
    || !visible(control) || control.disabled
    || String(control.getAttribute('aria-disabled') || '').toLowerCase() === 'true') return false;
  const norm = value => String(value || '').normalize('NFKD')
    .replace(/[\u0300-\u036f]/g, '').replace(/[đĐ]/g, 'd').normalize('NFKC')
    .replace(/\s+/g, ' ').trim().toLowerCase();
  const logoutLabel = /^(?:(?:log ?out|sign ?out)(?: of)? all(?: devices| sessions)?|dang xuat(?: khoi)?(?: tat ca| moi)(?: cac)?(?: thiet bi| phien)?|すべての(?:デバイス|セッション)からログアウト|すべてログアウト)[?!.？。]?$/;
  const names = [control.innerText || control.textContent, control.getAttribute('aria-label'),
    control.getAttribute('title'), control.getAttribute('value')].map(norm).filter(Boolean);
  if (action === 'logout' && (!names.length || !names.every(name => logoutLabel.test(name)))) return false;
  const scopes = [...document.querySelectorAll('dialog, [role="dialog"], [data-testid*="modal" i]')];
  const ancestors = [];
  for (let el = control.parentElement; el && el !== document.body; el = el.parentElement) ancestors.push(el);
  const tabs = [...document.querySelectorAll('[role="tab"], [aria-current="page"]')];
  const viewScope = typeof control.closest === 'function'
    ? (control.closest('main, [role="main"], .overflow-y-auto, dialog, [role="dialog"]') || control.parentElement || document.body)
    : (control.parentElement || document.body);
  const old = globalThis.__securityCleanupActionOrigin;
  if (old && old.observer) old.observer.disconnect();
  const isSpecialNode = node => node && node.nodeType === 1 && (
    node.tagName === 'DIALOG'
    || ['dialog', 'tab'].includes(String(node.getAttribute?.('role') || '').toLowerCase())
    || node.getAttribute?.('aria-current') === 'page'
    || /modal/i.test(String(node.getAttribute?.('data-testid') || ''))
    || (typeof node.querySelector === 'function' && !!node.querySelector('dialog, [role="dialog"], [data-testid*="modal" i], [role="tab"], [aria-current="page"]'))
  );
  const recordTouches = (record, targetNode, scopeNode) => {
    if (!targetNode || !targetNode.isConnected || (scopeNode && !scopeNode.isConnected)) return true;
    const t = record && record.target;
    if (!t) return true;
    if (origin.tabs.some(tab => tab === t || (typeof tab.contains === 'function' && tab.contains(t)))) return true;
    if (t === targetNode || (typeof targetNode.contains === 'function' && targetNode.contains(t))) return true;
    if (scopeNode && (t === scopeNode || (typeof scopeNode.contains === 'function' && scopeNode.contains(t)))) return true;
    const changedNodes = [...(record.addedNodes || []), ...(record.removedNodes || [])];
    if (changedNodes.some(isSpecialNode)) return true;
    if (typeof t.contains === 'function' && (t.contains(targetNode) || (scopeNode && t.contains(scopeNode)))) {
      if (record.type !== 'childList') return true;
      return changedNodes.some(n => n === targetNode || n === scopeNode
        || (typeof n?.contains === 'function' && (n.contains(targetNode) || (scopeNode && n.contains(scopeNode)))));
    }
    return false;
  };
  const origin = {
    token, action, targetLabel, control, controlMarkup: control.outerHTML, viewScope,
    document, root: document.documentElement, body: document.body, url: location.href, scopes, ancestors,
    tabs, tabMarkup: tabs.map(tab => tab.outerHTML), initialChanged: false,
    controlScopes: scopes.filter(scope => scope.contains(control)),
    candidate: null, candidateScope: null, candidateMarkup: null, candidateChanged: false,
  };
  origin.handleRecords = records => {
    for (const record of records || []) {
      if (!origin.initialChanged && recordTouches(record, origin.control, origin.viewScope)) {
        origin.initialChanged = true;
      }
      if (origin.candidate && !origin.candidateChanged && recordTouches(record, origin.candidate, origin.candidateScope)) {
        origin.candidateChanged = true;
      }
    }
  };
  origin.observer = new MutationObserver(records => origin.handleRecords(records));
  origin.observer.observe(document, {attributes: true, childList: true, characterData: true, subtree: true});
  globalThis.__securityCleanupActionOrigin = origin;
  return true;
})()
"""

_VALIDATE_INITIAL_CONTROL_SCRIPT = r"""
return (() => {
  const control = arguments[0], token = String(arguments[1] || '');
  const origin = globalThis.__securityCleanupActionOrigin;
  if (origin && origin.observer && typeof origin.handleRecords === 'function') {
    origin.handleRecords(origin.observer.takeRecords());
  }
  const style = control && getComputedStyle(control);
  const rect = control && control.getBoundingClientRect();
  const scopes = control ? [...document.querySelectorAll('dialog, [role="dialog"], [data-testid*="modal" i]')]
    .filter(scope => scope.contains(control)) : [];
  const tabs = [...document.querySelectorAll('[role="tab"], [aria-current="page"]')];
  return !!origin && origin.token === token && origin.document === document
    && origin.root === document.documentElement && origin.body === document.body && origin.url === location.href
    && !origin.initialChanged
    && tabs.length === origin.tabs.length
    && tabs.every((tab, index) => tab === origin.tabs[index] && tab.outerHTML === origin.tabMarkup[index])
    && control === origin.control && control.isConnected && control.ownerDocument === document
    && control.outerHTML === origin.controlMarkup && !control.disabled
    && String(control.getAttribute('aria-disabled') || '').toLowerCase() !== 'true'
    && style.display !== 'none' && style.visibility !== 'hidden'
    && (rect.width > 0 || rect.height > 0 || control.getClientRects().length > 0)
    && scopes.length === origin.controlScopes.length
    && scopes.every((scope, index) => scope === origin.controlScopes[index]);
})()
"""

_STEP_UP_SCRIPT = r"""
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
  const action = String(arguments[0] || '').toLowerCase();
  const token = String(arguments[1] || '');
  const origin = globalThis.__securityCleanupActionOrigin;
  const sameActionUrl = (actionName, expectedUrl, currentUrl) => {
    if (expectedUrl === currentUrl) return true;
    if (actionName !== 'passkey') return false;
    try {
      const e = new URL(expectedUrl), c = new URL(currentUrl);
      if (e.origin !== 'https://chatgpt.com' || e.pathname !== '/settings/security'
        || c.origin !== 'https://chatgpt.com' || c.pathname !== '/settings/security' || c.hash) return false;
      const p = c.searchParams;
      const allowed = new Set(['view', 'action', 'factor', 'factor_id', 'action_attempt_id']);
      return p.get('view') === 'passkeys' && [...p.keys()].every(k => allowed.has(k))
        && p.get('action') === 'disable' && p.get('factor') === 'passkey'
        && !!String(p.get('factor_id') || '').trim();
    } catch { return false; }
  };
  const tabs = [...document.querySelectorAll('[role="tab"], [aria-current="page"]')];
  const originValid = !!token && !!origin && origin.token === token && origin.action === action
    && origin.document === document && origin.root === document.documentElement && origin.body === document.body
    && sameActionUrl(action, origin.url, location.href) && tabs.length === origin.tabs.length
    && tabs.every((tab, index) => tab === origin.tabs[index] && tab.outerHTML === origin.tabMarkup[index]);
  const emptyState = {
    password_input: null, otp_visible: false, otp_email_only: false,
    otp_non_authenticator: false, otp_authenticator: false, submit_control: null,
    submit_is_native: false, submit_is_confirm: false, confirm_control: null,
    origin_valid: originValid, confirm_distinct: false,
  };
  if (!['https://chatgpt.com', 'https://auth.openai.com'].includes(location.origin)) {
    return {...emptyState, origin_valid: false};
  }
  const dialogs = [...document.querySelectorAll('dialog, [role="dialog"], [data-testid*="modal" i]')]
    .filter(visible);
  const newDialogs = originValid ? dialogs.filter(el => !origin.scopes.includes(el)) : [];
  const distinctDialogs = newDialogs.filter(el => !el.contains(origin.control)
    && !origin.control.contains(el) && !origin.ancestors.some(ancestor => ancestor.contains(el)));
  const dialog = originValid
    ? newDialogs.length === 1 && distinctDialogs.length === 1 ? distinctDialogs[0] : null
    : dialogs[0];
  if (originValid && dialog && /heightAnimated/i.test(String(dialog.getAttribute('class') || ''))
    && dialog.getAttribute('data-dialog-height-ready') !== 'true') {
    return emptyState;
  }
  const stepUpForm = [...document.querySelectorAll('form')].find(form => visible(form)
    && form.querySelector('input[type="password"], input[autocomplete="current-password"], '
      + 'input[autocomplete="one-time-code"], input[name*="otp" i], input[name*="code" i], '
      + 'input[inputmode="numeric"], input[type="tel"]'));
  const scope = dialog || stepUpForm;
  if (!scope) return emptyState;
  const credentialScope = originValid ? document : scope;
  const passwordField = [...credentialScope.querySelectorAll(
    'input[type="password"], input[autocomplete="current-password"], input[name*="password" i]'
  )].find(visible);
  const passwordInput = passwordField && !passwordField.readOnly && !passwordField.disabled ? passwordField : null;
  const otpFields = [...credentialScope.querySelectorAll(
    'input[autocomplete="one-time-code"], input[name*="otp" i], input[name*="code" i], '
    + 'input[inputmode="numeric"], input[type="tel"]'
  )].filter(visible);
  const otpInputs = otpFields.filter(el => !el.readOnly && !el.disabled);
  const otpVisible = otpFields.length > 0;
  const credentialInput = passwordField || otpFields[0];
  const credentialForm = credentialInput ? (credentialInput.form || scope) : null;
  const inputHints = otpFields.map(el => [el.getAttribute('name'), el.getAttribute('id'),
    el.getAttribute('aria-label'), el.getAttribute('placeholder'), el.getAttribute('data-testid')]
    .map(norm).join(' ')).join(' ');
  const instructionScope = dialog || stepUpForm.closest('main, [role="main"]') || stepUpForm.parentElement || scope;
  const instructions = [...instructionScope.querySelectorAll('h1, h2, h3, h4, p, label, [role="heading"], span')]
    .filter(el => visible(el) && !el.closest('button, [role="button"], a, [role="link"]'))
    .map(el => norm(el.innerText || el.textContent || ''));
  const challengeText = `${inputHints} ${instructions.join(' ')}`.replace(/[_-]+/g, ' ');
  const emailOnly = otpVisible && (
    /email.{0,20}(?:otp|code|verification)|(?:otp|code).{0,20}email/.test(inputHints)
    || instructions.some(text => /(?:email|e-mail|mailbox|inbox|@|thu dien tu|hop thu|メール|受信トレイ)/.test(text)
      && /(?:code|otp|verif|sent|send|emailed|check your|ma |gui|コード|確認|送信)/.test(text))
  );
  const nonAuthenticatorChallenge = otpVisible
    && /(?:sms|text message|texted|phone|mobile|telephone|recovery code|backup code|backup key|phone number|so dien thoai|tin nhan|ma phuc hoi|ma du phong|テキストメッセージ|電話番号|バックアップコード|リカバリーコード)/.test(challengeText);
  const authenticatorChallenge = otpVisible && !nonAuthenticatorChallenge && (
    /(?:authenticator|authentication app|one[- ]time password|totp|time[- ]based|ma xac thuc|ung dung xac thuc|認証アプリ|ワンタイム|二要素|多要素)/.test(challengeText)
    || (otpFields.length > 0 && !emailOnly && !/(?:sms|text message|phone|mobile|recovery|backup)/.test(challengeText))
  );
  const cancelWord = /cancel|back|close|huy|quay lai|dong|キャンセル|戻る|閉じる/;
  const actionControls = [...scope.querySelectorAll(
    'button, [role="button"], input[type="submit"], input[type="button"]'
  )].filter(enabled);
  const submitControl = actionControls.find(el => {
    const label = attrs(el);
    return ['submit', 'continue', 'verify', 'next', 'confirm', 'tiep tuc', 'xac nhan', '続行', '続ける', '確認', '次へ', '送信'].some(marker => label.includes(marker))
      && !cancelWord.test(label)
      && (el.form === credentialForm || el.getAttribute('type') === 'submit');
  });
  const submitIsNative = !!credentialForm && !!submitControl
    && submitControl.form === credentialForm
    && (submitControl.tagName === 'BUTTON'
      && (!submitControl.getAttribute('type') || submitControl.getAttribute('type').toLowerCase() === 'submit')
      || submitControl.tagName === 'INPUT'
      && submitControl.getAttribute('type')?.toLowerCase() === 'submit');

  const labels = el => [el.innerText, el.getAttribute('aria-label'), el.getAttribute('title'),
    el.getAttribute('value')].map(norm).filter(Boolean);
  const headings = dialog ? [...dialog.querySelectorAll('h1, h2, h3, h4, h5, h6, [role="heading"]')]
    .filter(visible).map(el => norm(el.innerText || el.textContent)).filter(Boolean) : [];
  const logoutTitle = /^(?:log ?out|sign ?out)(?: of)? all(?: devices| sessions)?[?!.？。]?$|^dang xuat(?: khoi)?(?: tat ca| moi)(?: cac)?(?: thiet bi| phien)?[?!.？。]?$|^すべての(?:デバイス|セッション)からログアウト(?:しますか)?[?!.？。]?$/;
  const logoutButton = /^(?:(?:log ?out|sign ?out)(?: of)?(?: all(?: devices| sessions)?)?|dang xuat(?:(?: khoi)?(?: tat ca| moi)?(?: cac)?(?: thiet bi| phien)?)?|すべての(?:デバイス|セッション)からログアウト|すべてログアウト|ログアウト)[?!.？。]?$/;
  const passkeyButton = /^(?:remove|delete|revoke|xoa|go|go bo|thu hoi|削除|消去|取り消し|撤回)[?!.？。]?$/;
  const passkeyNoun = '(?:passkey|security[- ]key|webauthn|(?:ma )?khoa truy cap|(?:ma )?khoa bao mat|パスキー|セキュリティ[\\s-]*キー)';
  const escape = value => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const target = originValid ? norm(origin.targetLabel) : '';
  const passkeyVerb = '(?:remove|delete|revoke|xoa|go|go bo|thu hoi)';
  const jaPasskeyVerb = '(?:削除|消去|取り消し|撤回)(?:しますか)?';
  const passkeyTitle = target && new RegExp(
    `^(?:${passkeyVerb} (?:${passkeyNoun} ${escape(target)}|${escape(target)}(?: \\(${passkeyNoun}\\)| ${passkeyNoun})?)|(?:${passkeyNoun}\\s*)?(?:「${escape(target)}」|${escape(target)})\\s*を\\s*${jaPasskeyVerb})[?!.？。]?$`
  );
  const modalText = dialog ? norm(dialog.innerText || dialog.textContent) : '';
  const rightHeading = headings.length === 1 && (action === 'logout' ? logoutTitle.test(headings[0])
    : action === 'passkey' && !!passkeyTitle && passkeyTitle.test(headings[0]));
  const unsafeText = /multi[- ]factor|two[- ]factor|\bmfa\b|\b2fa\b|totp|authenticator|ung dung xac thuc|認証アプリ|多要素認証|二要素認証/;
  const singleSessionText = /(?:log ?out|sign ?out)(?: of)? (?:only |the )?(?:this|current|one|single) (?:device|session)|(?:this|current|one|single) (?:device|session) only|dang xuat (?:chi )?(?:thiet bi|phien) nay|この(?:デバイス|セッション)のみからログアウト|この(?:デバイス|セッション)からログアウト/;
  const candidates = rightHeading && !(action === 'passkey' && unsafeText.test(modalText))
    && !(action === 'logout' && singleSessionText.test(modalText))
    ? actionControls.filter(el => {
      const names = labels(el);
      const matcher = action === 'logout' ? logoutButton : passkeyButton;
      return names.length > 0 && names.every(name => matcher.test(name))
        && el !== origin.control && !origin.control.contains(el)
        && el.outerHTML !== origin.controlMarkup;
    }) : [];
  const confirmControl = candidates.length === 1 ? candidates[0] : null;
  if (originValid && confirmControl) {
    origin.observer.disconnect();
    if (typeof origin.observer.takeRecords === 'function') origin.observer.takeRecords();
    origin.candidate = confirmControl;
    origin.candidateScope = dialog;
    origin.candidateMarkup = dialog.outerHTML;
    origin.candidateChanged = false;
    origin.observer.observe(document, {attributes: true, childList: true, characterData: true, subtree: true});
  }
  return {
    password_input: passwordInput || null,
    password_visible: !!passwordField,
    password_value: passwordField ? String(passwordField.value || '') : null,
    otp_visible: otpVisible,
    otp_email_only: emailOnly,
    otp_non_authenticator: nonAuthenticatorChallenge,
    otp_authenticator: authenticatorChallenge,
    otp_inputs: otpInputs,
    otp_ready: otpInputs.length === otpFields.length,
    otp_values: otpFields.map(el => String(el.value || '')),
    submit_control: submitControl || null,
    submit_is_native: submitIsNative,
    submit_is_confirm: !!confirmControl && (!passwordField && !otpVisible || submitControl === confirmControl),
    confirm_control: confirmControl || null,
    origin_valid: originValid,
    confirm_distinct: originValid && !!dialog && !!confirmControl
      && confirmControl !== origin.control && !origin.control.contains(confirmControl),
  };
})()
"""

_VALIDATE_CONFIRMATION_SCRIPT = r"""
return (() => {
  const control = arguments[0], token = String(arguments[1] || ''), action = String(arguments[2] || '');
  const origin = globalThis.__securityCleanupActionOrigin;
  const sameActionUrl = (actionName, expectedUrl, currentUrl) => {
    if (expectedUrl === currentUrl) return true;
    if (actionName !== 'passkey') return false;
    try {
      const e = new URL(expectedUrl), c = new URL(currentUrl);
      if (e.origin !== 'https://chatgpt.com' || e.pathname !== '/settings/security'
        || c.origin !== 'https://chatgpt.com' || c.pathname !== '/settings/security' || c.hash) return false;
      const p = c.searchParams;
      const allowed = new Set(['view', 'action', 'factor', 'factor_id', 'action_attempt_id']);
      return p.get('view') === 'passkeys' && [...p.keys()].every(k => allowed.has(k))
        && p.get('action') === 'disable' && p.get('factor') === 'passkey'
        && !!String(p.get('factor_id') || '').trim();
    } catch { return false; }
  };
  const tabs = [...document.querySelectorAll('[role="tab"], [aria-current="page"]')];
  if (origin && origin.observer && typeof origin.handleRecords === 'function') {
    origin.handleRecords(origin.observer.takeRecords());
  }
  if (!origin || origin.token !== token || origin.action !== action
    || origin.document !== document || origin.root !== document.documentElement || origin.body !== document.body
    || !sameActionUrl(action, origin.url, location.href) || control !== origin.candidate
    || tabs.length !== origin.tabs.length
    || !tabs.every((tab, index) => tab === origin.tabs[index] && tab.outerHTML === origin.tabMarkup[index])) return false;
  const dialog = origin.candidateScope;
  if (!dialog || !dialog.isConnected || !control.isConnected || !dialog.contains(control)
    || origin.candidateChanged
    || dialog.outerHTML !== origin.candidateMarkup) return false;
  const visible = el => {
    const style = getComputedStyle(el), rect = el.getBoundingClientRect();
    return style.display !== 'none' && style.visibility !== 'hidden'
      && (rect.width > 0 || rect.height > 0 || el.getClientRects().length > 0);
  };
  const dialogs = [...document.querySelectorAll('dialog, [role="dialog"], [data-testid*="modal" i]')]
    .filter(visible).filter(el => !origin.scopes.includes(el));
  const credentials = [...document.querySelectorAll(
    'input[type="password"], input[autocomplete="current-password"], input[name*="password" i], '
    + 'input[autocomplete="one-time-code"], input[name*="otp" i], input[name*="code" i], '
    + 'input[inputmode="numeric"], input[type="tel"]'
  )].some(visible);
  return dialogs.length === 1 && dialogs[0] === dialog && visible(control)
    && !control.disabled && String(control.getAttribute('aria-disabled') || '').toLowerCase() !== 'true'
    && !credentials;
})()
"""


def _same_action_url(origin: ActionOrigin, current_url: object) -> bool:
    current = str(current_url or "")
    if current == origin.url:
        return True
    if origin.action != "passkey":
        return False
    try:
        orig_parsed = urlsplit(origin.url)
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
        and params.get("action") == "disable"
        and params.get("factor") == "passkey"
        and bool(str(params.get("factor_id") or "").strip())
    )


def _same_context(driver: Any, origin: ActionOrigin, control: Any = None) -> bool:
    try:
        if driver.current_window_handle != origin.window_handle or not _same_action_url(origin, driver.current_url):
            return False
        if origin.page is not None and driver.page is not origin.page:
            return False
        if control is not None and hasattr(control, "page"):
            return origin.page is not None and control.page is origin.page
        return True
    except Exception:  # noqa: BLE001 - an unavailable browser context is not trustworthy.
        return False


def capture_action_origin(
    driver: Any, control: Any, *, action: str, target_label: str | None = None,
) -> ActionOrigin:
    """Bind the initial action to its live tab, document, scope, and target."""
    if action not in {"logout", "passkey"} or (
        action == "passkey" and (not isinstance(target_label, str) or not target_label.strip())
    ):
        raise StepUpError("action_uncertain", submitted=True)
    try:
        page = getattr(driver, "page", None)
        origin = ActionOrigin(
            token=uuid.uuid4().hex,
            action=action,
            window_handle=driver.current_window_handle,
            url=driver.current_url,
            page=page,
        )
        if not _same_context(driver, origin, control):
            raise StepUpError("action_uncertain", submitted=True)
        captured = driver.execute_script(
            _CAPTURE_ACTION_ORIGIN_SCRIPT, control, origin.token, action, target_label or "",
        )
        if captured is not True or not _same_context(driver, origin, control):
            raise StepUpError("action_uncertain", submitted=True)
        validated = driver.execute_script(_VALIDATE_INITIAL_CONTROL_SCRIPT, control, origin.token)
        if validated is not True or not _same_context(driver, origin, control):
            raise StepUpError("action_uncertain", submitted=True)
    except StepUpError:
        raise
    except Exception as exc:  # The action origin cannot be trusted.
        raise StepUpError("action_uncertain", submitted=True) from exc
    return origin


def verify_initial_control(driver: Any, origin: ActionOrigin, control: Any) -> bool:
    """Recheck the captured action after checkpointing and before clicking."""
    try:
        return bool(
            isinstance(origin, ActionOrigin) and _same_context(driver, origin, control)
            and driver.execute_script(_VALIDATE_INITIAL_CONTROL_SCRIPT, control, origin.token) is True
            and _same_context(driver, origin, control)
        )
    except Exception:  # noqa: BLE001 - an unreadable action is not trustworthy.
        return False


def _inspect_step_up(
    driver: Any, action: str | None = None, origin_token: str | None = None,
) -> dict[str, object]:
    try:
        result = driver.execute_script(_STEP_UP_SCRIPT, action or "", origin_token or "")
    except Exception:  # noqa: BLE001 - an unreadable DOM is an explicit failure.
        return {
            "password_input": None,
            "otp_visible": False,
            "otp_email_only": False,
            "otp_non_authenticator": False,
            "otp_authenticator": False,
            "submit_control": None,
            "submit_is_native": False,
            "submit_is_confirm": False,
            "confirm_control": None,
        }
    return result if isinstance(result, dict) else {
        "password_input": None,
        "otp_visible": False,
        "otp_email_only": False,
        "otp_non_authenticator": False,
        "otp_authenticator": False,
        "submit_control": None,
        "submit_is_native": False,
        "submit_is_confirm": False,
        "confirm_control": None,
    }


def confirm_current_action(
    driver: Any,
    *,
    password: str,
    totp_secret: str,
    action: str,
    checkpoint: Callable[[], None],
    origin_token: ActionOrigin | None = None,
) -> bool:
    """Confirm a newly appearing action-specific dialog without reauthentication."""
    if not isinstance(origin_token, ActionOrigin) or origin_token.action != action:
        raise StepUpError("action_uncertain", submitted=True)
    for attempt in range(_STEP_UP_WAIT_ATTEMPTS):
        if not _same_context(driver, origin_token):
            raise StepUpError("action_uncertain", submitted=True)
        state = _inspect_step_up(driver, action, origin_token.token)
        if state.get("origin_valid") is not True or not _same_context(driver, origin_token):
            raise StepUpError("action_uncertain", submitted=True)
        if (
            state.get("password_input") is not None
            or state.get("password_visible") is True
            or state.get("otp_visible") is True
        ):
            raise StepUpError("action_uncertain", submitted=True)
        confirm_control = state.get("confirm_control")
        if confirm_control is not None and state.get("confirm_distinct") is True:
            checkpoint()
            try:
                if not _same_context(driver, origin_token, confirm_control):
                    raise StepUpError("action_uncertain", submitted=True)
                valid = driver.execute_script(
                    _VALIDATE_CONFIRMATION_SCRIPT, confirm_control, origin_token.token, action,
                )
                if valid is not True or not _same_context(driver, origin_token, confirm_control):
                    raise StepUpError("action_uncertain", submitted=True)
                confirm_control.click()
            except StepUpError:
                raise
            except Exception as exc:  # The action may now be uncertain.
                raise StepUpError("action_uncertain", submitted=True) from exc
            return True
        if attempt + 1 < _STEP_UP_WAIT_ATTEMPTS:
            time.sleep(_POLL_DELAY_SECONDS)
    raise StepUpError("action_uncertain", submitted=True)

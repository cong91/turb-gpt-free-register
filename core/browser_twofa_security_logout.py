"""Log out all sessions through the current browser Security view."""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from core import browser_twofa_security_step_up
from core.browser_twofa_security_context import (
    _checkpoint,
    _CheckpointCallbackFailure,
    _CleanupError,
    _wait_for_security_view,
)

_STATE_POLL_ATTEMPTS = 80
_POLL_DELAY_SECONDS = 0.25


_SESSIONS_VIEW_SCRIPT = r"""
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
  const sessionsWord = /session|sessions|devices?|phien|cac phien|thiet bi|セッション|デバイス/;
  const securityWord = /security|bao mat|セキュリティ/;
  const logoutWord = /log ?out all|logout all|sign ?out all|all devices|dang xuat tat ca|tat ca thiet bi|すべての(?:デバイス|セッション)からログアウト/;
  const loadingWord = /loading|dang tai|please wait|cho mot chut|読み込み中|読み込んでいます|ロード中|お待ちください/;
  const errorWord = /something went wrong|unable to load|failed to load|error|khong the tai|da xay ra loi|エラー|読み込めません|問題が発生/;
  if (location.origin !== 'https://chatgpt.com' || location.pathname !== '/settings/security'
    || location.search !== '?view=sessions') return {
    loaded: false, loading: false, error: false,
    logout_control: null, logged_out: false,
  };
  const all = [...document.querySelectorAll('*')].filter(visible);
  const heading = all.find(el => isHeading(el) && sessionsWord.test(attrs(el)));
  const security = all.find(el => isHeading(el) && securityWord.test(attrs(el)));
  if (!heading) return {
    loaded: false, loading: false, error: false,
    logout_control: null, logged_out: false,
  };
  const isViewRoot = el => el.tagName === 'MAIN' || el.getAttribute('role') === 'main'
    || /(?:^|\s)overflow-y-auto(?:\s|$)/.test(String(el.getAttribute('class') || ''));
  let root = heading;
  while (root.parentElement && root.parentElement !== document.body && !isViewRoot(root)) {
    root = root.parentElement;
  }
  const controls = [...root.querySelectorAll(
    'button, a[href], input[type="button"], input[type="submit"], [role="button"]'
  )].filter(enabled).filter(el => /^(?:(log ?out|sign ?out)( of)? all( devices| sessions)?|dang xuat(?: khoi)?(?: tat ca| moi)(?: cac)?(?: thiet bi| phien)?|すべての(?:デバイス|セッション)からログアウト|すべてログアウト)$/
    .test(norm(el.innerText || el.textContent || el.getAttribute('aria-label') || '')));
  const text = attrs(root);
  return {
    loaded: !!heading && (!!security || sessionsWord.test(text)),
    loading: !!root.querySelector('[aria-busy="true"]') || loadingWord.test(text),
    error: errorWord.test(text) || controls.length > 1,
    logout_control: controls.length === 1 ? controls[0] : null,
    logged_out: false,
  };
})()
"""

_LOGGED_OUT_SCRIPT = r"""
return (() => {
  const visible = el => {
    if (!el) return false;
    const style = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    return style.display !== 'none' && style.visibility !== 'hidden'
      && (rect.width > 0 || rect.height > 0 || el.getClientRects().length > 0);
  };
  const norm = value => String(value || '').normalize('NFKD')
    .replace(/[\u0300-\u036f]/g, '').replace(/[đĐ]/g, 'd').normalize('NFKC')
    .replace(/\s+/g, ' ').trim().toLowerCase();
  const text = [...document.querySelectorAll('body, h1, h2, h3, button, a, [role="button"]')]
    .filter(visible).map(el => norm(el.innerText || el.textContent || '')).join(' ');
  const controls = [...document.querySelectorAll(
    'button, a[href], input[type="submit"], [role="button"]'
  )].filter(visible).map(el => norm(el.innerText || el.textContent || el.getAttribute('aria-label') || ''));
  const signInControl = controls.some(label => /^(log ?in|sign ?in|continue with email|dang nhap|ログイン|サインイン|メールアドレスで続行)$/.test(label));
  const continueControl = controls.some(label => /^(continue|tiep tuc|続行|続ける)$/.test(label));
  const signUpControl = controls.some(label => /^(sign up( for free)?|create account|dang ky( mien phi)?|新規登録|無料で登録|アカウントを作成)$/.test(label));
  const signInInput = [...document.querySelectorAll(
    'input[type="email"], input[name="email"], input[name="username"], input[autocomplete="username"], input[type="password"]'
  )].some(visible);
  const forceLoginTitle = /^(?:your session has expired|session expired|phien(?: lam viec| dang nhap)? cua ban da het han|セッションの有効期限が切れました)[.!。]?$/;
  const forceLoginBody = /please (?:log|sign) in again to continue|vui long dang nhap lai de tiep tuc|もう一度(?:ログイン|サインイン)してください/;
  const forceLoginModal = signInControl
    && [...document.querySelectorAll('h1, h2, h3, [role="heading"], div, p')]
      .filter(visible).some(el => forceLoginTitle.test(norm(el.innerText || el.textContent || '')))
    && forceLoginBody.test(text);
  return (((signInControl && (signInInput || signUpControl)) || (continueControl && signInInput))
    && /log ?in|sign ?in|welcome back|dang nhap|ログイン|サインイン|おかえりなさい/.test(text))
    || forceLoginModal;
})()
"""


def _is_official_logout_url(url: object) -> bool:
    try:
        parsed = urlsplit(str(url or ""))
    except ValueError:
        return False
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"chatgpt.com", "auth.openai.com"}
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return False
    if parsed.hostname == "chatgpt.com":
        return parsed.path in {"/", "/auth/login", "/login", "/settings/general-settings", "/settings/security"}
    return parsed.path in {"/log-in", "/login", "/log-in-or-create-account"} or parsed.path.startswith("/u/login")


def _inspect_sessions_view(driver: Any) -> dict[str, object]:
    try:
        result = driver.execute_script(_SESSIONS_VIEW_SCRIPT)
    except Exception:  # noqa: BLE001 - an unreadable DOM is an unknown state.
        return {
            "loaded": False,
            "loading": False,
            "error": False,
            "logout_control": None,
            "logged_out": False,
        }
    return result if isinstance(result, dict) else {
        "loaded": False,
        "loading": False,
        "error": False,
        "logout_control": None,
        "logged_out": False,
    }


def _inspect_logged_out_ui(driver: Any) -> bool:
    if not _is_official_logout_url(getattr(driver, "current_url", "")):
        return False
    try:
        return driver.execute_script(_LOGGED_OUT_SCRIPT) is True
    except Exception:  # noqa: BLE001 - visible state cannot be confirmed.
        return False


def _require_browser_context(driver: Any, browser_context: Any, *, submitted: bool) -> None:
    if browser_context is None:
        return
    try:
        current = browser_context.is_current(driver) is True
    except Exception:  # noqa: BLE001 - an unreadable pinned context is not trustworthy.
        current = False
    if not current:
        raise _CleanupError("action_uncertain", submitted=submitted)


def _wait_for_logged_out_ui(
    driver: Any, attempts: int = _STATE_POLL_ATTEMPTS, *, browser_context: Any = None,
) -> bool:
    for _ in range(max(1, int(attempts))):
        _require_browser_context(driver, browser_context, submitted=True)
        logged_out = _inspect_logged_out_ui(driver)
        _require_browser_context(driver, browser_context, submitted=True)
        if logged_out:
            return True
        time.sleep(_POLL_DELAY_SECONDS)
    return False


def logout_all(
    driver: Any,
    *,
    password: str,
    totp_secret: str,
    checkpoint: Callable[[str, dict[str, object]], object] | None,
    removed_count: int,
    browser_context: Any = None,
) -> None:
    _require_browser_context(driver, browser_context, submitted=False)
    state = _wait_for_security_view(_inspect_sessions_view, driver, browser_context=browser_context)
    _require_browser_context(driver, browser_context, submitted=False)
    if (
        state.get("loaded") is not True
        or state.get("loading")
        or state.get("error")
        or state.get("logout_control") is None
    ):
        raise _CleanupError("logout_state_unknown")

    control = state["logout_control"]
    try:
        origin_token = browser_twofa_security_step_up.capture_action_origin(driver, control, action="logout")
    except browser_twofa_security_step_up.StepUpError as exc:
        raise _CleanupError("logout_state_unknown") from exc
    _require_browser_context(driver, browser_context, submitted=False)
    _checkpoint(
        checkpoint,
        "logout_submitted",
        passkeys_removed=True,
        logout_all_confirmed=False,
        removed_count=removed_count,
    )
    _require_browser_context(driver, browser_context, submitted=True)
    if not browser_twofa_security_step_up.verify_initial_control(driver, origin_token, control):
        raise _CleanupError("action_uncertain", submitted=True)
    _require_browser_context(driver, browser_context, submitted=True)
    try:
        control.click()
    except Exception as exc:  # A submitted action must not be retried.
        raise _CleanupError("action_uncertain", submitted=True) from exc
    def confirmation_checkpoint() -> None:
        _require_browser_context(driver, browser_context, submitted=True)
        _checkpoint(
            checkpoint,
            "logout_submitted",
            passkeys_removed=True,
            logout_all_confirmed=False,
            removed_count=removed_count,
        )
        _require_browser_context(driver, browser_context, submitted=True)

    try:
        _require_browser_context(driver, browser_context, submitted=True)
        confirmed = browser_twofa_security_step_up.confirm_current_action(
            driver,
            password=password,
            totp_secret=totp_secret,
            action="logout",
            origin_token=origin_token,
            checkpoint=confirmation_checkpoint,
        )
        if confirmed is not True:
            raise _CleanupError("action_uncertain", submitted=True)
        if browser_context is None:
            logged_out = _wait_for_logged_out_ui(driver)
        else:
            logged_out = _wait_for_logged_out_ui(driver, browser_context=browser_context)
        if not logged_out:
            raise _CleanupError("logout_postcondition_unknown", submitted=True)
    except _CheckpointCallbackFailure:
        raise
    except (_CleanupError, browser_twofa_security_step_up.StepUpError) as exc:
        raise _CleanupError(exc.code, submitted=True) from exc
    except Exception as exc:  # A submitted logout cannot be retried.
        raise _CleanupError("logout_postcondition_unknown", submitted=True) from exc



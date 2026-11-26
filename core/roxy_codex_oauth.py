"""通过 RoxyBrowser 指纹浏览器执行 Codex OAuth 授权。"""
from __future__ import annotations

import logging
import random
import time
from contextvars import ContextVar
from urllib.parse import urlparse

from config import roxybrowser as _roxy_cfg
from core import codex_oauth as _codex_proto
from core import sms_provider
from core.browser_auth_actions import _click_passwordless_signup_if_present
from core.browser_credential_login import classify_login_state
from core.browser_email_entry import _submit_email_step, _type_email_address
from core.browser_login_password_choice import (
    LoginPasswordChoiceError,
    choose_login_password,
    has_login_password_form,
    is_login_code_entry,
    is_trusted_login_url,
)
from core.browser_page_actions import (
    _clear_otp_inputs,
    _click_any,
    _email_otp_page_state,
    _find_any,
    _human_click,
    _human_type_text,
    _is_email_verification_page,
    _is_login_password_page,
    _maybe_accept,
    _type_otp,
    _wait_after_email_otp_submit,
)
from core.browser_selenium_adapter import (
    build_selenium_driver as _build_driver,
)
from core.browser_selenium_adapter import (
    center_browser_window as _center_browser_window,
)
from core.email_provider import wait_for_otp
from core.humanize import delay as human_delay
from core.openai_auth import (
    AccountUnusableError,
    account_unusable_error_message,
    account_unusable_message,
    detect_account_unusable_response_body,
)
from core.roxy_phone_country import select_phone_country, select_vietnam_country
from core.roxybrowser_client import RoxyBrowserClient

_base_logger = logging.getLogger(__name__)
_CODEX_BROWSER_KIND: ContextVar[str] = ContextVar("codex_browser_kind", default="Roxy")


class PhoneAuthStateResetRequired(RuntimeError):
    """The browser auth state must be restarted before another phone attempt."""


def _codex_prefix() -> str:
    return f"[Codex][{_CODEX_BROWSER_KIND.get()}]"


def _codex_driver_name() -> str:
    return _CODEX_BROWSER_KIND.get()


def _detect_browser_kind(opened=None) -> str:
    try:
        raw = getattr(opened, "raw", None) or {}
        if isinstance(raw, dict) and str(raw.get("driver") or "").lower().startswith("cloak"):
            return "Cloak"
    except Exception:  # noqa: BLE001, S110
        pass
    return "Roxy"


class _CodexLogger:
    """把流程内部统一占位前缀替换成当前真实浏览器类型。"""
    def __init__(self, base):
        self._base = base

    def _msg(self, msg):
        return str(msg).replace("[Codex][Browser]", _codex_prefix())

    def debug(self, msg, *args, **kwargs):
        return self._base.debug(self._msg(msg), *args, **kwargs)

    def info(self, msg, *args, **kwargs):
        return self._base.info(self._msg(msg), *args, **kwargs)

    def warning(self, msg, *args, **kwargs):
        return self._base.warning(self._msg(msg), *args, **kwargs)

    def error(self, msg, *args, **kwargs):
        return self._base.error(self._msg(msg), *args, **kwargs)

    def exception(self, msg, *args, **kwargs):
        return self._base.exception(self._msg(msg), *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._base, name)


logger = _CodexLogger(_base_logger)


def _is_callback_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except Exception:  # noqa: BLE001
        return False
    return (
        parsed.scheme in ("http", "https")
        and parsed.hostname in ("localhost", "127.0.0.1")
        and parsed.port == 1455
        and parsed.path == "/auth/callback"
    )


def _extract_callback_url_from_page(driver) -> str:
    """从当前页面提取 OAuth callback URL。

    浏览器跳转到 http://localhost:1455/auth/callback?... 时，本地没有服务监听会显示
    chrome-error://chromewebdata/。地址栏可能变成 chrome-error，但 Chromium 的
    performance navigation entry 仍保留原始 callback URL，可直接提取后提交 CPA。
    """
    try:
        current = str(driver.current_url or "")
        if _is_callback_url(current):
            return current
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        urls = driver.execute_script(r"""
        const out = [];
        const push = v => { if (v && typeof v === 'string') out.push(v); };
        try { push(location.href); } catch (e) {}
        try { push(document.URL); } catch (e) {}
        try { push(document.documentURI); } catch (e) {}
        try { for (const e of performance.getEntriesByType('navigation')) push(e.name); } catch (e) {}
        try { for (const e of performance.getEntries()) push(e.name); } catch (e) {}
        return [...new Set(out)];
        """) or []
        for url in urls:
            if _is_callback_url(str(url)):
                logger.info("[Codex][Browser] Đã dùng bản ghi hiệu năng của trình duyệt để trích xuất callback URL")
                return str(url)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[Codex][Browser] Không trích xuất được callback URL từ trang：%s", exc)
    return ""


def _extract_callback_url_from_any_window(driver) -> str:
    found = _extract_callback_url_from_page(driver)
    if found:
        return found
    try:
        for handle in list(getattr(driver, "window_handles", []) or []):
            try:
                driver.switch_to.window(handle)
                found = _extract_callback_url_from_page(driver)
                if found:
                    return found
            except Exception as exc:  # noqa: BLE001
                logger.debug("Roxy callback window probe failed: %s: %s", type(exc).__name__, exc)
                continue
    except Exception:  # noqa: BLE001, S110
        pass
    return ""


def _wait_for_callback(driver, timeout: int | None = None) -> str:
    end = time.time() + (timeout or int(_roxy_cfg.ROXY_CODEX_CALLBACK_TIMEOUT))
    last_url = ""
    while time.time() < end:
        try:
            current = str(driver.current_url or "")
            if current != last_url:
                logger.debug("[Codex][Browser] Đã phát hiện URL của trang hiện tại thay đổi")
                last_url = current
            callback = _extract_callback_url_from_any_window(driver)
            if callback:
                return callback
        except Exception as exc:
            if _is_browser_target_closed_error(exc):
                raise RuntimeError(
                    "Codex browser target closed while waiting for callback"
                ) from exc
        time.sleep(0.5)
    raise RuntimeError("等待 Codex callback 超时")


def _is_browser_target_closed_error(exc: BaseException | str) -> bool:
    """识别浏览器 target/context 已关闭，避免把生命周期错误吞成超时。"""
    text = str(exc or "").lower()
    return any(marker in text for marker in (
        "targetclosed",
        "target page",
        "context or browser has been closed",
        "browser has been closed",
        "page.is_closed",
    ))


def _click_if_present(driver, selectors: list[str], timeout: int = 3) -> bool:
    try:
        _click_any(driver, selectors, timeout=timeout)
        return True
    except Exception:  # noqa: BLE001
        return False


def _maybe_click_passwordless_after_email(driver, email: str, timeout: int = 18) -> None:
    """
    Codex OAuth 提交邮箱后也可能跳到 /log-in/password 或 /create-account/password。
    优先点击“使用一次性验证码/one-time code”入口，进入邮箱验证码页。
    """
    end = time.time() + timeout
    last_url = ""
    clicked = False
    while time.time() < end:
        try:
            if _is_email_verification_page(driver):
                if clicked:
                    logger.info("[Codex][Browser] Đã vào trang xác minh email qua tùy chọn mã dùng một lần")
                return
            url = str(driver.current_url or "")
            if url != last_url:
                logger.info("[Codex][Browser] Dò chuyển hướng đến trang mật khẩu/OTP sau khi gửi email")
                last_url = url
            lower = url.lower()
            if any(x in lower for x in ("phone", "workspace", "consent", "authorize", "localhost:1455")):
                return
            if "/password" in lower or "auth.openai.com" in lower:
                result = _click_passwordless_signup_if_present(driver)
                if result.get("ok"):
                    clicked = True
                    logger.info("[Codex][Browser] Đã nhấp tùy chọn mã dùng một lần：email=%s detail=%s", email, result)
                    human_delay("form")
                    continue
        except Exception as exc:  # noqa: BLE001
            logger.debug("[Codex][Browser] Không dò được tùy chọn mã dùng một lần trên trang mật khẩu：%s", str(exc)[:140])
        time.sleep(0.5)
    if clicked:
        logger.info("[Codex][Browser] Đã nhấp tùy chọn mã dùng một lần，chưa thấy trang nhập OTP ngay，tiếp tục thăm dò OTP ở bước sau")


def _wait_for_otp_input(driver, timeout: int = 30) -> None:
    """验证码已收到但 OTP 输入框可能尚未出现（点完一次性验证码后常有中间页/延迟渲染）。

    等待期间若仍停留在登录密码页，则补点一次性验证码入口（最多 2 次、间隔 6s）；
    超时仍未出现时打印页面状态便于定位。
    """
    end = time.time() + timeout
    passwordless_retries = 0
    while time.time() < end:
        if _is_email_verification_page(driver):
            return
        if _is_login_password_page(driver) and passwordless_retries < 2:
            passwordless_retries += 1
            result = _click_passwordless_signup_if_present(driver)
            if result.get("ok"):
                logger.info("[Codex][Browser] Vẫn ở trang mật khẩu đăng nhập，nhấp lại tùy chọn mã dùng một lần：%s", result.get("reason"))
                human_delay("form")
            time.sleep(6)
            continue
        time.sleep(0.8)
    state = _email_otp_page_state(driver)
    logger.warning(
        "[Codex][Browser] OTP input timeout: inputs=%s buttons=%s",
        len(state.get("inputs") or []),
        len(state.get("buttons") or []),
    )
    raise RuntimeError("等待 OTP 输入框超时，页面未出现验证码输入框")


def _account_password_for_email(email: str) -> str:
    try:
        return _codex_proto._account_registration_password(email)
    except Exception:  # noqa: BLE001
        return ""


def _account_totp_code_for_email(email: str) -> str:
    try:
        return _codex_proto._account_totp_code(email)
    except Exception:  # noqa: BLE001
        return ""


def _is_mfa_challenge_page(driver) -> bool:
    try:
        url = str(driver.current_url or "").lower()
        if "/mfa-challenge/" in url or "/mfa-challenge" in url:
            return True
        state = driver.execute_script(r"""
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
        const form = [...document.querySelectorAll('form')].find(f => /\/mfa-challenge/i.test(f.getAttribute('action') || ''));
        const input = form ? [...form.querySelectorAll('input[name="code"], input[autocomplete="one-time-code"], input[maxlength="6"]')].find(visible) : null;
        return {ok: !!(form && input), url: location.href};
        """) or {}
        return bool(state.get("ok"))
    except Exception:  # noqa: BLE001
        return False


def _fill_mfa_challenge_if_present(driver, email: str, timeout: int = 15) -> bool:
    """如果当前进入 MFA challenge 页面，自动填入账号 TOTP 并提交。"""
    code = _account_totp_code_for_email(email)
    if not code:
        return False
    end = time.time() + timeout
    while time.time() < end:
        try:
            if not _is_mfa_challenge_page(driver):
                time.sleep(0.4)
                continue
            result = driver.execute_script(r"""
            const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
              && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
              && !el.disabled && !el.readOnly;
            const form = [...document.querySelectorAll('form')].find(f => /\/mfa-challenge/i.test(f.getAttribute('action') || ''));
            if (!form) return {ok:false, reason:'missing_form'};
            const input = [...form.querySelectorAll('input[name="code"], input[autocomplete="one-time-code"], input[maxlength="6"]')].find(visible);
            if (!input) return {ok:false, reason:'missing_code_input'};
            const button = [...form.querySelectorAll('button[type="submit"], button[data-dd-action-name="Continue"], button')].find(visible);
            if (!button) return {ok:false, reason:'missing_submit'};
            return {ok:true, input, button};
            """) or {}
            if not result.get("ok"):
                time.sleep(0.4)
                continue
            _human_type_text(driver, result.get("input"), code, clear=True)
            human_delay("otp_input")
            _human_click(driver, result.get("button"), label="codex_mfa_submit")
            logger.info("[Codex][Browser] Đã nhập và gửi mã MFA để xác minh：%s", email)
            wait_end = time.time() + 12
            while time.time() < wait_end:
                if not _is_mfa_challenge_page(driver):
                    return True
                time.sleep(0.4)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("[Codex][Browser] MFA challenge xử lý không thành công：%s", str(exc)[:160])
            time.sleep(0.5)
    return False


def _fill_login_password_if_present(driver, email: str, timeout: int = 18) -> str | None:
    """Codex OAuth 若账号有密码，优先在登录密码页输入密码。返回 next_step / email_otp / None。"""
    password = _account_password_for_email(email)
    if not password:
        return None
    from selenium.common.exceptions import WebDriverException

    end = time.time() + timeout
    while time.time() < end:
        if _is_mfa_challenge_page(driver):
            return None
        chosen = False
        if is_login_code_entry(driver):
            if classify_login_state(driver) in {"accepted", "account_chooser", "totp", "totp_invalid"}:
                return None
            if not choose_login_password(driver):
                return "email_otp"
            chosen = True
        elif not _is_login_password_page(driver):
            time.sleep(0.4)
            continue
        trusted_url = str(driver.current_url or "")
        if not is_trusted_login_url(trusted_url):
            raise LoginPasswordChoiceError("Codex password form is not on a trusted login page")
        result = driver.execute_script(r"""
        const first = arguments[0];
        const expectedUrl = typeof first === 'string' ? first : arguments[1];
        const expectedForm = typeof first === 'string' ? null : first;
        const trusted = (location.origin === 'https://auth.openai.com'
          && !/^\/(create-account|signup|u\/signup|reset-password)(\/|$)/.test(location.pathname))
          || (location.origin === 'https://chatgpt.com' && /^\/auth\/login\/?$/.test(location.pathname));
        if (!trusted || location.href !== expectedUrl) return {ok:false};
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
          && !el.matches(':disabled') && !el.readOnly && !el.closest('[inert], [aria-disabled="true" i]');
        const selector = 'input[autocomplete="current-password"],input[type="password"]:not([autocomplete="new-password"]):not([autocomplete="one-time-code"])';
        const inputs = [...document.querySelectorAll(selector)].filter(el => visible(el)
          && el.form && (!expectedForm || el.form === expectedForm));
        if (inputs.length !== 1) return {ok:false};
        const input = inputs[0];
        const form = input.form;
        if (expectedForm && form !== expectedForm) return {ok:false};
        const buttons = [...form.querySelectorAll('button[type="submit"],button:not([type]),input[type="submit"]')]
          .filter(el => el.form === form && el.type === 'submit' && visible(el)
            && !el.matches(':disabled') && String(el.getAttribute('aria-disabled') || '').toLowerCase() !== 'true');
        if (buttons.length !== 1) return {ok:true, input, form, button:null};
        buttons[0].scrollIntoView({block:'center'});
        return {ok:true, input, form, button:buttons[0]};
        """, trusted_url) or {}
        if not result.get("ok"):
            if chosen:
                raise LoginPasswordChoiceError("Codex password form is unavailable after changing login method")
            time.sleep(0.5)
            continue
        field, form = result.get("input"), result.get("form")
        if field is None or form is None:
            if chosen:
                raise LoginPasswordChoiceError("Codex password form is unavailable after changing login method")
            time.sleep(0.5)
            continue
        try:
            if str(driver.current_url or "") != trusted_url or not is_trusted_login_url(trusted_url):
                raise LoginPasswordChoiceError("Codex password form left its trusted login page")
            _human_type_text(driver, field, password, clear=True)
            human_delay("form", minimum=2.0, maximum=3.6)
        except LoginPasswordChoiceError:
            raise
        except (RuntimeError, WebDriverException):
            raise RuntimeError("Codex password submission failed") from None

        submit_deadline = time.monotonic() + min(max(0.0, float(timeout)), 8.0)
        button = None
        while time.monotonic() < submit_deadline:
            if str(driver.current_url or "") != trusted_url or not is_trusted_login_url(trusted_url):
                raise LoginPasswordChoiceError("Codex password form left its trusted login page")
            try:
                refreshed = driver.execute_script(r"""
                const form = arguments[0];
                const expectedUrl = arguments[1];
                const trusted = (location.origin === 'https://auth.openai.com'
                  && !/^\/(create-account|signup|u\/signup|reset-password)(\/|$)/.test(location.pathname))
                  || (location.origin === 'https://chatgpt.com' && /^\/auth\/login\/?$/.test(location.pathname));
                if (!trusted || location.href !== expectedUrl || !form || !form.isConnected) return {ok:false};
                const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                  && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
                  && !el.matches(':disabled') && !el.readOnly && !el.closest('[inert], [aria-disabled="true" i]');
                const input = [...document.querySelectorAll('input[autocomplete="current-password"],input[type="password"]:not([autocomplete="new-password"]):not([autocomplete="one-time-code"])')]
                  .find(el => visible(el) && el.form === form);
                const buttons = [...form.querySelectorAll('button[type="submit"],button:not([type]),input[type="submit"]')]
                  .filter(el => el.form === form && el.type === 'submit' && visible(el)
                    && !el.matches(':disabled') && String(el.getAttribute('aria-disabled') || '').toLowerCase() !== 'true');
                if (!input || buttons.length !== 1) return {ok:false};
                buttons[0].scrollIntoView({block:'center'});
                return {ok:true, input, button:buttons[0]};
                """, form, trusted_url) or {}
                if (
                    refreshed.get("ok")
                    and refreshed.get("input") is not None
                    and refreshed.get("button") is not None
                ):
                    button = refreshed["button"]
                    break
            except Exception as exc:  # noqa: BLE001 - form errors can expose sensitive field state.
                logger.debug("[Codex][Browser] Không dò lại được biểu mẫu mật khẩu：%s", type(exc).__name__)
            time.sleep(0.25)
        if button is None:
            raise LoginPasswordChoiceError("Codex password form has no enabled submit control")
        try:
            if str(driver.current_url or "") != trusted_url or not is_trusted_login_url(trusted_url):
                raise LoginPasswordChoiceError("Codex password form left its trusted login page")
            _human_click(driver, button, label="codex_password_submit")
        except LoginPasswordChoiceError:
            raise
        except (RuntimeError, WebDriverException):
            raise RuntimeError("Codex password submission failed") from None
        logger.info("[Codex][Browser] Đã gửi mật khẩu đăng nhập")
        wait_end = time.time() + 12
        while time.time() < wait_end:
            if _is_mfa_challenge_page(driver):
                if not _fill_mfa_challenge_if_present(driver, email, timeout=15):
                    raise RuntimeError("Codex login requires an authenticator code")
                return "next_step"
            if has_login_password_form(driver) or _is_login_password_page(driver):
                time.sleep(0.5)
                continue
            if is_login_code_entry(driver):
                return "email_otp"
            if not chosen or classify_login_state(driver) == "accepted":
                return "next_step"
            # Liveness returns to the ChatGPT home page before reading the session.
            if str(driver.current_url or "").split("?", 1)[0] == "https://chatgpt.com/":
                return "next_step"
            time.sleep(0.5)
        raise RuntimeError("Codex login did not advance after password submission")
    return None


def _prepare_legacy_login(driver, email: str, timeout: int) -> bool:
    """Handle initial sign-in and return whether the on-page email code is needed."""
    current_url = str(getattr(driver, "current_url", "") or "")
    callback_url = _extract_callback_url_from_page(driver)
    if callback_url and _is_callback_url(callback_url):
        return False
    if not is_trusted_login_url(current_url):
        raise RuntimeError("Codex login is not on a trusted page")
    state = classify_login_state(driver)
    if state.startswith("deactivated:"):
        error_code = state.split(":", 1)[1]
        raise AccountUnusableError(account_unusable_error_message(error_code), error_code=error_code)
    if state in {"accepted", "account_chooser"}:
        return False
    if state == "untrusted":
        raise RuntimeError("Codex login is not on a trusted page")
    if not (is_login_code_entry(driver) or _is_login_password_page(driver) or _is_mfa_challenge_page(driver)):
        try:
            _type_email_address(driver, email, timeout=12)
        except RuntimeError:
            if classify_login_state(driver) in {"accepted", "account_chooser"}:
                return False
            if not is_login_code_entry(driver):
                raise RuntimeError("Codex login email input not found") from None
        else:
            human_delay("form")
            _submit_email_step(driver)
            logger.info("[Codex][Browser] Đã gửi địa chỉ email")

    pw_result = _fill_login_password_if_present(driver, email, timeout=timeout)
    if pw_result == "next_step":
        return False
    if _is_mfa_challenge_page(driver) or classify_login_state(driver) in {"totp", "totp_invalid"}:
        if not _fill_mfa_challenge_if_present(driver, email, timeout=15):
            raise RuntimeError("Codex login requires an authenticator code")
        return False
    if pw_result != "email_otp" and not is_login_code_entry(driver):
        _maybe_click_passwordless_after_email(driver, email, timeout=timeout)
    if classify_login_state(driver) in {"accepted", "account_chooser"}:
        return False
    if not is_login_code_entry(driver):
        raise RuntimeError("Codex login email code page not found")
    return True


def _fill_email_and_otp(driver, email: str, otp_provider, auth_url: str) -> None:
    otp_after_ts = time.time()
    logger.info("[Codex][Browser] Mở URL cấp quyền")
    driver.get(auth_url)
    human_delay("navigate")
    _maybe_accept(driver)
    if not _prepare_legacy_login(driver, email, timeout=18):
        return
    if otp_provider is None:
        raise RuntimeError("Codex login requires an email OTP provider")

    used_codes: set[str] = set()
    max_otp_attempts = 3

    def _restart_email_otp_flow(reason: str) -> bool:
        """Reopen the existing authorization flow rather than clicking resend."""
        nonlocal otp_after_ts
        logger.info("[Codex][Browser] Yêu cầu gửi lại mã email OTP：%s", reason)
        otp_after_ts = time.time()
        driver.get(auth_url)
        human_delay("navigate")
        _maybe_accept(driver)
        needs_email_otp = _prepare_legacy_login(driver, email, timeout=12)
        if needs_email_otp:
            human_delay("api")
        return needs_email_otp

    for otp_attempt in range(1, max_otp_attempts + 1):
        logger.info("[Codex][Browser] Đang chờ email chứa mã OTP：%s（lần thử %s/%s hiện tại）", email, otp_attempt, max_otp_attempts)
        try:
            code = _wait_for_fresh_email_otp(
                otp_provider,
                email,
                after_ts=otp_after_ts,
                used_codes=used_codes,
                timeout=90,
            )
        except Exception as exc:
            if otp_attempt >= max_otp_attempts:
                raise
            logger.warning(
                "[Codex][Browser] Vẫn chưa nhận được email chứa mã OTP，nhấp “Gửi lại email” rồi tiếp tục chờ（lượt tiếp theo %s/%s）：%s: %s",
                otp_attempt + 1,
                max_otp_attempts,
                type(exc).__name__,
                str(exc)[:180],
            )
            if not _restart_email_otp_flow("等待验证码超时，避免点击 resend 导致 500"):
                return
            continue
        used_codes.add(str(code))
        logger.info("[Codex][Browser] Đã nhận mã OTP qua email")
        _wait_for_otp_input(driver, timeout=30)
        _clear_otp_inputs(driver)
        _type_otp(driver, code)
        logger.info("[Codex][Browser] Đã nhập mã xác minh email OTP")
        human_delay("otp_input")
        _install_email_otp_validate_hook(driver)
        clicked = _click_if_present(driver, [
            "button[type='submit']",
            "//button[contains(., 'Continue')]",
            "//button[contains(., '继续')]",
            "//button[contains(., 'Verify')]",
            "//button[contains(., '验证')]",
        ], timeout=8)
        if clicked:
            logger.info("[Codex][Browser] Đã gửi mã email OTP，đang chờ trang cấp quyền/trang số điện thoại")
        else:
            logger.info("[Codex][Browser] Không tìm thấy nút gửi riêng，tiếp tục chờ trạng thái trang")

        outcome = _wait_after_email_otp_submit(driver, timeout=45)
        logger.info("[Codex][Browser] Trạng thái sau khi gửi mã OTP qua email：%s", outcome)
        if _is_mfa_challenge_page(driver):
            _fill_mfa_challenge_if_present(driver, email, timeout=15)
            return
        if outcome == "accepted":
            return
        if str(outcome).startswith("deactivated:"):
            error_code = str(outcome).split(":", 1)[1] or "account_deactivated"
            raise AccountUnusableError(account_unusable_error_message(error_code), error_code=error_code)

        if otp_attempt >= max_otp_attempts:
            raise RuntimeError("Codex 邮箱验证码连续错误/过期，已达到最大重试次数")

        logger.warning(
            "[Codex][Browser] Mã xác minh email sai/hết hạn hoặc trang chưa chuyển hướng，chuẩn bị gửi lại và lấy mã mới nhất（%s/%s）",
            otp_attempt + 1,
            max_otp_attempts,
        )
        if not _restart_email_otp_flow("验证码错误/过期或页面未跳转，避免点击 resend 导致 500"):
            return



def _wait_for_fresh_email_otp(otp_provider, email: str, after_ts: float, used_codes: set[str] | None = None, timeout: int = 90) -> str:
    """获取一个未提交过的邮箱 OTP。

    通用 API 邮箱的取码接口有时会先返回缓存旧码；验证码错误后重发时，
    这里会拒绝复用已失败的 code，持续轮询直到出现新 code 或超时。
    """
    used_codes = {str(x) for x in (used_codes or set()) if x}
    end = time.time() + timeout
    last_code = ""
    while True:
        code = str(otp_provider(email, after_ts=after_ts) or "").strip()
        if code and code not in used_codes:
            return code
        last_code = code or last_code
        remaining = int(end - time.time())
        if remaining <= 0:
            raise RuntimeError("Timed out waiting for a fresh email verification code")
        logger.warning(
            "[Codex][Browser] API lấy mã email vẫn trả về mã đã dùng，tiếp tục chờ mã mới nhất（còn lại %ss）",
            remaining,
        )
        time.sleep(min(5, max(1, remaining)))


def _install_email_otp_validate_hook(driver) -> None:
    """
    在页面内 hook fetch/XHR，捕获 email-otp/validate 的接口响应体。

    指纹浏览器不能像纯协议模式一样直接拿 requests.Response，因此在提交邮箱 OTP 前
    注入此 hook，后续只读取接口 JSON error.code，不靠页面文字判断废号。
    """
    script = r"""
    (() => {
      window.__codexEmailOtpValidateResponses = [];
      if (window.__codexEmailOtpValidateHooked) return true;
      window.__codexEmailOtpValidateHooked = true;
      const hit = (url) => String(url || '').includes('/api/accounts/email-otp/validate');
      const save = (url, status, body) => {
        try {
          if (!hit(url)) return;
          window.__codexEmailOtpValidateResponses.push({
            url: String(url || ''),
            status: Number(status || 0),
            body: String(body || '').slice(0, 2000),
            ts: Date.now(),
          });
        } catch (e) {}
      };
      const origFetch = window.fetch;
      if (origFetch) {
        window.fetch = async function(input, init) {
          const resp = await origFetch.apply(this, arguments);
          try {
            const url = (typeof input === 'string') ? input : (input && input.url);
            if (hit(url)) {
              resp.clone().text().then(t => save(url, resp.status, t)).catch(() => {});
            }
          } catch (e) {}
          return resp;
        };
      }
      const origOpen = XMLHttpRequest.prototype.open;
      const origSend = XMLHttpRequest.prototype.send;
      XMLHttpRequest.prototype.open = function(method, url) {
        this.__codexOtpValidateUrl = url;
        return origOpen.apply(this, arguments);
      };
      XMLHttpRequest.prototype.send = function() {
        try {
          this.addEventListener('loadend', function() {
            try {
              if (hit(this.__codexOtpValidateUrl)) save(this.__codexOtpValidateUrl, this.status, this.responseText);
            } catch (e) {}
          });
        } catch (e) {}
        return origSend.apply(this, arguments);
      };
      return true;
    })();
    """
    try:
        driver.execute_script(script)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[Codex][Browser] Lỗi khi gắn vào email-otp/validate trình xử lý phản hồi dạng hook đã định：%s", exc)


def _read_email_otp_validate_dead_code(driver) -> str:
    try:
        rows = driver.execute_script("return window.__codexEmailOtpValidateResponses || [];") or []
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(rows, list):
        return ""
    for row in reversed(rows):
        if not isinstance(row, dict):
            continue
        code = detect_account_unusable_response_body(str(row.get("body") or ""))
        if code:
            logger.warning(
                "[Codex][Browser] email-otp/validate phản hồi: OpenAI đã khóa tài khoản code=%s status=%s",
                code,
                row.get("status"),
            )
            return code
    return ""


# Shared page actions own OTP page detection and post-submit polling.



def _phone_page_state(driver) -> dict:
    try:
        return driver.execute_script(r"""
        const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
        const radios = [...document.querySelectorAll('input[type=radio]')].filter(visible).map(el => ({
          name: el.name || '', checked: !!el.checked, id: el.id || '',
          channel: /whatsapp/i.test(el.value || '') ? 'whatsapp' : (/^(sms|text|text_message|text-message)$/i.test(el.value || '') ? 'sms' : 'other')
        }));
        const inputs = [...document.querySelectorAll('input,select,textarea')].filter(visible).map(el => ({
          tag: el.tagName, type: el.getAttribute('type') || '', name: el.getAttribute('name') || '',
          id: el.id || '', autocomplete: el.getAttribute('autocomplete') || '', placeholder: el.getAttribute('placeholder') || '',
          ariaInvalid: el.getAttribute('aria-invalid') || ''
        }));
        const forms = [...document.querySelectorAll('form')].map(f => ({action: f.getAttribute('action') || ''}));
        const bodyText = (document.body?.innerText || '').slice(0, 1200);
        return {url: location.href.split('?')[0], radios, inputs, forms, bodyText};
        """) or {}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}", "url": getattr(driver, 'current_url', '')}


def _select_sms_channel_or_raise(driver) -> None:
    state = _phone_page_state(driver)
    radios = state.get('radios') or []
    # 如果存在 WhatsApp 且没有 SMS/text 可选，当前接码平台无法读取 WhatsApp，直接换号。
    has_whatsapp = any('whatsapp' in str(r.get('value','')).lower().replace(' ', '') for r in radios)
    has_sms = any(str(r.get('value','')).lower() in ('sms', 'text', 'text_message', 'text-message') for r in radios)
    if has_whatsapp and not has_sms:
        raise RuntimeError("WhatsApp-only phone verification is unsupported")
    # 选择 SMS/text radio。无 radio 时可能默认 SMS。
    selected = driver.execute_script(r"""
    const radios = [...document.querySelectorAll('input[type=radio]')];
    const sms = radios.find(el => /^(sms|text|text_message|text-message)$/i.test(el.value || ''));
    if (!sms) return false;
    sms.click();
    sms.dispatchEvent(new Event('input', {bubbles:true}));
    sms.dispatchEvent(new Event('change', {bubbles:true}));
    return true;
    """)
    if selected:
        logger.info("[Codex][Browser] Đã chọn kênh tin nhắn SMS thành công")


def _is_phone_code_state(state: dict) -> bool:
    url = str(state.get('url') or '').lower()
    if 'email-verification' in url:
        # 邮箱 OTP 页面也会出现 autocomplete=one-time-code，不能误判成手机验证码页。
        return False
    if 'phone-verification' in url:
        return True
    forms = state.get('forms') or []
    form_actions = ' '.join(str(f.get('action') or '') for f in forms).lower()
    if 'phone-verification' in form_actions:
        return True
    inputs = state.get('inputs') or []
    attrs = ' '.join(' '.join(str(i.get(k) or '') for k in ('type','name','id','autocomplete','placeholder')) for i in inputs).lower()
    body = str(state.get('bodyText') or '').lower()
    has_code_input = 'one-time-code' in attrs or 'otp' in attrs or 'code' in attrs
    phone_hint = (
        'phone' in url or 'phone' in form_actions
        or 'check your phone' in body
        or 'verification code we just sent' in body
        or 'enter the verification code' in body and ('text message' in body or 'phone' in body)
        or 'resend text message' in body
        or 'sent to +' in body
    )
    return bool(phone_hint and has_code_input)


def _is_phone_code_page(driver) -> bool:
    return _is_phone_code_state(_phone_page_state(driver))


def _is_add_phone_page(driver) -> bool:
    state = _phone_page_state(driver)
    url = str(state.get('url') or '').lower()
    inputs = state.get('inputs') or []
    attrs = ' '.join(' '.join(str(i.get(k) or '') for k in ('type','name','id','autocomplete')) for i in inputs).lower()
    return 'add-phone' in url or 'type tel' in attrs or 'phone' in attrs or 'tel' in attrs


_PHONE_INPUT_SELECTORS = [
    "input[type='tel']",
    "input[name='phone']",
    "input[name='phone_number']",
    "input[autocomplete='tel']",
    "input[id*='phone']",
    "input[placeholder*='Phone']",
    "input[placeholder*='phone']",
]


def _has_strict_add_phone_form(driver) -> bool:
    try:
        return bool(driver.execute_script(r"""
        const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
        const form = document.querySelector('form[action*="/add-phone" i]')
          || [...document.querySelectorAll('form')].find(f => /add-phone/i.test(f.getAttribute('action') || ''));
        if (!form) return false;
        return !![...form.querySelectorAll('input[type="tel"], input[name="__reservedForPhoneNumberInput_tel"], input[autocomplete="tel"], input[name="phone"], input[name="phone_number"]')].find(visible);
        """))
    except Exception:  # noqa: BLE001
        return False


def _auth_origin(driver) -> str:
    try:
        parsed = urlparse(str(driver.current_url or ""))
        if parsed.scheme and parsed.netloc and parsed.hostname and parsed.hostname.endswith("openai.com"):
            return f"{parsed.scheme}://{parsed.netloc}"
    except Exception:  # noqa: BLE001, S110
        pass
    return "https://auth.openai.com"


def _history_back_to_add_phone_input(driver, *, reason: str = ""):
    """Return from phone-verification through browser history when possible."""
    current = str(getattr(driver, "current_url", "") or "").lower()
    is_phone_code = "phone-verification" in current
    if not is_phone_code:
        try:
            is_phone_code = _is_phone_code_page(driver)
        except Exception:  # noqa: BLE001
            is_phone_code = False
    if not is_phone_code:
        return None
    try:
        logger.info(
            "[Codex][Browser] Vẫn đang ở phone-verification，ưu tiên dùng history back để quay về add-phone：reason=%s",
            reason or "retry",
        )
        driver.back()
        human_delay("navigate")
        return _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=8)
    except Exception as exc:  # noqa: BLE001
        logger.info(
            "[Codex][Browser] history back không quay về trang nhập số điện thoại，tiếp tục thử tải lại/mở lại：%s",
            str(exc)[:180],
        )
        return None


def _ensure_add_phone_input(driver, *, reason: str = ""):
    """确保当前页面回到 add-phone，并返回手机号输入框。

    换号时如果还停留在 phone-verification/OTP 页，必须先回到手机号页，
    再把新号码重新写入页面并重新提交。
    """
    if _has_strict_add_phone_form(driver):
        return _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=2)

    current = str(getattr(driver, "current_url", "") or "")
    history_input = _history_back_to_add_phone_input(driver, reason=reason)
    if history_input is not None:
        return history_input
    if "email-verification" in current.lower():
        logger.info("[Codex][Browser] Vẫn đang ở email-verification，chờ luồng cấp quyền tự chuyển hướng，để tránh invalid_auth_step")
        _wait_after_email_otp_submit(driver, timeout=45)
        if _has_strict_add_phone_form(driver):
            return _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=2)
        current = str(getattr(driver, "current_url", "") or "")

    target = _auth_origin(driver).rstrip("/") + "/add-phone"
    logger.info(
        "[Codex][Browser] Hiện không ở trang nhập số điện thoại，chuẩn bị mở lại add-phone rồi đổi số：reason=%s url=%s target=%s",
        reason or "retry", current, target,
    )
    try:
        driver.get(target)
        human_delay("navigate")
        return _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=10)
    except Exception as first_exc:  # noqa: BLE001
        # 某些流程不允许直接打开 /add-phone，尝试浏览器返回到上一页。
        logger.info("[Codex][Browser] Mở trực tiếp add-phone không thấy ô nhập，thử history back：%s", str(first_exc)[:160])
        try:
            driver.back()
            human_delay("navigate")
            return _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=8)
        except Exception as back_exc:  # noqa: BLE001
            raise RuntimeError(
                f"Unable to return to phone input page: "
                f"direct={type(first_exc).__name__}; back={type(back_exc).__name__}"
            ) from back_exc


def _set_phone_value(driver, phone: str, *, timeout: int = 10) -> dict:
    """按 FlowPilot 第 9 步逻辑填写 add-phone 表单。

    要点：
    - 所有元素 scoped 到 form[action*="/add-phone"]；
    - 可见 tel 输入框写入“页面期望显示的号码”；
    - 如果页面存在隐藏 input[name="phoneNumber"]，同步写入完整 E.164 号码；
    - 触发 input/change 并 blur，让 React/React-Aria 完成校验。
    """
    if not _has_strict_add_phone_form(driver):
        raise RuntimeError("Current page is not a phone number form")
    result = driver.execute_script(r"""
    const rawPhone = String(arguments[0] || '').trim();
    const e164 = rawPhone.startsWith('+') ? rawPhone : ('+' + rawPhone.replace(/\D+/g, ''));
    const digits = e164.replace(/\D+/g, '');
    const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
    const form = document.querySelector('form[action*="/add-phone" i]')
      || [...document.querySelectorAll('form')].find(f => /add-phone/i.test(f.getAttribute('action') || ''));
    if (!form) {
      return {ok:false, error:'missing_add_phone_form', url: location.href};
    }
    const phoneInput = [...form.querySelectorAll('input[type="tel"], input[name="__reservedForPhoneNumberInput_tel"], input[autocomplete="tel"], input[name="phone"], input[name="phone_number"]')]
      .find(visible);
    if (!phoneInput) {
      return {ok:false, error:'missing_phone_input', url: location.href};
    }

    const hiddenPhoneNumberInput = form.querySelector('input[name="phoneNumber"]');
    const select = form.querySelector('select');
    const phoneRect = phoneInput.getBoundingClientRect();
    const countryControls = [...form.querySelectorAll('button[aria-haspopup="listbox"], [role="combobox"]')]
      .filter(el => visible(el) && el !== phoneInput)
      .sort((a, b) => Math.abs(a.getBoundingClientRect().top - phoneRect.top) - Math.abs(b.getBoundingClientRect().top - phoneRect.top));
    let dialCode = '';
    let selectedText = '';
    let selectedChanged = false;
    const optionDialCode = (opt) => {
      const text = String(opt?.textContent || opt?.label || opt?.value || '').replace(/\s+/g, ' ').trim();
      const m = text.match(/\+(\d{1,4})\b/);
      return m ? m[1] : '';
    };
    if (select) {
      // 参考 FlowPilot ensureCountrySelected：按号码前缀选择对应国家/区号，避免默认国家与号码不一致。
      const options = [...select.options];
      const matched = options
        .map(opt => ({opt, code: optionDialCode(opt)}))
        .filter(x => x.code && digits.startsWith(x.code))
        .sort((a, b) => b.code.length - a.code.length)[0];
      if (matched && select.value !== matched.opt.value) {
        select.value = matched.opt.value;
        select.dispatchEvent(new Event('input', {bubbles:true}));
        select.dispatchEvent(new Event('change', {bubbles:true}));
        selectedChanged = true;
      }
      if (select.selectedIndex >= 0 && select.options[select.selectedIndex]) {
        const opt = select.options[select.selectedIndex];
        selectedText = String(opt.textContent || opt.label || opt.value || '').replace(/\s+/g, ' ').trim();
        dialCode = optionDialCode(opt);
      }
    }
    if (!dialCode) {
      const control = countryControls.find(el => optionDialCode(el));
      if (control) {
        selectedText = String(control.innerText || control.textContent || '').replace(/\s+/g, ' ').trim();
        dialCode = optionDialCode(control);
      }
    }

    // FlowPilot：可见框一般填 national number；隐藏 phoneNumber 填完整 E.164。
    // 若无法判断页面区号，则可见框填完整 +E164，避免丢国家码。
    let visibleValue = e164;
    if (dialCode && digits.startsWith(dialCode) && digits.length > dialCode.length + 3) {
      visibleValue = digits.slice(dialCode.length);
      if (!visibleValue) visibleValue = e164;
    }

    const setNativeValue = (el, value) => {
      const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
      el.focus();
      if (setter) setter.call(el, ''); else el.value = '';
      el.dispatchEvent(new Event('input', {bubbles:true}));
      el.dispatchEvent(new Event('change', {bubbles:true}));
      if (setter) setter.call(el, value); else el.value = value;
      el.dispatchEvent(new Event('input', {bubbles:true}));
      el.dispatchEvent(new Event('change', {bubbles:true}));
    };

    phoneInput.scrollIntoView({block:'center'});
    setNativeValue(phoneInput, visibleValue);
    if (hiddenPhoneNumberInput) {
      hiddenPhoneNumberInput.value = e164;
      hiddenPhoneNumberInput.dispatchEvent(new Event('input', {bubbles:true}));
      hiddenPhoneNumberInput.dispatchEvent(new Event('change', {bubbles:true}));
    }
    phoneInput.blur();
    document.body?.focus?.();
    return {
      ok: true,
      e164,
      visibleValue,
      actualVisible: phoneInput.value || '',
      hiddenValue: hiddenPhoneNumberInput ? (hiddenPhoneNumberInput.value || '') : '',
      dialCode,
      selectedText,
      selectedChanged,
      inputName: phoneInput.getAttribute('name') || '',
      inputId: phoneInput.id || '',
      url: location.href,
    };
    """, phone)
    if not result or not result.get("ok"):
        raise RuntimeError(f"手机号写入失败 result={result} state={_phone_page_state(driver)}")
    actual = str(result.get("actualVisible") or "").strip()
    visible_value = str(result.get("visibleValue") or "").strip()
    hidden_value = str(result.get("hiddenValue") or "").strip()
    e164 = str(result.get("e164") or "").strip()
    # OpenAI/React-Aria 电话框会自动格式化，例如 +84925154291 -> +84 925 154 291。
    # 不能按界面字符串精确比较，只比较数字归一化后的值。
    actual_digits = ''.join(ch for ch in actual if ch.isdigit())
    visible_digits = ''.join(ch for ch in visible_value if ch.isdigit())
    e164_digits = ''.join(ch for ch in e164 if ch.isdigit())
    hidden_digits = ''.join(ch for ch in hidden_value if ch.isdigit())
    expected_visible_ok = bool(actual_digits) and (actual_digits == visible_digits or actual_digits == e164_digits)
    if not expected_visible_ok:
        raise RuntimeError(f"手机号可见输入框校验失败 expected_digits={visible_digits or e164_digits} actual={actual} result={result} state={_phone_page_state(driver)}")
    if hidden_value and hidden_digits != e164_digits:
        raise RuntimeError(f"手机号隐藏字段校验失败 expected={e164} actual={hidden_value} result={result} state={_phone_page_state(driver)}")
    return result


def _blur_active_input_and_wait(driver, *, label: str = "输入完成") -> None:
    """输入手机号后移开焦点，并给前端校验/格式化留处理时间。"""
    try:
        driver.execute_script(r"""
        const active = document.activeElement;
        if (active && typeof active.blur === 'function') active.blur();
        document.body?.focus?.();
        document.dispatchEvent(new Event('change', {bubbles:true}));
        """)
    except Exception:  # noqa: BLE001, S110
        pass
    seconds = random.uniform(1.8, 3.2)
    logger.info("[Codex][Browser] %s，đã bỏ tiêu điểm，chờ trang xử lý trong %.1f giây", label, seconds)
    time.sleep(seconds)


def _verify_add_phone_value_before_submit(driver, expected_e164: str) -> dict:
    result = driver.execute_script(r"""
    const expected = String(arguments[0] || '').trim();
    const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
    const form = document.querySelector('form[action*="/add-phone" i]')
      || [...document.querySelectorAll('form')].find(f => /add-phone/i.test(f.getAttribute('action') || ''));
    if (!form) return {ok:false, error:'missing_add_phone_form', url: location.href};
    const input = [...form.querySelectorAll('input[type="tel"], input[name="__reservedForPhoneNumberInput_tel"], input[autocomplete="tel"], input[name="phone"], input[name="phone_number"]')].find(visible);
    if (!input) return {ok:false, error:'missing_phone_input', url: location.href};
    const hidden = form.querySelector('input[name="phoneNumber"]');
    const phoneRect = input.getBoundingClientRect();
    const countryControls = [...form.querySelectorAll('button[aria-haspopup="listbox"], [role="combobox"]')]
      .filter(el => visible(el) && el !== input)
      .sort((a, b) => Math.abs(a.getBoundingClientRect().top - phoneRect.top) - Math.abs(b.getBoundingClientRect().top - phoneRect.top));
    const visibleValue = String(input?.value || '').trim();
    const hiddenValue = String(hidden?.value || '').trim();
    const digits = value => String(value || '').replace(/\D+/g, '');
    const visibleDigits = digits(visibleValue);
    const hiddenDigits = digits(hiddenValue);
    const expectedDigits = digits(expected);
    const optionDialCode = (el) => {
      const text = String(el?.innerText || el?.textContent || el?.value || '').replace(/\s+/g, ' ').trim();
      const match = text.match(/\+(\d{1,4})\b/);
      return match ? match[1] : '';
    };
    const selectedDialCode = optionDialCode(countryControls.find(el => optionDialCode(el)));
    const expectedNationalDigits = selectedDialCode && expectedDigits.startsWith(selectedDialCode)
      ? expectedDigits.slice(selectedDialCode.length)
      : expectedDigits;
    // 可见输入框可能只接受 national number，也可能接受完整 E.164；隐藏字段若存在必须是完整 E.164。
    const visibleMatches = visibleDigits === expectedDigits || visibleDigits === expectedNationalDigits;
    const ok = !!visibleDigits && visibleMatches && (!hidden || hiddenDigits === expectedDigits);
    return {ok, visibleValue, hiddenValue, expected, visibleDigits, hiddenDigits, expectedDigits, expectedNationalDigits, selectedDialCode, url: location.href};
    """, expected_e164)
    if not result or not result.get("ok"):
        raise RuntimeError("Phone verification code was rejected")
    return result


def _wait_page_settle_after_submit() -> None:
    """点击提交后先等待页面处理，再检查发送状态。"""
    seconds = random.uniform(2.0, 4.0)
    logger.info("[Codex][Browser] Đã nhấp nút gửi，chờ trang gửi/chuyển hướng trong %.1f giây rồi kiểm tra trạng thái", seconds)
    time.sleep(seconds)


def _refresh_add_phone_for_retry(driver, *, reason: str = "") -> None:
    """发送失败/换号前刷新手机号页，避免旧错误状态和旧号码残留。"""
    try:
        logger.info("[Codex][Browser] Gửi không thành công/chuẩn bị đổi số，tải lại trang số điện thoại：%s", reason or "retry")
        if _history_back_to_add_phone_input(driver, reason=reason) is not None:
            return
        driver.refresh()
        human_delay("navigate")
        try:
            _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=8)
            return
        except Exception:  # noqa: BLE001, S110
            pass
        # 如果刷新后仍不在输入页，强制回 add-phone。
        target = _auth_origin(driver).rstrip("/") + "/add-phone"
        logger.info("[Codex][Browser] Không thấy ô nhập số điện thoại sau khi tải lại，mở lại trang：%s", target)
        driver.get(target)
        human_delay("navigate")
        _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=8)
    except Exception as exc:
        error_text = str(exc).lower()
        try:
            current_url = str(getattr(driver, "current_url", "") or "").lower()
        except Exception:  # noqa: BLE001
            current_url = ""
        if "net::err_" in error_text or current_url.startswith("chrome-error://"):
            raise PhoneAuthStateResetRequired(
                "phone_auth_state_reset_required: 手机号重试导航失败，浏览器已进入错误页；"
                "必须重新开启完整 OAuth 授权"
            ) from exc
        logger.info("[Codex][Browser] Không tải lại được trang số điện thoại，lượt sau sẽ thử quay về add-phone：%s", str(exc)[:180])


def _click_add_phone_continue_button(driver, *, timeout: int = 10) -> dict:
    """点击 add-phone 表单里的 Continue/続行 按钮。

    参考 FlowPilot 的 getAddPhoneSubmitButton + simulateClick：优先在 add-phone form 内找
    enabled submit，点击失败时用 form.requestSubmit(button) 兜底。
    """
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            btn = driver.execute_script(r"""
            const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
            const enabled = el => {
              if (!el) return false;
              if (el.disabled) return false;
              if (String(el.getAttribute('aria-disabled') || '').toLowerCase() === 'true') return false;
              return true;
            };
            const form = document.querySelector('form[action*="/add-phone" i]')
              || [...document.querySelectorAll('form')].find(f => /add-phone/i.test(f.getAttribute('action') || ''));
            if (!form) return null;
            const buttons = [...form.querySelectorAll('button[type="submit"], input[type="submit"]')];
            return buttons.find(b => visible(b) && enabled(b) && (b.getAttribute('data-dd-action-name') || '').toLowerCase() === 'continue')
              || buttons.find(b => visible(b) && enabled(b))
              || buttons.find(b => visible(b))
              || null;
            """)
            if btn:
                driver.execute_script("arguments[0].scrollIntoView({block:'center'});", btn)
                time.sleep(random.uniform(0.3, 0.8))
                try:
                    text = str(getattr(btn, 'text', '') or btn.get_attribute('value') or btn.get_attribute('data-dd-action-name') or '').strip()
                except Exception:  # noqa: BLE001
                    text = ''
                try:
                    btn.click()
                    _wait_page_settle_after_submit()
                    return {"ok": True, "method": "click", "text": text}
                except Exception as click_exc:  # noqa: BLE001
                    last = click_exc
                    submitted = driver.execute_script(r"""
                    const btn = arguments[0];
                    const form = btn?.form || btn?.closest?.('form');
                    if (form && typeof form.requestSubmit === 'function') {
                      form.requestSubmit(btn);
                      return true;
                    }
                    if (btn && typeof btn.click === 'function') {
                      btn.click();
                      return true;
                    }
                    return false;
                    """, btn)
                    if submitted:
                        _wait_page_settle_after_submit()
                        return {"ok": True, "method": "requestSubmit", "text": text, "click_error": str(click_exc)[:160]}
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.25)
    raise RuntimeError(f"submit_missing: add-phone Continue/続行 submit button not found last={last} state={_phone_page_state(driver)}")


def _force_submit_add_phone_form(driver) -> dict:
    """add-phone 页面点击按钮没生效时，直接 requestSubmit 当前 form。"""
    try:
        return driver.execute_script(r"""
        const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
        const form = document.querySelector('form[action*="/add-phone" i]')
          || [...document.querySelectorAll('form')].find(f => /add-phone/i.test(f.getAttribute('action') || ''));
        if (!form) return {ok:false, reason:'missing_form', url: location.href};
        const btn = [...form.querySelectorAll('button[type="submit"],input[type="submit"]')]
          .find(el => visible(el) && !el.disabled && String(el.getAttribute('aria-disabled') || '').toLowerCase() !== 'true')
          || form.querySelector('button[type="submit"],input[type="submit"]');
        if (btn) btn.scrollIntoView({block:'center'});
        if (typeof form.requestSubmit === 'function') form.requestSubmit(btn || undefined);
        else if (btn && typeof btn.click === 'function') btn.click();
        else form.submit();
        return {ok:true, method: btn ? 'requestSubmit(button)' : 'requestSubmit(form)', url: location.href};
        """) or {}
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "reason": f"{type(exc).__name__}: {exc}",
            "url": getattr(driver, "current_url", ""),
        }


def _wait_after_phone_send(driver, timeout: int = 12) -> str:
    end = time.time() + timeout
    last = {}
    force_submitted = False
    while time.time() < end:
        time.sleep(1)
        last = _phone_page_state(driver)
        # 必须优先判断验证码页：页面文案里可能包含 send/limit/check 等词，不能把
        # “Check your phone / Enter the verification code...” 误判成发送失败。
        if _is_phone_code_state(last):
            return 'code_page'
        body = str(last.get('bodyText') or '')
        reason = _classify_phone_page_failure(last)
        if reason:
            raise RuntimeError(f"{reason}: {body[:240]}")
        # 仍在 add-phone 且字段有 aria-invalid，认为号码被拒。
        if _is_add_phone_page(driver):
            invalid = any(str(i.get('ariaInvalid') or '').lower() == 'true' for i in (last.get('inputs') or []))
            if invalid:
                raise RuntimeError(f"invalid_phone: add-phone input aria-invalid state={last}")
            # Cloak/React-Aria 场景下 btn.click 可能只聚焦没触发表单提交；补一次 requestSubmit。
            if not force_submitted and time.time() > end - timeout + 3:
                info = _force_submit_add_phone_form(driver)
                logger.info("[Codex][Browser] add-phone vẫn hiện sau khi nhấp，thử gọi thêm form.requestSubmit：%s", info)
                force_submitted = True
                time.sleep(2)
    if _is_phone_code_state(last) or _is_phone_code_page(driver):
        return 'code_page'
    if _is_add_phone_page(driver):
        raise RuntimeError(f"send_not_accepted: 提交后仍停留在 add-phone state={last}")
    return 'unknown'


def _wait_after_phone_otp_submit(driver, timeout: int = 20) -> str:
    """手机验证码提交后等待结果。

    成功时通常会跳出 phone-verification，进入 consent/workspace/callback；不能在提交后
    3 秒立刻读取旧页面文案并按 send_limited 判失败。只有明确仍在手机号流程且出现错误时
    才返回失败。
    """
    end = time.time() + timeout
    last = {}
    while time.time() < end:
        time.sleep(1)
        current = str(getattr(driver, "current_url", "") or "")
        if _is_callback_url(current):
            return "callback"
        last = _phone_page_state(driver)
        # 已离开手机验证码/加手机号页面，说明验证码被接受，后续交给 consent/callback 流程。
        if not _is_phone_code_state(last) and not _is_add_phone_page(driver):
            return "left_phone_flow"
        # 仍在验证码页时，只把明确错误当失败；普通 Check your phone 页面继续等。
        if _is_phone_code_state(last):
            inputs = last.get('inputs') or []
            invalid = any(str(i.get('ariaInvalid') or '').lower() == 'true' for i in inputs)
            body = str(last.get('bodyText') or '').lower()
            if invalid or any(k in body for k in (
                'invalid code', 'incorrect code', 'wrong code', 'expired code',
                'code is invalid', 'code was invalid', '验证码无效', '验证码错误', '验证码已过期',
                '認証コードが無効', 'コードが正しく',
            )):
                raise RuntimeError(f"invalid_phone_code: {(last.get('bodyText') or '')[:240]}")
            continue
        reason = _classify_phone_page_failure(last)
        if reason:
            raise RuntimeError(f"{reason}: {(last.get('bodyText') or '')[:240]}")
    # 超时后再看一次：如果已经离开手机号流程，视为通过；如果仍在验证码页但没明确错误，交给后续流程继续试。
    current = str(getattr(driver, "current_url", "") or "")
    if _is_callback_url(current):
        return "callback"
    last = _phone_page_state(driver)
    if not _is_phone_code_state(last) and not _is_add_phone_page(driver):
        return "left_phone_flow"
    if _is_phone_code_state(last):
        return "still_code_page"
    return "unknown"


def _classify_phone_page_failure(state: dict) -> str:
    if _is_phone_code_state(state):
        return ''
    # WhatsApp and SMS radio values are normalized at the page boundary; page body
    # text can mention both channels regardless of which one is selected.
    radios = state.get('radios') or []
    normalized_values = {
        str(r.get('channel') or '').lower()
        for r in radios
    }
    has_sms = bool(normalized_values.intersection({'sms', 'text', 'text_message', 'text-message'}))
    if any(
        'whatsapp' in str(r.get('channel') or '').lower()
        and r.get('checked')
        for r in radios
    ):
        return 'whatsapp_channel'
    text = str(state.get('bodyText') or '').lower()
    if 'invalid_auth_step' in text or 'invalid auth step' in text:
        return 'invalid_auth_step'
    # 当 radio 在提交后的短暂渲染窗口中不可见时，body 仍可能包含国家/通道
    # 选项文案；没有 radio 元数据时不能据此判定当前通道。
    if radios and ('whatsapp' in text or 'whats app' in text) and not has_sms:
        return 'whatsapp_channel'
    if any(k in text for k in ('invalid phone', 'not a valid phone', 'phone number is not valid', '号码无效', '手机号无效')):
        return 'invalid_phone'
    if any(k in text for k in (
        'already used', 'used too many', 'phone number has been used', '已被使用',
        'số điện thoại này đã được sử dụng', 'so dien thoai nay da duoc su dung',
    )):
        return 'phone_used_or_max'
    if any(k in text for k in (
        'cannot send', 'could not send', 'unable to send', 'failed to send', 'send failed',
        '发送失败', '发送失败了', '无法发送', '不能发送', '无法向',
        '送信できません', '送信に失敗', '送信できなかった',
    )):
        return 'delivery_refused'
    if any(k in text for k in ('too many', 'rate limit', 'throttle', '频繁', '限流')):
        return 'send_limited'
    return ''

def _sleep_before_phone_retry(attempt: int, max_retries: int, *, prefix: str = "[Codex][Browser]") -> None:
    """换号前随机等待，至少 3 秒，避免连续提交号码过快。"""
    if attempt >= max_retries:
        return
    seconds = random.uniform(3.0, 8.0)
    logger.info("%s Chờ ngẫu nhiên trước khi đổi số %.1f giây", prefix, seconds)
    time.sleep(seconds)


def _do_phone_verification_if_present(driver) -> None:
    """如果页面要求手机号验证，则用当前 sms_provider 自动完成。"""
    provider = str(getattr(sms_provider._cfg, "SMS_PROVIDER", "") or "").strip().lower() if hasattr(sms_provider, "_cfg") else ""
    http = sms_provider._http()
    max_retries = int(getattr(sms_provider._cfg, "SMS_MAX_RETRIES", 10) or 10) if hasattr(sms_provider, "_cfg") else 10
    try:
        # 如果页面没有手机号输入框，直接返回。
        try:
            end_detect = time.time() + 8
            while time.time() < end_detect and not _has_strict_add_phone_form(driver):
                # 如果已经在验证码页，说明手机步骤之前已提交过；继续处理验证码页，不应当跳过。
                if _is_phone_code_page(driver):
                    break
                time.sleep(0.5)
            if not (_has_strict_add_phone_form(driver) or _is_phone_code_page(driver)):
                raise RuntimeError("not_phone_flow")
        except Exception:  # noqa: BLE001
            logger.info("[Codex][Browser] Không thấy trang xác minh số điện thoại，bỏ qua bước xác minh")
            return

        last_err = None
        for attempt in range(1, max_retries + 1):
            activation_id = None
            try:
                logger.info("[Codex][Browser] Chuẩn bị trang nhập số điện thoại，nhập số mới")
                _ensure_add_phone_input(driver, reason=f"attempt-{attempt}")
                if provider == "viotp":
                    country_info = select_vietnam_country(driver)
                    logger.info(
                        "[Codex][Browser] Đã chọn quốc gia cho số điện thoại：%s",
                        country_info.get("country") or "Vietnam +84",
                    )
                if provider == "viotp":
                    activation_id, phone = sms_provider.acquire_number(
                        http,
                        country="vn",
                        lane_key=sms_provider.default_lane_key(),
                    )
                else:
                    activation_id, phone = sms_provider.acquire_number(
                        http,
                        lane_key=sms_provider.default_lane_key(),
                    )
                if provider == "hero":
                    country_info = select_phone_country(driver, f"+{phone}")
                    logger.info(
                        "[Codex][Browser] Đã chọn quốc gia theo số điện thoại：%s",
                        country_info.get("country") or country_info.get("dialCode") or "-",
                    )
                logger.info(
                    "[Codex][Browser] Lần xác minh số điện thoại %s/%s，provider=%s",
                    attempt,
                    max_retries,
                    provider,
                )
                phone_fill = _set_phone_value(driver, f"+{phone}", timeout=10)
                logger.info(
                    "[Codex][Browser] Đã nhập lại số điện thoại，country=%s changed=%s",
                    phone_fill.get("dialCode") or "-",
                    bool(phone_fill.get("selectedChanged")),
                )
                _blur_active_input_and_wait(driver, label="手机号输入完成")
                _verify_add_phone_value_before_submit(driver, str(phone_fill.get("e164") or f"+{phone}"))
                logger.info("[Codex][Browser] Số điện thoại hợp lệ trước khi gửi")
                logger.info("[Codex][Browser] Kiểm tra và chọn kênh tin nhắn SMS để nhận mã")

                _select_sms_channel_or_raise(driver)
                _blur_active_input_and_wait(driver, label="短信通道确认完成")
                submit_info = _click_add_phone_continue_button(driver, timeout=10)
                logger.info("[Codex][Browser] Đã nhấp nút Continue/Tiếp tục trên trang số điện thoại：%s，đang chờ trang nhập mã SMS", submit_info)
                _wait_page_settle_after_submit()

                # 等待页面进入 phone-verification；若号码无效/无法发送/WhatsApp 通道，立即换号。
                _wait_after_phone_send(driver, timeout=15)
                logger.info("[Codex][Browser] Đã vào trang nhập mã xác minh điện thoại")

                sms_provider.set_status(activation_id, 1, http=http)
                logger.info("[Codex][Browser] Đã gửi SMS，bắt đầu dò mã xác minh")
                sms_code = sms_provider.wait_for_sms_code(activation_id, http)
                logger.info("[Codex][Browser] Đã nhận mã OTP qua SMS")
                _type_otp(driver, sms_code)
                logger.info("[Codex][Browser] Đã nhập mã SMS OTP")
                human_delay("otp_input")
                if not _click_if_present(driver, ["button[type='submit']", "input[type='submit']"], timeout=10):
                    raise RuntimeError(f"verify_submit_missing: phone verification submit not found state={_phone_page_state(driver)}")
                logger.info("[Codex][Browser] Đã gửi mã SMS OTP，đang chờ kết quả xác minh")
                otp_outcome = _wait_after_phone_otp_submit(driver, timeout=25)
                logger.info("[Codex][Browser] Trạng thái sau khi gửi mã OTP qua SMS：%s", otp_outcome)
                if otp_outcome not in {"callback", "left_phone_flow"}:
                    raise RuntimeError(
                        f"phone_otp_not_accepted: OTP 提交后状态未确认成功：{otp_outcome}"
                    )
                sms_provider.complete(activation_id, http)
                return
            except Exception as exc:
                last_err = exc
                err_text = str(exc) or ""
                logger.warning("[Codex][Browser] Xác minh số điện thoại không thành công，đổi số：%s", err_text[:240])
                if activation_id:
                    try:
                        sms_provider.cancel(
                            activation_id,
                            http,
                            reason=err_text.split(":", 1)[0],
                        )
                    except Exception:  # noqa: BLE001, S110
                        pass
                # 余额不足 / 无可用号码：重试多少次都不会成功，立即失败止损，
                # 避免白等 N 轮换号重试（每轮还要刷新页面 + 随机等待）。
                if any(k in err_text for k in (
                    "NO_BALANCE", "NO_NUMBERS", "BALANCE", "余额不足",
                    "暂无可用号码", "没有可用号码", "insufficient", "not enough balance",
                )):
                    raise RuntimeError(
                        f"接码平台余额不足或无可用号码，已停止换号止损：{err_text[:180]}"
                    ) from exc
                if "invalid_auth_step" in str(exc):
                    raise PhoneAuthStateResetRequired(
                        "phone_auth_state_reset_required: 手机号流程进入 invalid_auth_step，"
                        "当前 OAuth 授权状态已失效；将重新开启完整授权后继续换号"
                    ) from exc
                # 如果已经离开手机号/验证码相关页面，认为通过或不再需要；
                # 如果仍在 phone-verification，则下一轮必须回 add-phone 重新填新号码再提交。
                try:
                    if _is_phone_code_page(driver):
                        logger.info("[Codex][Browser] Vẫn ở trang nhập mã xác minh điện thoại，lượt sau sẽ quay về add-phone để nhập số mới")
                    else:
                        _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=2)
                except Exception:  # noqa: BLE001
                    if _is_add_phone_page(driver) or _is_phone_code_page(driver):
                        logger.info("[Codex][Browser] Vẫn ở bước xác minh số điện thoại，tiếp tục thử lại với số khác")
                    else:
                        logger.info("[Codex][Browser] Trang nhập số điện thoại đã đóng，tiếp tục các bước sau")
                        return
                if attempt < max_retries:
                    _refresh_add_phone_for_retry(driver, reason=str(exc)[:120])
                _sleep_before_phone_retry(attempt, max_retries)
        raise RuntimeError(f"Roxy 手机验证重试 {max_retries} 次仍失败，最后错误：{last_err}")
    finally:
        try:
            http.close()
        except Exception:  # noqa: BLE001, S110
            pass


def _finish_consent_workspace(driver, before_submit=None) -> str:
    """点击 Codex consent/workspace 页面里的继续/允许按钮，直到 callback。"""
    if before_submit is not None:
        before_submit()
    end = time.time() + int(_roxy_cfg.ROXY_CODEX_CALLBACK_TIMEOUT)
    while time.time() < end:
        callback = _extract_callback_url_from_any_window(driver)
        if callback:
            return callback
        clicked = False
        for selectors in [
            ["//button[contains(., 'Allow')]", "//button[contains(., 'Authorize')]", "//button[contains(., 'Continue')]"],
            ["//button[contains(., 'Select')]", "//button[contains(., 'Use workspace')]", "//button[contains(., 'Confirm')]"],
            ["//button[contains(., '允许')]", "//button[contains(., '授权')]", "//button[contains(., '继续')]", "//button[contains(., '确认')]"],
            ["button[type='submit']"],
        ]:
            if _click_if_present(driver, selectors, timeout=2):
                clicked = True
                human_delay("form")
                break
        if not clicked:
            time.sleep(0.8)
    return _wait_for_callback(driver, timeout=5)




def clear_roxy_browser_auth_state(driver) -> None:
    """清空当前浏览器状态，供随后重新登录 Codex 授权。"""
    origins = [
        "https://auth.openai.com",
        "https://chatgpt.com",
        "https://openai.com",
        "https://platform.openai.com",
    ]
    logger.info("[Codex][Browser] Dùng lại cửa sổ đăng ký：bắt đầu xóa Cookie / localStorage / sessionStorage / cache")
    try:
        driver.execute_cdp_cmd("Network.enable", {})
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        driver.execute_cdp_cmd("Network.clearBrowserCookies", {})
        logger.info("[Codex][Browser] Đã xóa dữ liệu trình duyệt loại Cookie")
    except Exception as exc:  # noqa: BLE001
        logger.info("[Codex][Browser] Xóa Cookie không thành công，thử xóa các bộ nhớ đệm khác：%s", str(exc)[:160])
    try:
        driver.execute_cdp_cmd("Network.clearBrowserCache", {})
        logger.info("[Codex][Browser] Đã xóa bộ nhớ đệm của trình duyệt loại Cache")
    except Exception as exc:  # noqa: BLE001
        logger.info("[Codex][Browser] Xóa Cache không thành công，tiếp tục：%s", str(exc)[:160])
    for origin in origins:
        try:
            driver.execute_cdp_cmd("Storage.clearDataForOrigin", {
                "origin": origin,
                "storageTypes": "all",
            })
            logger.info("[Codex][Browser] Đã xóa dữ liệu trang web：%s", origin)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[Codex][Browser] Không xóa được dữ liệu trang web %s: %s", origin, exc)
    try:
        driver.get("about:blank")
    except Exception:  # noqa: BLE001, S110
        pass
    time.sleep(1.0)
    logger.info("[Codex][Browser] Đã xóa trạng thái đăng nhập trong cửa sổ đăng ký，chuẩn bị cấp quyền cho Codex ngay sau đó")

def _run_roxy_codex_oauth_once(
    email: str,
    otp_provider=None,
    proxy: str | None = None,
    force: bool = False,
    existing_driver=None,
    existing_opened=None,
    reuse_existing_profile: bool = False,
    clear_existing_state: bool = True,
    credentials=None,
    fresh_profile: bool = False,
) -> dict:
    """指纹浏览器 Codex OAuth 入口。

    existing_driver/existing_opened 用于“注册成功后立刻跑 Codex”：
    复用注册时的 Roxy 窗口，不新建环境，只清理浏览器状态后开始授权。
    """
    from core import codex_oauth as proto

    if not force and not proto._cfg.ENABLE_CODEX_AUTO:
        return proto._codex_result(status="skipped", message="ENABLE_CODEX_AUTO=False")
    if not email:
        return proto._codex_result(status="skipped", message="email 为空")
    if otp_provider is None and credentials is None:
        otp_provider = wait_for_otp

    if fresh_profile and reuse_existing_profile:
        return proto._codex_result(
            status="failed",
            email=email,
            message="Roxy Codex OAuth fresh profile 不能复用现有 browser profile",
        )
    client = None if reuse_existing_profile else RoxyBrowserClient()
    if reuse_existing_profile:
        opened = existing_opened
    elif fresh_profile:
        opened = client.open_profile(fresh_profile=True)
    else:
        opened = client.open_profile()
    browser_kind_token = _CODEX_BROWSER_KIND.set(_detect_browser_kind(opened))
    driver = existing_driver if reuse_existing_profile else None
    owns_driver = not reuse_existing_profile
    try:
        auth_source = proto._codex_auth_url_source()
        code_verifier = None
        if auth_source == "cpa":
            cpa_auth = proto._request_cpa_authorize_url()
            state = cpa_auth["state"]
            auth_url = cpa_auth["auth_url"]
            logger.info("[Codex][Browser] Đang dùng CPA làm nguồn URL cấp quyền")
        elif auth_source == "sub2":
            sub2_auth = proto._request_sub2_authorize_url()
            state = sub2_auth["state"]
            auth_url = sub2_auth["auth_url"]
            logger.info("[Codex][Browser] Đang dùng sub2 làm nguồn URL cấp quyền")
        elif auth_source == "local":
            code_verifier, code_challenge = proto._generate_pkce()
            state = proto._generate_state()
            auth_url = proto._build_authorize_url(state, code_challenge, prompt="login")
            logger.info("[Codex][Browser] Đang dùng nguồn cục bộ PKCE để tạo URL cấp quyền")
        else:
            raise RuntimeError(f"[Codex][Browser] 不支持的 CODEX_AUTH_URL_SOURCE={auth_source!r}")

        if not driver:
            driver = _build_driver(opened)
            _center_browser_window(driver)
        driver.set_page_load_timeout(int(_roxy_cfg.ROXY_SELENIUM_TIMEOUT))
        logger.info("[Codex][Browser] Bắt đầu cấp quyền：%s，profile=%s，reuse_existing_profile=%s", email, opened.profile_id, reuse_existing_profile)
        if reuse_existing_profile and clear_existing_state:
            clear_roxy_browser_auth_state(driver)

        if credentials is not None:
            from core.browser_credential_login import login_with_credentials

            if otp_provider is None:
                login_with_credentials(driver, credentials, auth_url)
            else:
                login_with_credentials(driver, credentials, auth_url, otp_provider=otp_provider)
        else:
            _fill_email_and_otp(driver, email, otp_provider, auth_url)
        human_delay("api")
        logger.info("[Codex][Browser] Kiểm tra có cần xác minh số điện thoại không")
        _do_phone_verification_if_present(driver)
        logger.info("[Codex][Browser] Đã xác minh số điện thoại/không cần xác minh，chờ xác nhận cấp quyền và callback")
        if reuse_existing_profile and not clear_existing_state:
            from core.personal_info_codex import verify_live_identity
            callback_url = _finish_consent_workspace(
                driver, before_submit=lambda: verify_live_identity(driver, email),
            )
        else:
            callback_url = _finish_consent_workspace(driver)
        code = proto._extract_code(callback_url, state)
        logger.info("[Codex][Browser] Đã nhận được callback code")

        from core.codex_callback_finalizer import finish_codex_callback

        return finish_codex_callback(
            email=email,
            auth_source=auth_source,
            auth_url=auth_url,
            callback_url=callback_url,
            state=state,
            code=code,
            code_verifier=code_verifier or "",
            sub2_auth=locals().get("sub2_auth"),
            proxy=proxy,
            preserve_session=reuse_existing_profile and not clear_existing_state,
        )
    except AccountUnusableError as exc:
        message = account_unusable_message(exc.error_code)
        logger.warning("[Codex][Browser] %s：%s，%s", message, email, exc.error_code)
        return proto._codex_result(
            status="deactivated",
            email=email,
            message=message,
        )
    except Exception as exc:
        logger.warning("[Codex][Browser] Thất bại：%s，%s: %s", email, type(exc).__name__, str(exc)[:240])
        logger.debug("[Codex][Browser] Chi tiết lỗi", exc_info=True)
        return proto._codex_result(status="failed", email=email, message=f"{type(exc).__name__}: {str(exc)[:220]}")
    finally:
        # 注册后复用窗口时，driver/profile 生命周期由注册流程统一清理，
        # 这里不能 quit/delete，否则会提前销毁注册环境。
        if owns_driver and driver and not bool(_roxy_cfg.ROXY_KEEP_BROWSER_OPEN):
            try:
                driver.quit()
            except Exception:  # noqa: BLE001, S110
                pass
        if owns_driver and client and not bool(_roxy_cfg.ROXY_KEEP_BROWSER_OPEN):
            client.cleanup_profile(opened)
        try:
            _CODEX_BROWSER_KIND.reset(browser_kind_token)
        except Exception:  # noqa: BLE001, S110
            pass


def _is_retryable_browser_failure(result: dict) -> bool:
    """Retry transient browser failures while preserving deterministic failures."""
    if not isinstance(result, dict) or result.get("ok"):
        return False
    if str(result.get("status") or "").strip().lower() != "failed":
        return False

    message = str(result.get("message") or result.get("error") or "").lower()
    terminal_markers = (
        "credential login password was rejected",
        "incorrect password",
        "invalid password",
        "password is incorrect",
        "password was rejected",
        "wrong password",
        "credential login unexpectedly requires email otp",
        "mailbox fallback is disabled",
        "credential email mismatch",
        "credential driver unavailable",
        "requires email, password, and 2fa secret",
        "invalid otpauth",
        "totp secret is empty",
        "totp secret is not valid base32",
        "account_locked",
        "account locked",
        "account is locked",
        "account has been locked",
        "your account has been locked",
        "temporarily locked",
        "account suspended",
        "account is suspended",
        "account has been suspended",
        "your account has been suspended",
        "tài khoản bị khóa",
        "tài khoản đã bị khóa",
        "账号已锁定",
        "账户已锁定",
        "unsupported",
        "尚未配置",
        "格式无效",
        "不支持的",
    )
    return not any(marker in message for marker in terminal_markers)


def run_roxy_codex_oauth(
    email: str,
    otp_provider=None,
    proxy: str | None = None,
    force: bool = False,
    existing_driver=None,
    existing_opened=None,
    reuse_existing_profile: bool = False,
    clear_existing_state: bool = True,
    credentials=None,
    fresh_profile: bool = False,
) -> dict:
    """指纹浏览器 Codex OAuth 入口，失败时在当前浏览器内进行有限重试。"""
    from config import codex as _codex_cfg
    from core import codex_oauth as proto

    max_rounds = max(1, int(getattr(_codex_cfg, "CODEX_RETRY_NETWORK_ATTEMPTS", 2) or 2))
    retry_delay = max(0.0, float(getattr(_codex_cfg, "CODEX_RETRY_NETWORK_DELAY", 3.0) or 3.0))
    last_result = None
    reauth_reason = ""
    for round_no in range(1, max_rounds + 1):
        if round_no > 1:
            if reauth_reason == "phone_auth_state_reset_required":
                logger.warning(
                    "[Codex][Browser] Trạng thái cấp quyền xác minh số điện thoại không còn hiệu lực，bắt đầu lại lượt %s/%s cấp quyền cho Codex rồi đổi số：%s",
                    round_no, max_rounds, email,
                )
            elif reauth_reason == "cpa_callback_timeout":
                logger.warning(
                    "[Codex][Browser] CPA callback trả về Timeout waiting for OAuth callback，bắt đầu lại lượt %s/%s cấp quyền cho Codex từ đầu：%s",
                    round_no, max_rounds, email,
                )
            elif fresh_profile:
                logger.warning(
                    "[Codex][Browser] retry dùng profile mới để bắt đầu lượt %s/%s cấp quyền cho Codex từ đầu：%s",
                    round_no, max_rounds, email,
                )
            else:
                logger.warning(
                    "[Codex][Browser] Tiến trình browser vẫn đang chạy，lượt cấp quyền trước thất bại，bắt đầu lại lượt %s/%s cấp quyền cho Codex từ đầu：%s",
                    round_no, max_rounds, email,
                )
        result = _run_roxy_codex_oauth_once(
            email=email,
            otp_provider=otp_provider,
            proxy=proxy,
            force=force,
            existing_driver=existing_driver,
            existing_opened=existing_opened,
            reuse_existing_profile=reuse_existing_profile,
            clear_existing_state=clear_existing_state,
            credentials=credentials,
            fresh_profile=fresh_profile,
        )
        last_result = result
        if result.get("ok"):
            return result
        msg = result.get("message") or result.get("error") or ""
        if "phone_auth_state_reset_required" in str(msg).lower():
            reauth_reason = "phone_auth_state_reset_required"
            continue
        if proto._is_cpa_callback_reauth_error(msg):
            reauth_reason = "cpa_callback_timeout"
            continue
        if not _is_retryable_browser_failure(result):
            return result
        reauth_reason = "browser_failure"
        if round_no >= max_rounds:
            break
        if fresh_profile:
            logger.warning(
                "[Codex][Browser] retry sẽ xóa bản vừa tạo của profile，%.1f giây sau sẽ tạo mới profile：%s",
                retry_delay,
                email,
            )
        else:
            logger.warning(
                "[Codex][Browser] Tiến trình browser vẫn đang chạy，sau khi cấp quyền thất bại chờ %.1f giây rồi xóa trạng thái OAuth và thử lại：%s",
                retry_delay,
                email,
            )
        if retry_delay:
            time.sleep(retry_delay)
    if last_result:
        last_result = dict(last_result)
        if reauth_reason == "phone_auth_state_reset_required":
            last_result["message"] = (
                f"手机号验证授权状态失效，已重新授权 {max_rounds} 轮仍失败："
                f"{last_result.get('message') or ''}"
            )
        elif reauth_reason == "cpa_callback_timeout":
            last_result["message"] = f"CPA callback 超时，已重新授权 {max_rounds} 轮仍失败：{last_result.get('message') or ''}"
        elif reauth_reason == "browser_failure":
            last_result["message"] = (
                f"Codex browser authorization failed after {max_rounds} attempts; "
                f"browser retry exhausted: {last_result.get('message') or ''}"
            )
        return last_result
    return proto._codex_result(status="failed", email=email, message="CPA callback 超时，重新授权失败")

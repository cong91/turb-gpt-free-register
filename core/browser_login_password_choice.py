"""Select password login when the initial code screen offers that choice."""

from __future__ import annotations

import logging
import re
import time
from urllib.parse import urljoin, urlsplit

from core.browser_page_actions import _is_email_verification_page, _visible

logger = logging.getLogger(__name__)

_AUTH_HOST = "auth.openai.com"
_CHATGPT_LOGIN = ("chatgpt.com", "/auth/login")
_PASSWORD_PAGE = (_AUTH_HOST, "/log-in/password")
_OPTION_SELECTOR = 'button, a[href], [role="button"], [role="link"], input[type="submit"], input[type="button"]'
_PASSWORD_INPUT_SELECTOR = (
    'input[autocomplete="current-password"]:not([readonly]), '
    'input[type="password"]:not([autocomplete="new-password"])'
    ':not([autocomplete="one-time-code"]):not([readonly])'
)
_CODE_INPUT_SELECTOR = (
    'input:is([autocomplete="one-time-code"], [name="code"], [name="otp"], '
    '[inputmode="numeric"], [type="tel"]):not([readonly])'
)
_METHOD_RENDER_TIMEOUT = 15.0
_CODE_FORM_SETTLE_TIME = 3.0
_POLL_INTERVAL = 0.25
_ENGLISH_LABEL = re.compile(
    r"(?:(?:log[ -]?in|sign[ -]?in|continue) with (?:a |your )?password"
    r"|use (?:a |your )?password(?: instead)?)"
)
_LOCALIZED_LABELS = {
    "đăng nhập bằng mật khẩu",
    "đăng nhập với mật khẩu",
    "tiếp tục bằng mật khẩu",
    "tiếp tục với mật khẩu",
    "dùng mật khẩu",
    "sử dụng mật khẩu",
    "使用密码登录",
    "使用密码继续",
    "使用密碼登入",
    "使用密碼繼續",
    "パスワードでログイン",
    "continuar com senha",
}


def _login_location(url: str) -> tuple[str, str] | None:
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
        ):
            return None
    except ValueError:
        return None
    host = parsed.hostname or ""
    location = (host, parsed.path.rstrip("/"))
    if location == _CHATGPT_LOGIN:
        return location
    if host == _AUTH_HOST and not location[1].startswith(
        ("/create-account", "/signup", "/u/signup", "/reset-password")
    ):
        return location
    return None


class LoginPasswordChoiceError(RuntimeError):
    """The login method or its form could not be confirmed."""


def is_trusted_login_url(url: str) -> bool:
    """Check that a credential-entry page belongs to a supported login origin."""
    return _login_location(url) is not None


def is_login_code_entry(driver) -> bool:
    """Recognize a code screen reached before the email form is filled."""
    location = _login_location(str(getattr(driver, "current_url", "") or ""))
    return location is not None and (
        location[1] in {"/log-in/otp", "/email_otp", "/verify-email"}
        or _is_email_verification_page(driver)
    )


def _is_password_option(element, url: str, location: tuple[str, str]) -> bool:
    if (
        not _visible(element)
        or (element.get_attribute("aria-disabled") or "").lower() == "true"
    ):
        return False
    destination = element.get_attribute("href") or element.get_attribute("formaction")
    if destination:
        try:
            target = _login_location(urljoin(url, destination))
        except ValueError:
            return False
        if target == _PASSWORD_PAGE:
            return True
        if target != location:
            return False
    for value in (
        element.text,
        element.get_attribute("aria-label"),
        element.get_attribute("value"),
    ):
        label = " ".join((value or "").casefold().split())
        if label in _LOCALIZED_LABELS or _ENGLISH_LABEL.fullmatch(label):
            return True
    return False


def has_login_password_form(driver) -> bool:
    """Check for an editable existing-account password field on a login page."""
    if _login_location(str(getattr(driver, "current_url", "") or "")) is None:
        return False
    return any(
        _visible(el)
        for el in driver.find_elements("css selector", _PASSWORD_INPUT_SELECTOR)
    )


def choose_login_password(driver) -> bool:
    """Select the offered password method once, or use its already visible form."""
    from selenium.common.exceptions import StaleElementReferenceException

    # The URL can change before the code input and password link render.
    render_deadline = time.monotonic() + _METHOD_RENDER_TIMEOUT
    code_ready_at: float | None = None
    location = None
    while True:
        url = str(getattr(driver, "current_url", "") or "")
        current = _login_location(url)
        if current is None:
            if location is None:
                return False
            raise LoginPasswordChoiceError("等待登录页面加载时离开受信任的登录页")
        if current != location:
            location = current
            code_ready_at = None
        try:
            if has_login_password_form(driver):
                return True
            option = next(
                (
                    el
                    for el in driver.find_elements("css selector", _OPTION_SELECTOR)
                    if _is_password_option(el, url, location)
                ),
                None,
            )
            if option is not None:
                break
            code_ready = any(
                _visible(el)
                for el in driver.find_elements("css selector", _CODE_INPUT_SELECTOR)
            )
        except StaleElementReferenceException:
            code_ready = False

        now = time.monotonic()
        if not code_ready:
            code_ready_at = None
        elif code_ready_at is None and now <= render_deadline:
            code_ready_at = now

        # The alternative link may render after the code input.
        deadline = (
            code_ready_at + _CODE_FORM_SETTLE_TIME
            if code_ready_at is not None
            else render_deadline
        )
        if now >= deadline:
            if code_ready_at is not None:
                logger.info(
                    "[Browser Login] Biểu mẫu mã xác minh đã sẵn sàng，không tìm thấy tùy chọn đăng nhập bằng mật khẩu khả dụng"
                )
                return False
            raise LoginPasswordChoiceError(
                "登录页面加载超时：未发现可用的密码选项或验证码输入框"
            )
        time.sleep(min(_POLL_INTERVAL, deadline - now))

    try:
        option.click()
    except Exception:  # noqa: BLE001 - adapter errors can include sensitive page details.
        raise LoginPasswordChoiceError("无法点击密码登录选项") from None
    logger.info("[Browser Login] Đã nhấp vào tùy chọn đăng nhập bằng mật khẩu，đang chờ biểu mẫu mật khẩu")
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        current = _login_location(str(getattr(driver, "current_url", "") or ""))
        if current in {location, _PASSWORD_PAGE} and has_login_password_form(driver):
            return True
        if current is None:
            raise LoginPasswordChoiceError("点击密码登录选项后离开受信任的登录页")
        time.sleep(0.25)
    raise LoginPasswordChoiceError("点击密码登录选项后未显示密码登录表单")


def choose_playwright_login_password(page) -> bool:
    """Apply the same password-choice policy to a native Playwright page."""
    from core.cloakbrowser_driver import BrowserSeleniumDriver

    return choose_login_password(BrowserSeleniumDriver(None, None, page))

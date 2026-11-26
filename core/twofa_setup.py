"""Set up TOTP enrollment for an authenticated ChatGPT session."""
from __future__ import annotations

import json
import logging
import re
import time

import pyotp

from core.browser_transport import (
    BrowserContextTransport,
    BrowserPageTransport,
    BrowserSessionTransport,
)
from core.chatgpt_session_auth import (
    _exchange_new_token,
    _follow_reauth,
    _is_reauth_retryable_error,
    _reauth_retry_backoff_seconds,
    _resend_reauth_otp,
    _reset_reauth_context,
    _trigger_reauth,
    _validate_reauth_otp,
    fetch_session,
)
from core.humanize import delay as human_delay

logger = logging.getLogger(__name__)

_TWOFA_ACTION_URL = "https://chatgpt.com/?action=enable&factor=totp"
_TWOFA_REAUTH_MAX_ATTEMPTS = 3
_TWOFA_REAUTH_RETRY_BACKOFF_MAX_SECONDS = 60.0
_TWOFA_API_MAX_ATTEMPTS = 3


class TwofaSetupNotStartedError(RuntimeError):
    """TOTP setup failed before the enrollment request could be submitted."""


def setup_2fa_in_browser(
    context,
    page,
    email: str,
    *,
    reauth: bool = False,
    access_token: str | None = None,
) -> str:
    """Set up TOTP in an existing Playwright login context."""
    return setup_2fa(
        BrowserContextTransport(context, page),
        email,
        access_token=access_token,
        reauth=reauth,
    )


def setup_2fa_in_page(
    driver,
    email: str,
    *,
    reauth: bool = False,
    access_token: str | None = None,
    retry_enroll: bool = True,
) -> str:
    """Set up TOTP in an existing Selenium login session."""
    transport = BrowserPageTransport(driver)
    if retry_enroll:
        return setup_2fa(transport, email, access_token=access_token, reauth=reauth)
    enrollment_started = False

    def mark_enrollment_started() -> None:
        nonlocal enrollment_started
        enrollment_started = True

    try:
        return setup_2fa(
            transport,
            email,
            access_token=access_token,
            reauth=reauth,
            retry_enroll=False,
            _on_enrollment_start=mark_enrollment_started,
        )
    except Exception as exc:
        if not enrollment_started:
            raise TwofaSetupNotStartedError(f"2FA setup did not start: {type(exc).__name__}") from None
        raise


def _open_twofa_action(session: BrowserSessionTransport) -> None:
    """Open the TOTP action in the current signed-in ChatGPT session."""
    logger.info("[2FA] Đang mở trang thiết lập trong phiên đăng nhập hiện tại...")
    navigate = getattr(session, "navigate", None)
    if callable(navigate):
        navigate(_TWOFA_ACTION_URL, referer="https://chatgpt.com/")
        return

    headers = session.get_chatgpt_navigate_headers(referer="https://chatgpt.com/")
    response = session.get(_TWOFA_ACTION_URL, headers=headers, allow_redirects=True)
    response.raise_for_status()


def _enroll_totp(session: BrowserSessionTransport, access_token: str) -> tuple[str, str]:
    """Enroll TOTP and return its secret and activation session ID."""
    url = "https://chatgpt.com/backend-api/accounts/mfa/enroll"
    headers = session.get_chatgpt_headers(referer="https://chatgpt.com/")
    headers["authorization"] = f"Bearer {access_token}"
    headers["oai-device-id"] = session.device_id
    headers["oai-language"] = session.navigator_language()

    body = json.dumps({"factor_type": "totp"})

    logger.info("[2FA] Đang đăng ký TOTP...")
    response = session.post(url, headers=headers, data=body, allow_redirects=False)
    if response.status_code != 200:
        raise RuntimeError(f"2FA enroll failed HTTP {response.status_code}")
    try:
        data = response.json()
    except (TypeError, ValueError):
        raise RuntimeError("2FA enroll returned invalid JSON") from None
    if not isinstance(data, dict):
        raise RuntimeError("2FA enroll returned invalid JSON object")  # noqa: TRY004 - transport contract.
    secret = data.get("secret")
    session_id = data.get("session_id")
    if not secret or not session_id:
        raise RuntimeError("enroll response is missing required fields")
    logger.info("[2FA] Đã nhận khóa TOTP mới")
    return secret, session_id


def _activate_totp(
    session: BrowserSessionTransport,
    access_token: str,
    secret: str,
    session_id: str,
) -> bool:
    """Activate TOTP using a fresh code without retrying the mutation."""
    url = "https://chatgpt.com/backend-api/accounts/mfa/user/activate_enrollment"
    headers = session.get_chatgpt_headers(referer="https://chatgpt.com/")
    headers["authorization"] = f"Bearer {access_token}"
    headers["oai-device-id"] = session.device_id
    headers["oai-language"] = session.navigator_language()

    totp_code = pyotp.TOTP(secret).now()
    body = json.dumps({
        "code": totp_code,
        "factor_type": "totp",
        "session_id": session_id,
    })

    logger.info("[2FA] Đang kích hoạt đăng ký TOTP")
    try:
        response = session.post(url, headers=headers, data=body, allow_redirects=False)
    except Exception as exc:  # noqa: BLE001 - transport errors may contain submitted credentials.
        raise RuntimeError(f"2FA activate request failed: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise RuntimeError(f"2FA activate failed HTTP {response.status_code}")
    try:
        data = response.json()
    except (TypeError, ValueError):
        raise RuntimeError("2FA activate returned invalid JSON") from None
    if not isinstance(data, dict) or data.get("success") is not True:
        raise RuntimeError("activate response returned success=false")
    return True


def _is_transient_twofa_error(exc: Exception) -> bool:
    """Return whether an enrollment failure can recover on a repeated request."""
    if isinstance(exc, TimeoutError):
        return True
    status_code = int(getattr(exc, "status_code", 0) or 0)
    if 500 <= status_code <= 599:
        return True
    message = str(exc or "").lower()
    if re.search(r"\bhttp\s+5\d{2}\b", message):
        return True
    return any(
        marker in message
        for marker in (
            "request timeout",
            "timed out",
            "timeout",
            "temporarily unavailable",
            "bad gateway",
            "gateway timeout",
            "service unavailable",
            "connection reset",
            "connection aborted",
        )
    )


def _run_twofa_api_with_retry(action: str, operation):
    """Retry transient enrollment failures only in flows that permit retries."""
    for attempt in range(1, _TWOFA_API_MAX_ATTEMPTS + 1):
        try:
            return operation()
        except Exception as exc:
            if not _is_transient_twofa_error(exc) or attempt >= _TWOFA_API_MAX_ATTEMPTS:
                raise
            backoff = min(1.0 * (2 ** (attempt - 1)), 4.0)
            logger.warning(
                "[2FA] %s tạm thời thất bại; sẽ thử lại sau %.1fs (lần %s/%s): %s",
                action,
                backoff,
                attempt,
                _TWOFA_API_MAX_ATTEMPTS,
                type(exc).__name__,
            )
            human_delay("api", minimum=backoff, maximum=backoff)
    raise RuntimeError(f"2FA {action} retry loop exited unexpectedly")


def setup_2fa(
    session: BrowserSessionTransport,
    email: str,
    otp_code: str | None = None,
    access_token: str | None = None,
    *,
    reauth: bool = False,
    retry_enroll: bool = True,
    _on_enrollment_start=None,
) -> str:
    """Set up TOTP, using the existing session unless recent auth is required."""
    from config import email as _email_cfg
    from core.chatgpt_bootstrap import authenticated_bootstrap

    if not callable(getattr(session, "get_auth_headers", None)) and callable(
        getattr(session, "execute_async_script", None),
    ):
        session = BrowserPageTransport(session)

    logger.info("=" * 60)
    logger.info("Bắt đầu thiết lập 2FA")
    logger.info("=" * 60)

    if access_token:
        try:
            logger.info("[2FA] Đang dùng accessToken hiện có để làm mới phiên đăng nhập...")
            authenticated_bootstrap(
                session,
                access_token,
                strict=False,
                include_plan_check=False,
            )
            human_delay("navigate")
            logger.info("[2FA] Đã làm mới phiên đăng nhập")
        except Exception as exc:  # noqa: BLE001
            logger.warning("[2FA] Làm mới phiên bằng accessToken thất bại; tiếp tục với phiên hiện tại: %s", type(exc).__name__)

    if reauth:
        from config import twofa as _twofa_cfg
        from core.email_provider import (
            acknowledge_verification_code,
            snapshot_verification_code,
        )

        previous_submitted_otp = None
        continue_url = None
        for reauth_attempt in range(1, _TWOFA_REAUTH_MAX_ATTEMPTS + 1):
            reauth_before_code = snapshot_verification_code(
                email,
                stage="twofa_reauth_request",
            ) or previous_submitted_otp
            reauth_otp_after_ts = time.time()
            current_otp = otp_code if reauth_attempt == 1 else None
            try:
                auth_url = _trigger_reauth(session, email)
                human_delay("api")
                _follow_reauth(session, auth_url)
                human_delay("navigate")
                if reauth_attempt > 1:
                    _resend_reauth_otp(session)
                if _email_cfg.USE_EMAIL_SERVICE:
                    from core.email_provider import wait_for_otp

                    logger.info(
                        "[2FA] Đang chờ OTP email xác thực lại (lần %s/%s)",
                        reauth_attempt,
                        _TWOFA_REAUTH_MAX_ATTEMPTS,
                    )
                    wait_kwargs = {
                        "after_ts": reauth_otp_after_ts,
                        "before_code": reauth_before_code,
                        "max_wait": int(getattr(_twofa_cfg, "TWOFA_OTP_MAX_WAIT", 90) or 90),
                        "stage": "twofa_reauth_email_otp",
                    }
                    current_otp = wait_for_otp(email, **wait_kwargs)
                else:
                    current_otp = current_otp or input(">>> 2FA 验证码: ").strip()
                logger.info(
                    "[2FA] Đã nhận OTP xác thực lại, đang gửi kiểm tra (lần %s/%s)",
                    reauth_attempt,
                    _TWOFA_REAUTH_MAX_ATTEMPTS,
                )
                human_delay("otp_input")
                continue_url = _validate_reauth_otp(session, current_otp)
                acknowledge_verification_code(
                    email,
                    current_otp,
                    stage="twofa_reauth_email_otp",
                )
                logger.info("[2FA] Đã xác thực OTP email thành công")
            except Exception as exc:
                if not _is_reauth_retryable_error(exc) or reauth_attempt >= _TWOFA_REAUTH_MAX_ATTEMPTS:
                    raise
                if current_otp:
                    previous_submitted_otp = current_otp
                backoff = _reauth_retry_backoff_seconds(exc, reauth_attempt)
                logger.warning(
                    "[2FA] Bước xác thực lại thất bại (lần %s/%s); sẽ đăng nhập lại và lấy OTP mới sau %.1fs: %s",
                    reauth_attempt,
                    _TWOFA_REAUTH_MAX_ATTEMPTS,
                    backoff,
                    type(exc).__name__,
                )
                try:
                    _reset_reauth_context(session)
                except Exception as reset_exc:  # noqa: BLE001
                    logger.warning(
                        "[2FA] Không thể đặt lại phiên xác thực lại để thử lần nữa: %s",
                        type(reset_exc).__name__,
                    )
                backoff_max = min(backoff * 1.25, _TWOFA_REAUTH_RETRY_BACKOFF_MAX_SECONDS)
                human_delay("api", minimum=backoff, maximum=backoff_max)
                continue
            break
        if not continue_url:
            raise RuntimeError("Xác thực lại không trả về continue_url")
        human_delay("api")
        if retry_enroll:
            access_token = _exchange_new_token(session, continue_url)
        else:
            access_token = _exchange_new_token(session, continue_url, expected_email=email)
    else:
        if access_token:
            logger.info("[2FA] Dùng accessToken được cung cấp để mở trang 2FA")
        else:
            logger.info("[2FA] Dùng phiên hiện tại để mở trang 2FA")
        _open_twofa_action(session)
        human_delay("navigate")
        if not access_token:
            home_session = fetch_session(session)
            access_token = home_session["accessToken"]
    human_delay("api")

    if _on_enrollment_start is not None:
        _on_enrollment_start()
    try:
        if retry_enroll:
            secret, session_id = _run_twofa_api_with_retry(
                "enroll",
                lambda: _enroll_totp(session, access_token),
            )
        else:
            secret, session_id = _enroll_totp(session, access_token)
    except Exception as exc:
        if retry_enroll:
            raise
        raise RuntimeError(f"2FA enroll failed: {type(exc).__name__}") from None
    try:
        human_delay("form")
        _activate_totp(session, access_token, secret, session_id)
    except Exception as exc:  # noqa: BLE001 - failures may contain the new secret or TOTP code.
        raise RuntimeError(f"2FA activate failed: {type(exc).__name__}") from None

    logger.info("=" * 60)
    logger.info("Đã hoàn tất thiết lập 2FA")
    logger.info("=" * 60)
    return secret

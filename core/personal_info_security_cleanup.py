"""Shared Phase 1 pre-change security cleanup (login -> remove passkeys -> logout all devices)."""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from core import browser_twofa_security_cleanup as security_cleanup
from core import twofa_change_cleanup
from core.browser_session_cookies import clear_browser_cookies
from core.twofa_diagnostics import safe_twofa_diagnostic_code

logger = logging.getLogger(__name__)


def run_pre_change_security_cleanup(
    driver: Any,
    *,
    email: str,
    password: str,
    totp_secret: str = "",
    cleanup_runner: Callable[..., dict[str, object]] | None = None,
    progress: Callable[[str], None] | None = None,
    login_fn: Callable[[Any], Any] | None = None,
) -> dict[str, object]:
    """Run Login -> remove all passkeys -> logout all devices BEFORE changing 2FA/Email/Password.

    On success, browser cookies are cleared so Phase 2 starts from a fresh
    logged-out session and records a valid post-change access token + cookies.
    """
    runner = cleanup_runner or security_cleanup.run_twofa_security_cleanup
    failure_code = "browser_session_verification_failed"
    try:
        if progress is not None:
            try:
                progress("Đang đăng nhập để kiểm tra và dọn bảo mật (passkey + đăng xuất mọi thiết bị)")
            except Exception:  # noqa: BLE001
                logger.debug("Pre-change cleanup progress callback failed")

        if login_fn is not None:
            login_fn(driver)
        else:
            verified_token = twofa_change_cleanup.ensure_browser_identity(
                driver,
                email=email,
                password=password,
                totp_secret=totp_secret,
            )
            if not isinstance(verified_token, str) or not verified_token.strip():
                raise RuntimeError("browser token was not verified before pre-change cleanup")

        failure_code = "cleanup_failed"
        result = runner(
            driver,
            expected_email=email,
            password=password,
            totp_secret=totp_secret,
            resume_stage="pending",
            checkpoint=lambda _stage, _summary: None,
            progress=progress,
        )
        if not isinstance(result, dict):
            raise TypeError("pre-change security cleanup returned no result")
    except Exception as exc:  # noqa: BLE001 - fail closed before any remote credential mutation.
        logger.warning(
            "[PreChangeCleanup] thất bại trước khi đổi thông tin: code=%s exception=%s",
            failure_code,
            type(exc).__name__,
        )
        return {
            "status": "failed",
            "passkeys_removed": False,
            "logout_all_confirmed": False,
            "removed_count": 0,
            "error": failure_code,
            "diagnostic_code": failure_code,
            "retryable": failure_code == "browser_session_verification_failed",
        }

    removed_count = result.get("removed_count")
    safe_count = max(0, removed_count) if type(removed_count) is int else 0
    completed = (
        result.get("status") == "complete"
        and result.get("passkeys_removed") is True
        and result.get("logout_all_confirmed") is True
    )
    if completed:
        clear_browser_cookies(driver)
        return {
            "status": "complete",
            "passkeys_removed": True,
            "logout_all_confirmed": True,
            "removed_count": safe_count,
            "error": None,
            "retryable": False,
        }

    diagnostic_code = safe_twofa_diagnostic_code(
        result.get("diagnostic_code") or result.get("error")
    ) or "cleanup_failed"
    status = "uncertain" if result.get("status") == "uncertain" else "failed"
    return {
        "status": status,
        "passkeys_removed": result.get("passkeys_removed") is True,
        "logout_all_confirmed": False,
        "removed_count": safe_count,
        "error": diagnostic_code,
        "diagnostic_code": diagnostic_code,
        "retryable": status == "failed" and result.get("retryable") is True,
    }

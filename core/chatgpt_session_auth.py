"""ChatGPT session extraction and email re-authentication flows."""
from __future__ import annotations

import json
import logging
import random
import re
import time
from typing import Any
from urllib.parse import urlencode

from core.browser_transport import BrowserPageTransport, BrowserSessionTransport, _json_object_response
from core.humanize import delay as human_delay
from core.session import BrowserSession

logger = logging.getLogger(__name__)

_TWOFA_ACTION_URL = "https://chatgpt.com/?action=enable&factor=totp"
_TWOFA_REAUTH_MAX_ATTEMPTS = 3
_TWOFA_REAUTH_RETRY_BACKOFF_BASE_SECONDS = 5.0
_TWOFA_REAUTH_RATE_LIMIT_BACKOFF_BASE_SECONDS = 15.0
_TWOFA_REAUTH_RETRY_BACKOFF_MAX_SECONDS = 60.0


def _browser_page_transport(session):
    from core.browser_transport import BrowserPageTransport

    return BrowserPageTransport(session)



def follow_oauth_callback(
    session: BrowserSession,
    continue_url: str,
    referer: str = "https://auth.openai.com/about-you",
) -> str:
    """
    步骤12.5: 跟随 create_account 返回的 continue_url，完成 OAuth 回调。

    create_account 成功后返回的 continue_url 一般指向
        https://auth.openai.com/authorize/continue?...
    它会再 302 到
        https://chatgpt.com/api/auth/callback/openai?code=...&state=...
    回调请求会让 chatgpt.com 设置 `__Secure-next-auth.session-token` cookie，
    之后 /api/auth/session 才能返回 accessToken。

    Returns:
        重定向链最终落点 URL（一般是 chatgpt.com 站内地址）
    """
    if not continue_url:
        raise ValueError("continue_url 为空，无法完成 OAuth 回调")

    # continue_url 通常是 auth.openai.com/authorize/continue；
    # OTP 后 external_url 分支也可能直接给 chatgpt.com 回调地址。
    # 按目标域名选择导航头，避免 auth step 正确但请求头语义不一致。
    if str(continue_url).startswith("https://chatgpt.com"):
        headers = session.get_chatgpt_navigate_headers(referer=referer)
    else:
        headers = session.get_auth_navigate_headers(referer=referer)

    logger.info("[OAuth callback] Đang theo continue_url để hoàn tất callback OAuth...")
    resp = session.get(continue_url, headers=headers, allow_redirects=True)
    logger.info("[OAuth callback] Đã hoàn tất callback OAuth")
    return resp.url


def fetch_session(session: Any) -> dict:
    """
    GET https://chatgpt.com/api/auth/session
    注册成功后立刻调用，拿到 accessToken / user / account / expires。

    Returns:
        完整 session JSON，包含字段:
            - accessToken: str (Bearer token, 用于 backend-api 调用)
            - user: {id, name, email, idp, iat, mfa}
            - account: {id, planType, structure, ...}
            - expires: ISO 时间字符串
    """
    url = "https://chatgpt.com/api/auth/session"
    headers = session.get_nextauth_headers(referer="https://chatgpt.com/")

    logger.info("[Session] Đang lấy phiên ChatGPT...")
    resp = session.get(url, headers=headers)
    resp.raise_for_status()
    data = resp.json()

    if not data.get("accessToken"):
        logger.error("[Session] Phản hồi không có accessToken")
        raise RuntimeError("未拿到 accessToken，登录态可能未建立")

    user = data.get("user") or {}
    account = data.get("account") or {}
    logger.info(
        "[Session] Đã xác nhận phiên ChatGPT: plan=%s, mfa=%s",
        account.get("planType"), user.get("mfa"),
    )
    return data


def _trigger_reauth(session: BrowserSession, email: str) -> str:
    """为当前已认证 session 发起 2FA 重认证，返回 authorize URL。"""
    csrf_url = "https://chatgpt.com/api/auth/csrf"
    csrf_resp = session.get(csrf_url, headers=session.get_nextauth_headers(referer="https://chatgpt.com/"))
    csrf_resp.raise_for_status()
    csrf_data = _json_object_response(csrf_resp, action="re-auth CSRF")
    csrf_token = csrf_data.get("csrfToken")
    if not csrf_token:
        raise RuntimeError("re-auth CSRF response missing csrfToken")

    query = {
        "connection": "password",
        "login_hint": email,
        "reauth": "password",
        "max_age": "0",
        "ext-oai-did": session.device_id,
    }
    signin_url = "https://chatgpt.com/api/auth/signin/openai?" + urlencode(query)
    headers = session.get_nextauth_headers(referer="https://chatgpt.com/")
    headers["content-type"] = "application/x-www-form-urlencoded"
    headers["origin"] = "https://chatgpt.com"
    body = urlencode({
        "callbackUrl": _TWOFA_ACTION_URL,
        "csrfToken": csrf_token,
        "json": "true",
    })

    logger.info("[2FA] Đang khởi tạo xác thực lại từ phiên hiện tại...")
    response = session.post(signin_url, headers=headers, data=body)
    response.raise_for_status()
    auth_data = _json_object_response(response, action="re-auth signin")
    auth_url = auth_data.get("url")
    if not auth_url:
        raise RuntimeError("未拿到 reauth authorize URL")
    return auth_url


def _follow_reauth(session: BrowserSession, auth_url: str) -> str:
    """跟随 re-auth URL，等待认证页自身触发邮箱 OTP。"""
    headers = session.get_auth_navigate_headers(referer="https://chatgpt.com/")
    response = session.get(auth_url, headers=headers, allow_redirects=True)
    final_url = str(getattr(response, "url", "") or "")
    lower_url = final_url.lower()
    logger.info("[2FA] Trang xác thực lại OTP đã phản hồi")

    # Check for rate limit error page
    if "errorcode=rate_limit_exceeded" in lower_url or "/error?" in lower_url and "rate_limit" in lower_url:
        raise RuntimeError("re-auth rate_limit_exceeded: OpenAI giới hạn tần suất xác thực")

    if "/log-in/password" in lower_url:
        raise RuntimeError(
            "re-auth chưa vào trang email-verification mà quay về trang đăng nhập mật khẩu"
        )
    if "email-verification" not in lower_url:
        raise RuntimeError("re-auth chưa vào trang xác minh email")
    # BrowserPageTransport 会先 driver.get 再同源 fetch 一次 authorize；最后
    # 一次 authorize 触发的 OTP 邮件可能比前一步的晚到。稍等让它落地，避免
    # 调用方轮询到已被作废的上一步验证码（wrong_email_otp_code）。
    time.sleep(random.uniform(3.0, 5.0))
    return final_url


def _validate_reauth_otp(session: BrowserSession, code: str) -> str:
    """提交已保存账号的 re-auth 邮箱 OTP。"""
    url = "https://auth.openai.com/api/accounts/email-otp/validate"
    headers = session.get_auth_headers(referer="https://auth.openai.com/email-verification")
    response = session.post(url, headers=headers, data=json.dumps({"code": code}))
    response.raise_for_status()
    response_data = _json_object_response(response, action="re-auth OTP validate")
    continue_url = response_data.get("continue_url")
    if not continue_url:
        raise RuntimeError("OTP 验证响应缺少 continue_url")
    return continue_url


def _is_wrong_email_otp_error(exc: Exception) -> bool:
    """判断是否是可通过重新登录并获取新码恢复的邮箱 OTP 错误。"""
    error_text = str(exc).lower()
    return "wrong_email_otp_code" in error_text or "wrong code" in error_text


def _is_reauth_retryable_error(exc: Exception) -> bool:
    """判断 re-auth 是否应重新建立认证步骤并重新获取邮箱 OTP。"""
    if _is_wrong_email_otp_error(exc):
        return True
    try:
        if int(getattr(exc, "status_code", 0) or 0) == 429:
            return True
    except (TypeError, ValueError):
        pass
    error_text = str(exc).lower()
    if re.search(r"\bhttp\s+429\b", error_text):
        return True
    return any(
        marker in error_text
        for marker in (
            "invalid_auth_step",
            "invalid authorization step",
            "rate_limit_exceeded",
            "rate limit exceeded",
            "未进入 email-verification",
            "waiting for new otp",
            "response is not json",
            "response is not a json object",
            "missing csrftoken",
            "missing csrf token",
            "timeout",
            "timed out",
        )
    )


def _is_reauth_rate_limit_error(exc: Exception) -> bool:
    """Return whether the auth provider explicitly rate-limited the retry."""
    error_text = str(exc).lower()
    return "rate_limit_exceeded" in error_text or "rate limit exceeded" in error_text


def _reauth_retry_backoff_seconds(exc: Exception, attempt: int) -> float:
    """Calculate the bounded delay before the next re-auth attempt."""
    if attempt < 1:
        raise ValueError("attempt must be at least 1")
    base = (
        _TWOFA_REAUTH_RATE_LIMIT_BACKOFF_BASE_SECONDS
        if _is_reauth_rate_limit_error(exc)
        else _TWOFA_REAUTH_RETRY_BACKOFF_BASE_SECONDS
    )
    return min(base * (2 ** (attempt - 1)), _TWOFA_REAUTH_RETRY_BACKOFF_MAX_SECONDS)


def _reset_reauth_context(session: Any) -> None:
    """Return the live session to ChatGPT before starting a fresh auth step."""
    navigate = getattr(session, "navigate", None)
    if callable(navigate):
        navigate("https://chatgpt.com/")
        return

    headers = session.get_chatgpt_navigate_headers(referer="https://chatgpt.com/")
    response = session.get(
        "https://chatgpt.com/",
        headers=headers,
        allow_redirects=True,
    )
    response.raise_for_status()


def _resend_reauth_otp(session: Any) -> None:
    """Ask auth.openai.com for a fresh OTP after a failed re-auth attempt."""
    from core.openai_auth import send_email_otp

    send_email_otp(
        session,
        referer="https://auth.openai.com/email-verification",
    )


def _exchange_new_token(
    session: BrowserSession,
    continue_url: str,
    *,
    expected_email: str | None = None,
) -> str:
    """完成 re-auth 回调并取回带新认证时间的 access token。"""
    headers = session.get_auth_navigate_headers(referer="https://auth.openai.com/email-verification")
    session.get(continue_url, headers=headers, allow_redirects=True)
    session_info = fetch_session(session)
    if expected_email is not None:
        from core.personal_info_codex import _matches_identity

        _matches_identity(session_info, expected_email)
    logger.info("[2FA] Xác thực lại thành công; làm mới accessToken")
    return session_info["accessToken"]


def reauth_login_after_session_timeout(session, email: str, *, max_attempts: int = 2) -> None:
    """session 未签发 accessToken 时，用 2FA 同款 re-auth 邮箱 OTP 重新登录。

    此时 auth.openai.com 已有本轮注册留下的登录 cookie，connection=password +
    login_hint 发起 re-auth，auth.openai.com 自己进入 email-verification 并发送
    邮箱 OTP；校验通过后让浏览器真实导航 callback 重建 chatgpt.com session。
    只做登录，不 enroll TOTP——注册流程随后会自己执行 2FA 设置。
    """
    if not callable(getattr(session, "get_auth_headers", None)) and callable(
        getattr(session, "execute_async_script", None),
    ):
        session = _browser_page_transport(session)
    from core.email_provider import (
        acknowledge_verification_code,
        snapshot_verification_code,
        wait_for_otp,
    )

    previous_submitted_otp = None
    continue_url = None
    for attempt in range(1, max(1, int(max_attempts)) + 1):
        before_code = (
            snapshot_verification_code(email, stage="registration_reauth_otp")
            or previous_submitted_otp
        )
        otp_after_ts = time.time()
        current_otp = None
        try:
            logger.info(
                "[2FA][Khôi phục phiên] Bắt đầu đăng nhập lại (lần %s/%s)",
                attempt,
                max_attempts,
            )
            auth_url = _trigger_reauth(session, email)
            human_delay("api")
            _follow_reauth(session, auth_url)
            human_delay("navigate")
            if attempt > 1:
                # 上一次提交失败会令 auth step 失效；重建认证页后主动请求新验证码。
                _resend_reauth_otp(session)
            logger.info(
                "[2FA][Khôi phục phiên] Đang chờ OTP email xác thực lại (lần %s/%s)",
                attempt,
                max_attempts,
            )
            current_otp = wait_for_otp(
                email,
                after_ts=otp_after_ts,
                before_code=before_code,
                stage="registration_reauth_email_otp",
            )
            human_delay("otp_input")
            continue_url = _validate_reauth_otp(session, current_otp)
            acknowledge_verification_code(
                email,
                current_otp,
                stage="registration_reauth_email_otp",
            )
            logger.info("[2FA][Khôi phục phiên] OTP xác thực lại hợp lệ; đang điều hướng callback để dựng lại phiên")
            break
        except Exception as exc:
            if not _is_reauth_retryable_error(exc) or attempt >= max_attempts:
                raise
            if current_otp:
                previous_submitted_otp = current_otp
            backoff = _reauth_retry_backoff_seconds(exc, attempt)
            logger.warning(
                "[2FA][Khôi phục phiên] Xác thực lại thất bại (lần %s/%s); sẽ dựng lại xác thực và lấy mã mới sau %.1fs: %s",
                attempt,
                max_attempts,
                backoff,
                type(exc).__name__,
            )
            try:
                _reset_reauth_context(session)
            except Exception as reset_exc:  # noqa: BLE001
                logger.warning(
                    "[2FA][Khôi phục phiên] Không thể đặt lại phiên để thử lại: %s",
                    type(reset_exc).__name__,
                )
            human_delay(
                "api",
                minimum=backoff,
                maximum=min(backoff * 1.25, _TWOFA_REAUTH_RETRY_BACKOFF_MAX_SECONDS),
            )
            continue
    if not continue_url:
        raise RuntimeError("Xác thực lại không trả về continue_url")
    # callback 的 Set-Cookie 只有真实导航链才会写入（页面内 fetch 不建立
    # chatgpt.com session），必须让浏览器走完整个重定向。
    navigate = getattr(session, "navigate", None)
    if callable(navigate):
        navigate(continue_url)
    else:
        session.get(continue_url, allow_redirects=True)
    human_delay("navigate")

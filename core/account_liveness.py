"""已注册账号查活：优先复用已有 AT 预热后走 reauth OTP，成功刷新 AT 即视为正常。"""
import json
import logging
import threading
import time
import uuid
from pathlib import Path

from core import db
from core.chatgpt_session_auth import (
    _follow_reauth,
    _trigger_reauth,
    _validate_reauth_otp,
    fetch_session,
    follow_oauth_callback,
)
from core.chatgpt_auth import get_csrf_token, signin_openai
from core.codex_login_credentials import generate_totp_code
from core.codex_oauth import (
    _account_registration_password,
    _account_totp_code,
    _account_totp_secret,
)
from core.email_provider import wait_for_otp
from core.humanize import delay as human_delay
from core.openai_auth import (
    AccountUnusableError,
    EmailOtpInvalidError,
    account_unusable_message,
    detect_account_unusable_text,
    follow_authorize,
    send_email_otp,
    validate_email_otp,
)
from core.session import BrowserSession
from core.time_utils import local_now

logger = logging.getLogger(__name__)
_LOG_DIR = Path(__file__).resolve().parent.parent / "注册日志"
_RUNNING: set[str] = set()
_RUNNING_LOCK = threading.Lock()

# 查活网络预检失败（403/429/代理/超时等）多为出口 IP 被 CF 标记或代理池抖动，
# 视为可换新 IP 重试；账号本身问题（废号/邮箱错误等）不重试。
_RETRYABLE_NETWORK_HINTS = (
    "403", "429", "502", "503", "504",
    "proxy", "socks", "timeout", "timed out",
    "connection", "closed", "reset",
)

_SESSION_FINGERPRINT_KEYS = {
    "device_id",
    "sentinel_sid",
    "oai_session_id",
    "auth_session_logging_id",
    "datadog_trace_id",
    "datadog_parent_id",
    "react_listening_key",
    "react_container_key",
    "react_resources_key",
}


def _is_retryable_network_error(exc: BaseException) -> bool:
    if isinstance(exc, AccountUnusableError):
        return False
    text = str(exc or "").lower()
    if "403" in text:
        # 403 是出口 IP 被 Cloudflare 拦截，对同一出口是确定性的：重试同一 IP
        # 只会加深该出口的封禁评分（连坐后续账号），应立即失败交给上层换 IP。
        return False
    return any(h in text for h in _RETRYABLE_NETWORK_HINTS)


def _new_fingerprint_pinned_session(
    email: str,
    proxy: str | None,
    fingerprint_state: dict | None = None,
) -> BrowserSession:
    """创建一次查活尝试的稳定身份；切换出口时只复用画像，不复用 Cookie。"""
    state = fingerprint_state if fingerprint_state is not None else {}
    identity = str(email or "").strip().lower()
    fingerprint_seed = str(state.get("fingerprint_seed") or "").strip()
    if not fingerprint_seed:
        fingerprint_seed = f"live-check:{identity}:{uuid.uuid4()}"
        state["fingerprint_seed"] = fingerprint_seed
    saved_profile = state.get("browser_profile")
    session = BrowserSession(
        proxy=proxy,
        detect_exit_geo=not bool(saved_profile),
        browser_profile=dict(saved_profile) if isinstance(saved_profile, dict) else None,
        fingerprint_seed=fingerprint_seed,
        device_id=state.get("device_id"),
        auth_session_logging_id=state.get("auth_session_logging_id"),
        oai_session_id=state.get("oai_session_id"),
        sentinel_sid=state.get("sentinel_sid"),
    )
    for key in ("device_id", "auth_session_logging_id", "oai_session_id", "sentinel_sid"):
        state.setdefault(key, str(getattr(session, key, "") or ""))
    if not saved_profile:
        generated_profile = getattr(session, "browser_profile", None)
        if isinstance(generated_profile, dict):
            state["browser_profile"] = dict(generated_profile)
    return session


def _network_preflight_with_retry(
    email: str,
    proxy: str | None,
    max_attempts: int = 4,
    fingerprint_state: dict | None = None,
) -> tuple[BrowserSession, str]:
    """CSRF → Signin 预检；临时网络错误重建会话，保留任务级画像。"""
    session: BrowserSession | None = None
    last_exc: BaseException | None = None
    state = fingerprint_state if fingerprint_state is not None else {}
    for attempt in range(1, max_attempts + 1):
        if session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001, S110
                pass
        session = _new_fingerprint_pinned_session(email, proxy, state)
        logger.info(
            "[Kiểm tra hoạt động] Đã tạo phiên：proxy=%s device_id=%s（kiểm tra mạng trước ở lần thử %s/%s hiện tại）",
            session.proxy or "proxy cấu hình hoặc kết nối trực tiếp", session.device_id, attempt, max_attempts,
        )
        logger.info("[Kiểm tra hoạt động] Tóm tắt dấu vân tay：%s", session.fingerprint_summary_text())
        try:
            csrf = get_csrf_token(session)
            authorize_url = signin_openai(session, csrf, email)
            return session, authorize_url
        except Exception as exc:
            last_exc = exc
            if attempt >= max_attempts or not _is_retryable_network_error(exc):
                try:
                    session.close()
                except Exception:  # noqa: BLE001, S110
                    pass
                raise
            logger.warning(
                "[Kiểm tra hoạt động] Kiểm tra mạng trước không thành công（%s/%s），tạo lại phiên rồi thử lại：%s",
                attempt, max_attempts, str(exc)[:200],
            )
            time.sleep(2)
    raise RuntimeError(f"网络预检多次失败：{last_exc}")


def _now() -> str:
    return local_now().isoformat(timespec="seconds")


def _safe_fingerprint_for_account(session: BrowserSession) -> dict:
    """账号里只记录运行环境画像，不保存会话/设备标识。"""
    fp = session.fingerprint_summary()
    return {k: v for k, v in fp.items() if k not in _SESSION_FINGERPRINT_KEYS}


def _safe_fingerprint_text_for_account(session: BrowserSession) -> str:
    fp = _safe_fingerprint_for_account(session)
    parts = [
        f"proxy={BrowserSession._short_value(fp.get('proxy') or 'direct', 36)}",
        f"ua={BrowserSession._short_value(fp.get('user_agent'), 72)}",
        f"lang={fp.get('accept_language')}",
        f"tz={fp.get('timezone_iana')}({fp.get('timezone_offset_minutes')})",
        f"screen={fp.get('screen_width')}x{fp.get('screen_height')}@{fp.get('device_pixel_ratio')}",
        f"cpu={fp.get('hardware_concurrency')}",
        f"mem={fp.get('device_memory')}",
        f"geo={fp.get('geo_country') or '?'}:{fp.get('geo_city') or '?'}",
    ]
    return " ".join(parts)


def _extract_continue_url(result: dict | None) -> str:
    if not isinstance(result, dict):
        return ""
    page = result.get("page") or {}
    page = page if isinstance(page, dict) else {}
    return str(
        result.get("continue_url")
        or result.get("external_url")
        or result.get("url")
        or page.get("continue_url")
        or page.get("external_url")
        or page.get("url")
        or ""
    ).strip()


def _extract_factor_id(result: dict | None, continue_url: str) -> str:
    if isinstance(result, dict):
        page = result.get("page") or {}
        page = page if isinstance(page, dict) else {}
        payload = page.get("payload") or {}
        if isinstance(payload, dict):
            factor_id = str(payload.get("factor_id") or "").strip()
            if factor_id:
                return factor_id
        if isinstance(page.get("payload"), dict):
            factor_id = str(page["payload"].get("factor_id") or "").strip()
            if factor_id:
                return factor_id
    if "/mfa-challenge/" in continue_url:
        return continue_url.rstrip("/").rsplit("/", 1)[-1]
    return ""


def _password_verify(session: BrowserSession, password: str) -> dict:
    from core.openai_auth import build_sentinel_header, request_sentinel_token

    sentinel_resp = request_sentinel_token(session, "password_verify")
    sentinel_header, so_header = build_sentinel_header(session, sentinel_resp, "password_verify")
    headers = session.get_auth_headers(referer="https://auth.openai.com/log-in/password")
    headers["openai-sentinel-token"] = sentinel_header
    if so_header:
        headers["openai-sentinel-so-token"] = so_header
    resp = session.post(
        "https://auth.openai.com/api/accounts/password/verify",
        headers=headers,
        data=json.dumps({"password": password}),
        allow_redirects=False,
    )
    resp.raise_for_status()
    return resp.json()


def _mfa_issue_challenge(session: BrowserSession, factor_id: str) -> dict:
    headers = session.get_auth_headers(referer="https://auth.openai.com/mfa-challenge")
    headers.pop("openai-sentinel-token", None)
    headers.pop("openai-sentinel-so-token", None)
    resp = session.post(
        "https://auth.openai.com/api/accounts/mfa/issue_challenge",
        headers=headers,
        data=json.dumps({"id": factor_id, "type": "totp", "force_fresh_challenge": False}),
        allow_redirects=False,
    )
    resp.raise_for_status()
    return resp.json()


def _mfa_verify(session: BrowserSession, factor_id: str, code: str) -> dict:
    headers = session.get_auth_headers(referer="https://auth.openai.com/mfa-challenge")
    headers.pop("openai-sentinel-token", None)
    headers.pop("openai-sentinel-so-token", None)
    resp = session.post(
        "https://auth.openai.com/api/accounts/mfa/verify",
        headers=headers,
        data=json.dumps({"id": factor_id, "type": "totp", "code": code}),
        allow_redirects=False,
    )
    resp.raise_for_status()
    return resp.json()


def _follow_continue_and_fetch(session: BrowserSession, continue_url: str, *, referer: str) -> dict:
    follow_oauth_callback(session, continue_url, referer=referer)
    return fetch_session(session)


def _stored_access_token(email: str) -> str:
    """读取本地账号已有 AT，用于先预热登录态再走稳定的 reauth 链。"""
    try:
        account = db.get_account_by_email(email)
        return str((account or {}).get("access_token") or "").strip()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[Kiểm tra hoạt động] Đọc accessToken hiện có không thành công，chuyển sang luồng đăng nhập dự phòng：%s: %s", type(exc).__name__, exc)
        return ""


def _clear_optional_bootstrap_circuit(session: BrowserSession) -> None:
    """清理可选登录态预热造成的本地熔断，不影响后续正式认证请求。

    authenticated_bootstrap 是 best-effort 预热，其中个别旧接口返回 403 不等于
    reauth 链不可用；BrowserSession 的通用熔断器若保留该状态，会直接拦截后续
    `/api/auth/csrf`，导致稳定的 2FA 链也无法开始。
    """
    reset = getattr(session, "reset_circuit_breaker", None)
    if callable(reset):
        reset()
        return
    if getattr(session, "blocked_until", 0.0):
        session.blocked_until = 0.0
        session.blocked_reason = ""


def _warm_authenticated_session(session: BrowserSession, access_token: str) -> None:
    """复用 2FA 已验证的登录态预热流程。预热失败不直接判定账号死亡。"""
    if not access_token:
        return
    from core.chatgpt_bootstrap import authenticated_bootstrap

    try:
        logger.info("[Kiểm tra hoạt động] Dùng accessToken hiện có để khởi động trạng thái đăng nhập...")
        authenticated_bootstrap(session, access_token, strict=False)
        logger.info("[Kiểm tra hoạt động] accessToken đã khởi động xong trạng thái đăng nhập，tiếp tục với reauth OTP")
    except Exception as exc:  # noqa: BLE001
        # strict=False 已经会吞掉大部分单接口错误；这里仅兜住初始化异常。
        logger.warning("[Kiểm tra hoạt động] accessToken không khởi động được trạng thái đăng nhập，tiếp tục với reauth OTP：%s: %s", type(exc).__name__, str(exc)[:180])
    finally:
        _clear_optional_bootstrap_circuit(session)


def _exception_response_text(exc: BaseException) -> str:
    response = getattr(exc, "response", None)
    return str(getattr(response, "text", "") or "")


def _exception_status_code(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    try:
        status = int(getattr(response, "status_code", 0) or 0)
    except (TypeError, ValueError):
        return None
    return status or None


def _validate_reauth_with_retry(
    session: BrowserSession,
    email: str,
    otp_after_ts: float,
    max_otp_attempts: int = 3,
    email_source: str | None = None,
) -> str:
    """提交 reauth OTP；验证码错误时重新发送并重新取码。"""
    current_otp: str | None = None
    last_exc: Exception | None = None
    for attempt in range(1, max_otp_attempts + 1):
        try:
            if current_otp is None:
                logger.info("[Kiểm tra hoạt động] Đang chờ mã xác thực lại OTP：%s（lần thử %s/%s hiện tại）", email, attempt, max_otp_attempts)
                current_otp = wait_for_otp(
                    email,
                    after_ts=otp_after_ts,
                    email_source=email_source,
                )
            human_delay("otp_input")
            continue_url = _validate_reauth_otp(session, current_otp)
            if not continue_url:
                raise RuntimeError("重认证 OTP 验证响应缺少 continue_url")
            return str(continue_url)
        except AccountUnusableError:
            raise
        except Exception as exc:
            last_exc = exc
            body = _exception_response_text(exc)
            dead_code = detect_account_unusable_text(body) or detect_account_unusable_text(str(exc))
            if dead_code:
                raise AccountUnusableError(
                    f"账号已废弃（{dead_code}），邮箱不可再用",
                    error_code=dead_code,
                ) from exc

            status = _exception_status_code(exc)
            # reauth validate 的 403 可能是 Cloudflare/出口拦截；不要在同一已熔断
            # 会话上反复发送 OTP，交给上层的直连兜底处理。
            retryable_otp = status in (400, 401, 422)
            if attempt >= max_otp_attempts or not retryable_otp:
                raise
            logger.warning(
                "[Kiểm tra hoạt động] Mã xác thực lại OTP không hợp lệ/đã hết hạn，gửi lại rồi lấy mã mới（%s/%s）：%s",
                attempt,
                max_otp_attempts,
                str(exc)[:180],
            )
            send_email_otp(session)
            otp_after_ts = time.time()
            current_otp = None
            time.sleep(1)
    raise last_exc if last_exc else RuntimeError("重认证 OTP 验证失败")


def _login_via_reauth(
    session: BrowserSession,
    email: str,
    otp_after_ts: float,
    email_source: str | None = None,
) -> dict:
    """按 2FA 已验证链路重新认证并刷新 ChatGPT session。"""
    auth_url = _trigger_reauth(session, email)
    logger.info("[Kiểm tra hoạt động] reauth authorize URL đã được lấy")
    human_delay("api")
    final_url = _follow_reauth(session, auth_url)
    dead_code = detect_account_unusable_text(final_url)
    if dead_code:
        raise AccountUnusableError(f"账号已废弃（{dead_code}）", error_code=dead_code)
    human_delay("navigate")
    logger.info("[Kiểm tra hoạt động] Đã truy cập reauth authorize URL，bắt đầu chờ email chứa mã OTP")
    continue_url = _validate_reauth_with_retry(
        session,
        email,
        otp_after_ts,
        email_source=email_source,
    )
    logger.info("[Kiểm tra hoạt động] reauth OTP đã được xác minh，bắt đầu đổi lấy token")
    human_delay("api")
    return _follow_continue_and_fetch(
        session,
        continue_url,
        referer="https://auth.openai.com/email-verification",
    )


def _login_via_email_otp(
    session: BrowserSession,
    email: str,
    otp_after_ts: float,
    email_source: str | None = None,
) -> dict:
    """完成邮箱 OTP 登录，并跟随 OAuth callback 后拉取 ChatGPT session。"""
    validate_result = _validate_with_retry(
        session,
        email,
        otp_after_ts,
        email_source=email_source,
    )
    page = validate_result.get("page") if isinstance(validate_result, dict) else {}
    page = page if isinstance(page, dict) else {}
    page_type = str(page.get("type") or "")
    continue_url = _extract_continue_url(validate_result)
    if not continue_url:
        raise RuntimeError(f"OTP 登录成功但没有 OAuth continue_url: {validate_result}")
    if "about-you" in str(continue_url) or page_type in {"about_you", "about-you"}:
        raise RuntimeError(f"该邮箱登录后进入资料页，疑似不是完整已注册账号: page_type={page_type}, continue_url={continue_url}")
    logger.info("[Kiểm tra hoạt động] Mã email OTP đã được xác minh，bắt đầu truy cập OAuth callback")
    return _follow_continue_and_fetch(session, continue_url, referer="https://auth.openai.com/email-verification")


def _login_via_password_or_otp(
    session: BrowserSession,
    email: str,
    otp_after_ts: float,
    email_source: str | None = None,
    *,
    password: str | None = None,
    totp_secret: str | None = None,
) -> dict:
    """优先密码登录；如进入 MFA challenge 则自动用 TOTP 完成。"""
    password = str(password or "").strip() or _account_registration_password(email)
    if not password:
        logger.info("[Kiểm tra hoạt động] Không tìm thấy mật khẩu đăng ký，tiếp tục dùng email chứa mã OTP：%s", email)
        return _login_via_email_otp(
            session,
            email,
            otp_after_ts,
            email_source=email_source,
        )

    logger.info("[Kiểm tra hoạt động] Tài khoản có mật khẩu，ưu tiên đăng nhập bằng mật khẩu：%s", email)
    password_result = _password_verify(session, password)
    continue_url = _extract_continue_url(password_result)
    page = password_result.get("page") if isinstance(password_result, dict) else {}
    page = page if isinstance(page, dict) else {}
    page_type = str(page.get("type") or "")

    if "/mfa-challenge/" in continue_url or page_type == "mfa_challenge":
        factor_id = _extract_factor_id(password_result, continue_url)
        secret = str(totp_secret or "").strip() or _account_totp_secret(email)
        if not factor_id:
            raise RuntimeError(f"密码登录后进入 MFA 但未拿到 factor_id: {password_result}")
        if not secret:
            raise RuntimeError(f"密码登录后进入 MFA，但账号没有 totp_secret：{email}")
        logger.info("[Kiểm tra hoạt động] Đã sang bước MFA challenge，bắt đầu gửi TOTP：%s", email)
        _mfa_issue_challenge(session, factor_id)
        code = generate_totp_code(secret) if totp_secret else _account_totp_code(email)
        if not code:
            raise RuntimeError(f"无法生成 TOTP 验证码：{email}")
        mfa_result = _mfa_verify(session, factor_id, code)
        mfa_continue_url = _extract_continue_url(mfa_result) or continue_url
        if not mfa_continue_url:
            raise RuntimeError(f"MFA 验证成功但没有 continue_url: {mfa_result}")
        return _follow_continue_and_fetch(
            session,
            mfa_continue_url,
            referer=f"https://auth.openai.com/mfa-challenge/{factor_id}",
        )

    if "email-verification" in continue_url or page_type in {"email_verification", "email_otp_send"}:
        logger.info("[Kiểm tra hoạt động] Sau khi đăng nhập bằng mật khẩu vẫn cần mã email OTP，tiếp tục xác minh email：%s", email)
        return _login_via_email_otp(
            session,
            email,
            otp_after_ts,
            email_source=email_source,
        )

    if continue_url:
        logger.info("[Kiểm tra hoạt động] Đăng nhập bằng mật khẩu trả về ngay URL callback，tiếp tục hoàn tất callback：%s", email)
        return _follow_continue_and_fetch(session, continue_url, referer="https://auth.openai.com/log-in/password")

    raise RuntimeError(f"密码登录成功但没有可用 continue_url: {password_result}")


def login_account_via_oauth(
    email: str,
    password: str,
    totp_secret: str,
    *,
    proxy: str | None = None,
    email_source: str | None = None,
) -> dict:
    """Authenticate with the supplied credentials and return a fresh ChatGPT session."""
    email = str(email or "").strip()
    password = str(password or "")
    totp_secret = str(totp_secret or "").strip()
    if not email or not password or not totp_secret:
        raise ValueError("OAuth login requires email, password, and TOTP secret")

    session: BrowserSession | None = None
    try:
        session, authorize_url = _network_preflight_with_retry(
            email,
            proxy,
            fingerprint_state={"route": "oauth"},
        )

        human_delay("navigate")
        otp_after_ts = time.time()
        final_url = follow_authorize(session, authorize_url)
        dead_code = detect_account_unusable_text(final_url)
        if dead_code:
            raise AccountUnusableError(
                f"账号已废弃（{dead_code}）",
                error_code=dead_code,
            )
        session_info = _login_via_password_or_otp(
            session,
            email,
            otp_after_ts,
            email_source=email_source,
            password=password,
            totp_secret=totp_secret,
        )
        access_token = str(session_info.get("accessToken") or "").strip()
        if not access_token:
            raise RuntimeError("OAuth login completed without accessToken")
        return {
            "ok": True,
            "access_token": access_token,
            "session": session_info,
        }
    finally:
        if session is not None:
            try:
                session.session.close()
            except Exception:  # noqa: BLE001, S110
                pass


def log_path(email: str) -> Path:
    safe = str(email or "").replace("/", "_").replace("\\", "_").replace(":", "_")
    return _LOG_DIR / f"live-check-{safe}.log"


def is_checking(email: str) -> bool:
    key = str(email or "").strip().lower()
    with _RUNNING_LOCK:
        return key in _RUNNING


def _validate_with_retry(
    session: BrowserSession,
    email: str,
    otp_after_ts: float,
    max_otp_attempts: int = 3,
    email_source: str | None = None,
) -> dict:
    current_otp = None
    previous_submitted_otp = None
    last_exc: Exception | None = None
    for attempt in range(1, max_otp_attempts + 1):
        try:
            if current_otp is None:
                logger.info("[Kiểm tra hoạt động] Đang chờ mã đăng nhập OTP：%s（lần thử %s/%s hiện tại）", email, attempt, max_otp_attempts)
                wait_kwargs = {"after_ts": otp_after_ts}
                if previous_submitted_otp:
                    wait_kwargs["before_code"] = previous_submitted_otp
                current_otp = wait_for_otp(email, **wait_kwargs)
            result = validate_email_otp(session, current_otp, sentinel_header=None, so_header=None)
            return result
        except EmailOtpInvalidError as exc:
            last_exc = exc
            if attempt >= max_otp_attempts:
                break
            logger.warning("[Kiểm tra hoạt động] OTP không hợp lệ/đã hết hạn，gửi lại rồi lấy mã mới：%s", str(exc)[:180])
            previous_submitted_otp = current_otp
            send_email_otp(session)
            # 以“重新发送请求完成后”为新基准，避免刚刚失败的上一封旧码再次被 after 容忍窗口命中。
            otp_after_ts = time.time()
            current_otp = None
            time.sleep(1)
        except Exception as exc:
            # 提交 OTP 后的网络抖动（连接断开/超时/代理波动）：同一会话重发验证码再验证一次。
            if attempt >= max_otp_attempts or not _is_retryable_network_error(exc):
                raise
            last_exc = exc
            logger.warning("[Kiểm tra hoạt động] OTP gặp lỗi mạng tạm thời khi xác minh，gửi lại rồi lấy mã mới（%s/%s）：%s", attempt, max_otp_attempts, str(exc)[:180])
            send_email_otp(session)
            previous_submitted_otp = current_otp
            otp_after_ts = time.time()
            current_otp = None
            time.sleep(1)
    raise last_exc if last_exc else RuntimeError("OTP 验证失败")


def check_account_liveness(
    email: str,
    proxy: str | None = None,
    *,
    clear_log: bool = True,
    email_source: str | None = None,
    fingerprint_state: dict | None = None,
) -> dict:
    """
    重新登录账号并刷新最新 accessToken。

    返回：
      {
        ok: bool,
        status: live/deactivated/failed,
        access_token: str?,
        session: dict?,
        checked_at: ISO,
        error: str?
      }
    """
    email = str(email or "").strip()
    if not email:
        raise ValueError("email 不能为空")

    from core.rotating_proxy_runtime import (
        LIVE_CHECK_PROXY_SCOPE,
        release_rotating_proxy,
        resolve_rotating_proxy,
    )

    requested_proxy = proxy
    proxy = resolve_rotating_proxy(proxy, scope=LIVE_CHECK_PROXY_SCOPE)
    rotating_proxy = proxy if requested_proxy is None else None

    checked_at = _now()
    key = email.lower()
    route_fingerprint_state = fingerprint_state if fingerprint_state is not None else {}
    path = log_path(email)
    path.parent.mkdir(parents=True, exist_ok=True)
    if clear_log:
        path.write_text("", encoding="utf-8")

    fh: logging.FileHandler | None = None
    session: BrowserSession | None = None
    root_logger = logging.getLogger()
    thread_name = threading.current_thread().name
    with _RUNNING_LOCK:
        _RUNNING.add(key)
    try:
        fh = logging.FileHandler(str(path), encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(message)s",
            datefmt="%H:%M:%S",
        ))
        fh.addFilter(lambda record: record.threadName == thread_name)
        root_logger.addHandler(fh)

        logger.info("[Kiểm tra hoạt động] Tệp nhật ký：%s", path)
        logger.info("[Kiểm tra hoạt động] Bắt đầu đăng nhập lại：%s", email)
        existing_access_token = _stored_access_token(email)
        has_totp = bool(_account_totp_secret(email))
        if existing_access_token and not has_totp:
            # 2FA 设置流程已经验证：先用已有 AT 预热 ChatGPT 登录态，再走
            # reauth → 邮箱 OTP → callback。该链路不依赖容易被 CF 拦截的
            # /api/auth/providers。已开启 TOTP 的账号保留密码 → MFA 路径，
            # 避免把 MFA challenge 误当成邮箱 OTP 页面。
            logger.info("[Kiểm tra hoạt động] Luồng：Khởi động trạng thái đăng nhập → CSRF → Reauth Signin → Authorize → Email OTP → OAuth callback → Session/AT")
            session = _new_fingerprint_pinned_session(
                email,
                proxy,
                route_fingerprint_state,
            )
            logger.info(
                "[Kiểm tra hoạt động] Đã tạo phiên：proxy=%s device_id=%s（dùng lại luồng 2FA đã được xác nhận ổn định）",
                session.proxy or "kết nối trực tiếp hoặc proxy cấu hình",
                session.device_id,
            )
            logger.info("[Kiểm tra hoạt động] Tóm tắt dấu vân tay：%s", session.fingerprint_summary_text())
            _warm_authenticated_session(session, existing_access_token)
            human_delay("navigate")
            session_info = _login_via_reauth(
                session,
                email,
                time.time(),
                email_source=email_source,
            )
        else:
            # 兼容没有本地 AT 或已开启 TOTP 的记录。providers 不是 signin 的
            # 前置依赖，备用链只执行 CSRF → Signin，避免在 providers 403 时提前终止。
            logger.info("[Kiểm tra hoạt động] Luồng：CSRF → Signin → Authorize → Mật khẩu/email OTP → MFA(nếu có) → OAuth callback → Session/AT")
            session, authorize_url = _network_preflight_with_retry(
                email,
                proxy,
                fingerprint_state=route_fingerprint_state,
            )

            otp_after_ts = time.time()
            final_url = follow_authorize(session, authorize_url)
            dead_code = detect_account_unusable_text(final_url)
            if dead_code:
                return {"ok": False, "status": "deactivated", "checked_at": checked_at, "error": dead_code}

            session_info = _login_via_password_or_otp(
                session,
                email,
                otp_after_ts,
                email_source=email_source,
            )
        access_token = str(session_info.get("accessToken") or "")
        if not access_token:
            raise RuntimeError("重新登录后未拿到 accessToken")

        user = session_info.get("user") or {}
        account = session_info.get("account") or {}
        logger.info("[Kiểm tra hoạt động] Hoạt động bình thường：%s user_id=%s plan=%s", email, user.get("id"), account.get("planType"))
        fp = _safe_fingerprint_for_account(session)
        return {
            "ok": True,
            "status": "live",
            "checked_at": checked_at,
            "access_token": access_token,
            "session": session_info,
            "proxy_used": session.proxy or None,
            "fingerprint": fp,
            "fingerprint_text": _safe_fingerprint_text_for_account(session),
        }
    except AccountUnusableError as exc:
        code = getattr(exc, "error_code", "") or detect_account_unusable_text(str(exc)) or "account_deactivated"
        message = account_unusable_message(code)
        logger.warning("[Kiểm tra hoạt động] %s：%s %s", message, email, code)
        return {"ok": False, "status": "deactivated", "checked_at": checked_at, "error": message}
    except Exception as exc:  # noqa: BLE001
        code = detect_account_unusable_text(_exception_response_text(exc)) or detect_account_unusable_text(str(exc))
        if code:
            message = account_unusable_message(code)
            logger.warning("[Kiểm tra hoạt động] %s：%s %s", message, email, code)
            return {"ok": False, "status": "deactivated", "checked_at": checked_at, "error": message}
        logger.warning("[Kiểm tra hoạt động] Thất bại：%s %s: %s", email, type(exc).__name__, str(exc)[:260])
        return {"ok": False, "status": "failed", "checked_at": checked_at, "error": f"{type(exc).__name__}: {str(exc)[:500]}"}
    finally:
        try:
            logger.info("[Kiểm tra hoạt động] Kết thúc：%s", email)
            if session is not None:
                try:
                    session.session.close()
                except Exception:  # noqa: BLE001, S110
                    pass
            if fh is not None:
                root_logger.removeHandler(fh)
                fh.close()
        finally:
            with _RUNNING_LOCK:
                _RUNNING.discard(key)
        if rotating_proxy is not None:
            release_rotating_proxy(
                scope=LIVE_CHECK_PROXY_SCOPE,
                proxy_url=rotating_proxy,
            )

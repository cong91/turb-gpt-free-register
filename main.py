"""
ChatGPT 协议注册全流程入口
串联 12 个步骤，自动完成 ChatGPT 账号注册
"""
# ai-note: Protocol registration stays in this entrypoint for this pass. Moving
# it out of the CLI/batch orchestration is deferred to avoid broad import/test
# churn while the owned 2FA persistence lifecycle is being stabilized.
import argparse
import logging
import sys
import time
import uuid
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from config import REGISTER_EMAIL, REGISTER_NAME  # 这两个一般不在 WebUI 改
from config import email as _email_cfg
from config import openai_protocol as _protocol_cfg
from config import roxybrowser as _roxy_cfg

# 可热改的，按模块属性方式读
from config import twofa as _twofa_cfg
from core import account_persistence, db
from core.account_archive import create_batch_archive_dir
from core.chatgpt_session_auth import fetch_session, follow_oauth_callback
from core.twofa_setup import setup_2fa
from core.browser_registry import run_registered_registration
from core.chatgpt_auth import get_csrf_token, get_providers, signin_openai
from core.email_provider import wait_for_otp
from core.humanize import delay as human_delay
from core.name_samples import random_display_name
from core.openai_auth import (
    EmailOtpInvalidError,
    build_sentinel_header,
    create_account,
    follow_authorize,
    navigate_about_you,
    network_preflight,
    request_sentinel_token,
    send_email_otp,
    validate_email_otp,
)
from core.profile_utils import generate_random_birthday
from core.session import BrowserSession

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

_FINALIZE_SESSION_MAX_ATTEMPTS = 5
_FINALIZE_SESSION_BACKOFF_BASE = 2.0


def configure_logging(verbose: bool = False) -> None:
    """配置 CLI 日志：默认简洁，--verbose 时显示完整步骤细节。"""
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for handler in root.handlers:
        handler.setLevel(logging.DEBUG if verbose else logging.INFO)

    if verbose:
        logging.getLogger("core").setLevel(logging.DEBUG)
        return

    logging.getLogger("core").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)


def _is_success(result: dict) -> bool:
    """判断单次注册结果是否成功，集中收敛批量统计规则。"""
    return isinstance(result, dict) and bool(result.get("success"))


def _finalize_registration_session(
    session: BrowserSession,
    continue_url: str,
    email: str,
    callback_referer: str = "https://auth.openai.com/about-you",
) -> tuple[dict, str]:
    """
    完成 OAuth 回调并拉取 accessToken。

    create_account 返回只代表创建接口通过，真正可用必须等 chatgpt.com
    写入登录态 cookie 且 /api/auth/session 返回 accessToken。
    """
    if not continue_url:
        raise RuntimeError("create_account 响应缺少 continue_url，无法完成 OAuth 回调")

    last_exc: Exception | None = None
    for attempt in range(1, _FINALIZE_SESSION_MAX_ATTEMPTS + 1):
        try:
            logger.info(
                f"[Phiên đăng nhập] Hoàn tất callback OAuth và lấy Token: {email} "
                f"(lần thử {attempt}/{_FINALIZE_SESSION_MAX_ATTEMPTS})"
            )
            follow_oauth_callback(session, continue_url, referer=callback_referer)
            human_delay("post_auth")
            session_info = fetch_session(session)
            access_token = session_info.get("accessToken")
            if not access_token:
                raise RuntimeError("session 响应缺少 accessToken")
            logger.info(f"[Phiên đăng nhập] Đã lấy được accessToken: {email}")
            return session_info, access_token
        except Exception as exc:  # noqa: BLE001 - OAuth finalization has bounded retries.
            last_exc = exc
            if attempt >= _FINALIZE_SESSION_MAX_ATTEMPTS:
                break
            backoff = _FINALIZE_SESSION_BACKOFF_BASE ** (attempt - 1)
            logger.warning(
                f"[Phiên đăng nhập] Callback hoặc lấy Token thất bại: {email}, "
                f"{type(exc).__name__}: {str(exc)[:180]}, thử lại sau {backoff:.1f}s"
            )
            time.sleep(backoff)

    raise RuntimeError(
        f"OAuth 回调/拉取 Token 重试耗尽：{email}，"
        f"最后错误：{type(last_exc).__name__ if last_exc else 'Unknown'}: {last_exc}"
    ) from last_exc


def generate_display_name() -> str:
    """生成只包含英文字母和空格的显示名，符合注册接口限制。"""
    return random_display_name()


def prepare_registration_inputs() -> tuple[str | None, str, str]:
    """按 CLI 规则准备一次注册所需的邮箱、显示名和生日。"""
    email = REGISTER_EMAIL
    name = REGISTER_NAME
    birthday = generate_random_birthday()

    # 邮箱：自动模式下先留空；浏览器驱动会在页面找到邮箱输入框后领取，
    # protocol 驱动会在 run_registration 开始认证前领取。
    if not email and not _email_cfg.USE_EMAIL_SERVICE:
        email = input("请输入注册邮箱: ").strip()

    # 显示名称：未填则随机生成
    # OpenAI 限制：name_invalid_chars —— 只允许字母和空格，不能含数字/标点
    if not name:
        name = (
            generate_display_name()
            if _email_cfg.USE_EMAIL_SERVICE
            else input("请输入显示名称: ").strip()
        )
        if _email_cfg.USE_EMAIL_SERVICE:
            logger.debug(f"Tự động tạo tên hiển thị: {name}")

    if not name:
        raise RuntimeError("显示名称不能为空")
    if not email and not _email_cfg.USE_EMAIL_SERVICE:
        raise RuntimeError("邮箱不能为空")

    return email, name, birthday


def run_registration(
    email: str | None,
    name: str,
    birthday: str | None = None,
    proxy: str | None = None,
    otp_code: str | None = None,
    batch_dir=None,
    proxy_lane_id: int | None = None,
    lease_owner_id: str | None = None,
    on_email_acquired: Callable[[str], None] | None = None,
    force_refresh_proxy: bool | None = None,
):
    """Run registration with the configured rotating-proxy lifecycle."""
    from config import proxy as proxy_config
    from core.rotating_proxy_runtime import (
        REGISTRATION_PROXY_SCOPE,
        release_rotating_proxy,
        resolve_rotating_proxy,
        retire_rotating_proxy,
    )

    one_account_per_ip = bool(
        getattr(proxy_config, "ROTATING_PROXY_ONE_ACCOUNT_PER_IP", False)
    )
    should_force_refresh = (
        one_account_per_ip
        if force_refresh_proxy is None
        else bool(force_refresh_proxy)
    )
    active_proxy = resolve_rotating_proxy(
        proxy,
        scope=REGISTRATION_PROXY_SCOPE,
        lane_id=proxy_lane_id,
        force_refresh=should_force_refresh,
    )
    result = None
    try:
        result = _run_registration_impl(
            email,
            name,
            birthday=birthday,
            proxy=active_proxy,
            otp_code=otp_code,
            batch_dir=batch_dir,
            proxy_lane_id=proxy_lane_id,
            lease_owner_id=lease_owner_id,
            on_email_acquired=on_email_acquired,
        )
        return result
    finally:
        if proxy is None and active_proxy is not None:
            account_ready = _registration_account_ready_for_proxy_retire(result)
            cleanup = retire_rotating_proxy if one_account_per_ip and account_ready else release_rotating_proxy
            cleaned = cleanup(
                scope=REGISTRATION_PROXY_SCOPE,
                lane_id=proxy_lane_id,
                proxy_url=active_proxy,
            )
            if cleanup is retire_rotating_proxy and cleaned is False:
                logger.warning(
                    "[RotatingProxy] không thể retire registration proxy sau khi hoàn tất; "
                    "lượt kế tiếp sẽ force-refresh lease trước khi chạy"
                )


def _registration_account_ready_for_proxy_retire(result: object) -> bool:
    """Retire a one-account proxy only after registration setup is complete."""
    if not isinstance(result, dict):
        return False
    if bool(result.get("success")):
        return True
    # Codex may fail after the OpenAI account and its configured 2FA state are
    # persisted; that account no longer needs a registration retry on this IP.
    return bool(result.get("account_id")) and str(
        result.get("twofa_status") or ""
    ).strip().lower() in {"active", "disabled"}


def _run_registration_impl(
    email: str,
    name: str,
    birthday: str | None = None,
    proxy: str | None = None,
    otp_code: str | None = None,
    batch_dir=None,
    proxy_lane_id: int | None = None,
    lease_owner_id: str | None = None,
    on_email_acquired: Callable[[str], None] | None = None,
):
    """Dispatch registration through the canonical browser registry."""
    driver_mode = _roxy_cfg.REGISTRATION_DRIVER
    if proxy and proxy_lane_id is not None:
        logger.info("[RotatingProxy] registration lane=%s đã được cấp proxy lease", proxy_lane_id)
    return run_registered_registration(
        driver_mode,
        email=email,
        name=name,
        birthday=birthday or generate_random_birthday(),
        proxy=proxy,
        otp_code=otp_code,
        batch_dir=batch_dir,
        proxy_lane_id=proxy_lane_id,
        lease_owner_id=lease_owner_id,
        on_email_acquired=on_email_acquired,
    )


def _run_protocol_registration(
    email: str,
    name: str,
    birthday: str | None = None,
    proxy: str | None = None,
    otp_code: str | None = None,
    batch_dir=None,
    proxy_lane_id: int | None = None,
    lease_owner_id: str | None = None,
    on_email_acquired: Callable[[str], None] | None = None,
):
    """Execute the legacy protocol registration lane."""
    session = BrowserSession(proxy=proxy)

    # 从代理 URL 中抽取 sid 段做日志，避免把账号密码完整打印
    proxy_label = "không có"
    if session.proxy:
        # 形如 socks5h://user-region-JP-sid-XXXX-t-5:pass@host:port
        try:
            sid_part = next(
                (seg for seg in session.proxy.split("@")[0].split("-") if len(seg) == 8),
                "***",
            )
            proxy_label = f"{session.proxy.split('://')[0]}://...sid-{sid_part}...@{session.proxy.split('@')[-1]}"
        except (AttributeError, IndexError, ValueError):
            proxy_label = "đã cấu hình"

    if not birthday:
        birthday = generate_random_birthday()

    logger.info(f"[Đăng ký] Bắt đầu: {email}, proxy={proxy_label}")
    logger.info(f"[Đăng ký] Ngày sinh ngẫu nhiên: {birthday}")
    logger.debug(f"[Đăng ký] ID thiết bị={session.device_id}, ID nhật ký phiên={session.auth_session_logging_id}")

    create_acknowledged = False
    account_id: int | None = None
    try:
        # 网络预检必须在 signin/follow_authorize 之前完成；预检不带邮箱，不会触发 OTP。
        network_preflight(session)
        human_delay("navigate")

        # 根据 2026-07-19 HAR 补齐匿名态 ChatGPT 首屏/模型预热链路。
        if getattr(_protocol_cfg, "CHATGPT_ANON_BOOTSTRAP_ENABLED", True):
            from core.chatgpt_bootstrap import anonymous_bootstrap
            anonymous_bootstrap(
                session,
                strict=bool(getattr(_protocol_cfg, "CHATGPT_BOOTSTRAP_STRICT", False)),
            )
            human_delay("navigate")

        # ==================== 阶段1: ChatGPT 认证 ====================
        # 步骤1: 获取 providers
        get_providers(session)
        human_delay("api")

        # 步骤2: 获取 CSRF token
        csrf_token = get_csrf_token(session)
        human_delay("api")

        # 步骤3: 发起 OAuth signin
        authorize_url = signin_openai(session, csrf_token, email)
        human_delay("api")

        # 记录"OTP 触发"前的时间戳，自动取信箱时只看此后的邮件，
        # 避免取到上次注册留下的旧 OTP。
        otp_after_ts = time.time()

        # ==================== 阶段2: OpenAI Auth ====================
        # 步骤4: 跟随 authorize URL（建立 auth.openai.com 的 cookies）
        # 由于步骤3已携带 login_hint + screen_hint=login_or_signup，
        # 重定向链会直接走到 /email-verification 并自动触发 OTP 发送，
        # 不需要 /create-account/password、register_user、单独 send_email_otp 调用。
        follow_authorize(session, authorize_url)
        human_delay("navigate")

        # ==================== 阶段3: 验证码验证 ====================
        # Sentinel Token 不提前生成；等 OTP 到手后紧贴 validate 请求生成，
        # 避免等待邮箱期间 challenge 过期或与重新发送后的状态不一致。

        # 等待验证码：USE_EMAIL_SERVICE=True 时自动从 Outlook 取件，否则人工输入。
        # 如果验证码错误/过期，自动重新发送并重新取最新验证码。
        validate_result = None
        max_otp_attempts = 3
        current_otp = otp_code
        previous_submitted_otp = None
        for otp_attempt in range(1, max_otp_attempts + 1):
            if current_otp is None:
                if _email_cfg.USE_EMAIL_SERVICE:
                    logger.info(f"[OTP] Đang chờ mã xác minh: {email} (lần {otp_attempt}/{max_otp_attempts})")
                    wait_kwargs = {"after_ts": otp_after_ts}
                    if previous_submitted_otp:
                        wait_kwargs["before_code"] = previous_submitted_otp
                    current_otp = wait_for_otp(email, **wait_kwargs)
                else:
                    logger.info("")
                    logger.info(f"[OTP] Vui lòng kiểm tra email và nhập mã xác minh 6 chữ số đã nhận (lần {otp_attempt}/{max_otp_attempts}):")
                    current_otp = input(">>> 验证码: ").strip()

            human_delay("otp_input")
            try:
                # HAR 对齐：2026-07-19 抓包中的 email-otp/validate 未携带 Sentinel。
                # 保留开关，必要时可切回旧逻辑。
                sentinel_header_9 = None
                so_header_9 = None
                if getattr(_protocol_cfg, "SEND_SENTINEL_ON_EMAIL_OTP_VALIDATE", False):
                    sentinel_resp_9 = request_sentinel_token(session, "authorize_continue")
                    sentinel_header_9, so_header_9 = build_sentinel_header(session, sentinel_resp_9, "authorize_continue")
                    human_delay("challenge")

                # 步骤10: 提交验证码
                validate_result = validate_email_otp(session, current_otp, sentinel_header_9, so_header_9)
                break
            except EmailOtpInvalidError as exc:
                if otp_attempt >= max_otp_attempts:
                    raise
                logger.warning(f"[OTP] Mã xác minh sai hoặc hết hạn: {str(exc)[:180]}, sẽ gửi và lấy lại mã xác minh")
                previous_submitted_otp = current_otp
                otp_after_ts = time.time()
                send_email_otp(session)
                human_delay("api")
                current_otp = None

        if validate_result is None:
            raise RuntimeError("OTP 验证未完成")
        human_delay("api")

        # OTP 校验后的下一步由服务端 auth session 决定：
        #   - about_you：新账号，需要继续提交姓名/生日 create_account。
        #   - external_url：通常说明服务端已可直接 OAuth 回调（常见于已有账号/无需资料页），
        #                   此时再强行调用 create_account 会触发 invalid_auth_step。
        page = validate_result.get("page") if isinstance(validate_result, dict) else {}
        page = page if isinstance(page, dict) else {}
        page_type = str(page.get("type") or "")
        otp_continue_url = (
            validate_result.get("continue_url")
            or validate_result.get("external_url")
            or validate_result.get("url")
            or page.get("continue_url")
            or page.get("external_url")
            or page.get("url")
        )
        logger.info(
            f"[Bước 10] Xác định nhánh tiếp theo: page_type={page_type or 'trống'}, "
            f"has_continue_url={bool(otp_continue_url)}"
        )

        # ==================== 阶段5/6: 完成注册或直接 OAuth 回调 ====================
        otp_continue_text = str(otp_continue_url or "")
        direct_oauth_after_otp = bool(
            otp_continue_text
            and "about-you" not in otp_continue_text
            and (
                "chatgpt.com/api/auth/callback" in otp_continue_text
                or "auth.openai.com/authorize/continue" in otp_continue_text
                or page_type == "external_url"
            )
        )
        if page_type == "external_url" or direct_oauth_after_otp:
            if not otp_continue_url:
                raise RuntimeError(f"OTP external_url 响应缺少可跟随 URL，无法继续: {validate_result}")
            logger.info(f"[Đăng ký] Sau OTP, chuyển sang nhánh callback OAuth và bỏ qua create_account: {email}")
            create_acknowledged = True
            session_info, access_token = _finalize_registration_session(
                session,
                otp_continue_url,
                email,
                callback_referer="https://auth.openai.com/email-verification",
            )
            if getattr(_protocol_cfg, "CHATGPT_AUTH_BOOTSTRAP_ENABLED", True):
                from core.chatgpt_bootstrap import authenticated_bootstrap
                authenticated_bootstrap(
                    session,
                    access_token,
                    strict=bool(getattr(_protocol_cfg, "CHATGPT_BOOTSTRAP_STRICT", False)),
                )
            human_delay("post_auth")
        else:
            # 兼容服务端只返回 continue_url=/about-you 但 page.type 为空/变化的情况。
            if page_type and page_type not in ("about_you", "about-you"):
                if otp_continue_url and "about-you" not in str(otp_continue_url):
                    raise RuntimeError(
                        f"OTP 后续页面类型未知，不应盲目 create_account: "
                        f"page_type={page_type}, resp={validate_result}"
                    )
                logger.warning(
                    f"[Bước 10] Không nhận diện được page_type={page_type}, nhưng continue_url trỏ đến about-you, tiếp tục create_account"
                )

            # 先真实导航到 about-you，让 auth session/page state 与 create_account 一致。
            about_url = str(otp_continue_url) if otp_continue_url and "about-you" in str(otp_continue_url) else None
            navigate_about_you(session, about_url)
            human_delay("navigate")

            # 步骤11: 获取 Sentinel Token（oauth_create_account）
            sentinel_resp_11 = request_sentinel_token(session, "oauth_create_account")
            sentinel_header_11, so_header_11 = build_sentinel_header(session, sentinel_resp_11, "oauth_create_account")
            human_delay("challenge")

            human_delay("form")

            # 步骤12: 提交用户信息，完成注册
            create_result = create_account(session, name, birthday, sentinel_header_11, so_header_11)
            create_acknowledged = True

            logger.info(f"[Đăng ký] Lệnh gọi API tạo tài khoản đã thành công: {email}, tiếp tục hoàn tất callback OAuth")
            human_delay("post_auth")

            # 步骤12.5: 跟随 create_account 返回的 continue_url 完成 OAuth 回调
            continue_url = create_result.get("continue_url")
            if not continue_url:
                raise RuntimeError(
                    f"create_account 响应缺少 continue_url，无法继续: {create_result}"
                )

            # 步骤13: 拉 /api/auth/session 提取 accessToken
            session_info, access_token = _finalize_registration_session(session, continue_url, email)
            if getattr(_protocol_cfg, "CHATGPT_AUTH_BOOTSTRAP_ENABLED", True):
                from core.chatgpt_bootstrap import authenticated_bootstrap
                authenticated_bootstrap(
                    session,
                    access_token,
                    strict=bool(getattr(_protocol_cfg, "CHATGPT_BOOTSTRAP_STRICT", False)),
                )
            human_delay("post_auth")

        from core.email_provider import resolve_email_source

        account_id = account_persistence.checkpoint_account_data(
            email=email,
            access_token=access_token,
            email_source=resolve_email_source(email),
            proxy_used=session.proxy or None,
            registration_ip=(getattr(session, "exit_geo", {}) or {}).get("ip"),
            extra={
                "user": session_info.get("user"),
                "account": session_info.get("account"),
                "expires": session_info.get("expires"),
                "device_id": session.device_id,
                "sentinel_sid": getattr(session, "sentinel_sid", None),
                "browser_profile": getattr(session, "browser_profile", None),
                "registration_password": "",
            },
        )
        logger.info("[Điểm lưu] Đã lưu token: ID tài khoản=%s, 2FA=pending", account_id)

        # ==================== 阶段7: 设置 2FA（受 config.ENABLE_2FA 控制）====================
        totp_secret = None
        twofa_status = "disabled"
        twofa_error = None
        setup_owner = None
        setup_generation = None
        if _twofa_cfg.ENABLE_2FA:
            enrollment_started = False

            def mark_enrollment_started() -> None:
                nonlocal enrollment_started
                enrollment_started = True

            try:
                snapshot = db.get_account(account_id)
                if (not isinstance(snapshot, dict)
                    or str(snapshot.get("email") or "").strip().casefold() != email.strip().casefold()
                    or str(snapshot.get("registration_password") or "") != ""):
                    raise RuntimeError("账号状态或注册密码已变化，未开始 2FA")
                setup_owner = uuid.uuid4().hex
                claim = db.claim_twofa_change(
                    email=email, owner_id=setup_owner, expected_account_id=account_id,
                    expected_totp_secret="", expected_generation=snapshot.get("twofa_generation"),
                    registration_password="", purpose="setup",
                )
                if not claim:
                    raise RuntimeError("账号状态已变化或正在处理，未开始 2FA")
                setup_generation = claim.get("generation")
                if (claim.get("account_id") != account_id or claim.get("created") is not False
                    or not isinstance(setup_generation, str) or not setup_generation):
                    raise RuntimeError("无法确认 2FA 占用状态，请人工核对")
                claimed = db.get_account(account_id)
                if (not isinstance(claimed, dict)
                    or str(claimed.get("email") or "").strip().casefold() != email.strip().casefold()
                    or str(claimed.get("registration_password") or "") != ""
                    or claimed.get("twofa_generation") != setup_generation
                    or claimed.get("credential_generation") != snapshot.get("credential_generation")):
                    raise RuntimeError("账号凭证或状态已变化，未开始 2FA")
                totp_secret = setup_2fa(
                    session, email, reauth=True, retry_enroll=False,
                    _on_enrollment_start=mark_enrollment_started,
                )
                if not isinstance(totp_secret, str) or not totp_secret.strip():
                    enrollment_started = True
                    raise RuntimeError("2FA 结果缺少密钥，请人工核对")
                enrollment_started = True
                from core.account_save_metadata import prepare_account_save_metadata

                email_source = resolve_email_source(email)
                metadata = prepare_account_save_metadata(email, email_source, {
                    "user": session_info.get("user"),
                    "account": session_info.get("account"),
                    "expires": session_info.get("expires"),
                    "device_id": session.device_id,
                    "sentinel_sid": getattr(session, "sentinel_sid", None),
                    "browser_profile": getattr(session, "browser_profile", None),
                    "registration_password": "",
                    "registration_driver": "protocol",
                    "twofa_status": "active",
                    "twofa_error": None,
                })
                if not db.finish_twofa_setup(
                    account_id, owner_id=setup_owner, expected_email=email, expected_totp_secret="",
                    expected_generation=setup_generation, totp_secret=totp_secret,
                    access_token=access_token, extra=metadata["extra"], email_source=email_source,
                    proxy_used=session.proxy or None,
                    registration_ip=(getattr(session, "exit_geo", {}) or {}).get("ip"),
                    account_locale=metadata["account_locale"] or None,
                    account_country=metadata["account_country"] or None,
                    account_locale_source=metadata["account_locale_source"] or None,
                    source_cdk=metadata["source_cdk"],
                ):
                    raise RuntimeError("2FA 已激活但无法确认保存，请人工核对")
                twofa_status = "active"
            except Exception as exc:  # noqa: BLE001 - preserve the checkpoint and any uncertain claim.
                twofa_status = "failed"
                twofa_error = f"{type(exc).__name__}: {str(exc)[:300]}"
                if setup_owner and setup_generation and not enrollment_started:
                    try:
                        released = db.release_twofa_change(
                            account_id, owner_id=setup_owner, expected_email=email,
                            expected_totp_secret="", expected_generation=setup_generation,
                            failure_error=twofa_error,
                        )
                    except Exception as release_exc:  # noqa: BLE001 - an uncertain release remains blocked.
                        logger.warning("[2FA] Không thể giải phóng quyền giữ chỗ: %s", type(release_exc).__name__)
                        released = False
                    if not released:
                        twofa_error = "Không thể xác nhận đã giải phóng quyền giữ chỗ 2FA, hãy kiểm tra thủ công"
                elif enrollment_started:
                    twofa_error = "Chưa xác nhận kết quả kích hoạt hoặc lưu 2FA, hãy kiểm tra thủ công và không tự động thử lại"
                logger.error("Thiết lập 2FA thất bại: %s", twofa_error)
                return {
                    "success": False, "email": email, "account_id": account_id,
                    "access_token": access_token, "totp_secret": None,
                    "twofa_status": twofa_status, "twofa_error": twofa_error,
                    "error": f"2FA 设置失败，账号已保存：{twofa_error}",
                }
        else:
            logger.debug("Đã bỏ qua thiết lập 2FA (config.ENABLE_2FA=False)")


        # ==================== 阶段 7.5: 套餐检查 → Codex OAuth ====================
        # 2FA active 后才允许查询套餐；Codex 只能在套餐结果已落库后执行。
        codex_result = {"status": "skipped", "ok": False, "message": "未触发"}
        try:
            from core.codex_oauth import run_codex_oauth
            from core.registration_auto_codex import run_registration_auto_codex

            auto_codex = run_registration_auto_codex(
                account_id=account_id,
                email=email,
                access_token=access_token,
                # AUTO_CODEX_FOR_FREE_AFTER_REGISTER is its own opt-in and must
                # bypass the legacy ENABLE_CODEX_AUTO gate after plan confirmation.
                run_codex=lambda: run_codex_oauth(email, proxy=session.proxy, force=True),
                proxy=session.proxy or None,
                twofa_status=twofa_status,
            )
            codex_result = auto_codex["codex"]
        except Exception as exc:  # noqa: BLE001 - Codex is a post-registration best effort.
            codex_result = {
                "status": "failed",
                "ok": False,
                "message": f"{type(exc).__name__}: {str(exc)[:180]}",
            }

        if codex_result.get("ok"):
            logger.info(
                f"[Codex] Thành công: {email}, file={codex_result.get('file_path')}, "
                f"callback={codex_result.get('callback_url')}"
            )
        elif codex_result.get("status") == "skipped":
            logger.info(f"[Codex] Bỏ qua: {email}, lý do={codex_result.get('message')}")
        else:
            logger.warning(
                f"[Codex] Thất bại: {email}, lý do={codex_result.get('message')}"
            )

        # ==================== 阶段8: 持久化账号 ====================
        from core.email_provider import resolve_email_source
        if setup_generation:
            try:
                from core.account_archive import _append_batch_archive
                from core.email_provider import mark_email_consumed

                if not db.update_twofa_setup_metadata(
                    account_id,
                    owner_id=setup_owner,
                    expected_email=email,
                    expected_totp_secret=totp_secret,
                    expected_generation=setup_generation,
                    updates={"codex": codex_result},
                ):
                    raise RuntimeError("无法确认 2FA 后置元数据保存")
                mark_email_consumed(email)
                _append_batch_archive(
                    row_id=account_id, email=email, access_token=access_token,
                    totp_secret=totp_secret, email_source=email_source, proxy_used=session.proxy or None,
                    extra={**metadata["extra"], "codex": codex_result}, batch_dir=batch_dir,
                )
                if not db.finalize_twofa_setup(
                    account_id, owner_id=setup_owner, expected_email=email,
                    expected_totp_secret=totp_secret, expected_generation=setup_generation,
                ):
                    raise RuntimeError("无法确认 2FA 最终保存")
            except Exception as exc:  # noqa: BLE001 - retain the committed claim for reconciliation.
                logger.error("[2FA] Lưu trữ cục bộ hoặc xác nhận cuối cùng thất bại: %s", type(exc).__name__)
                twofa_error = "2FA đã lưu nhưng lưu trữ cục bộ hoặc xác nhận cuối thất bại, hãy kiểm tra thủ công"
                return {
                    "success": False, "partial_success": True, "email": email,
                    "account_id": account_id, "access_token": access_token,
                    "totp_secret": totp_secret, "twofa_status": "active", "twofa_error": twofa_error,
                    "codex": codex_result, "error": twofa_error,
                }
        else:
            account_id = account_persistence.save_account_data(
                email=email,
                access_token=access_token,
                totp_secret=totp_secret,
                email_source=resolve_email_source(email),
                proxy_used=session.proxy or None,
                registration_ip=(getattr(session, "exit_geo", {}) or {}).get("ip"),
                batch_dir=batch_dir,
                auto_plan_check=False,
                extra={
                    "user": session_info.get("user"),
                    "account": session_info.get("account"),
                    "expires": session_info.get("expires"),
                    "device_id": session.device_id,
                    "sentinel_sid": getattr(session, "sentinel_sid", None),
                    "browser_profile": getattr(session, "browser_profile", None),
                    "registration_driver": "protocol",
                    "twofa_status": twofa_status,
                    "twofa_error": twofa_error,
                    "codex": codex_result,
                },
            )

        logger.info(
            "[Hoàn tất] %s, ID tài khoản=%s, token đã lưu=%s",
            email,
            account_id,
            bool(access_token),
        )

        # ==================== 阶段9: 后置自动触发 flow ====================
        # 只有走完回调、拿到 token 并保存成功的账号，才会触发 flow。
        # flow 请求不影响账号保存状态，但会记录结果并参与批量统计。
        flow_result = {"status": "skipped", "ok": False, "message": "未触发"}
        try:
            from core.flow_trigger import trigger_flow
            flow_result = trigger_flow(access_token)
        except Exception as exc:  # noqa: BLE001 - flow telemetry must not undo account persistence.
            flow_result = {"status": "failed", "ok": False, "message": f"{type(exc).__name__}: {exc}"}

        if flow_result.get("ok"):
            logger.info(
                f"[Flow] Thành công: {email}, HTTP={flow_result.get('http_status')}, "
                f"flow_id={flow_result.get('flow_id') or 'chưa phân tích'}"
            )
        elif flow_result.get("status") == "skipped":
            logger.info(f"[Flow] Bỏ qua: {email}, lý do={flow_result.get('message')}")
        else:
            logger.warning(
                f"[Flow] Thất bại: {email}, HTTP={flow_result.get('http_status') or 'không có'}, "
                f"lý do={flow_result.get('message')}"
            )

        logger.debug("[Hoàn tất] TOTP secret đã lưu=%s", bool(totp_secret))

        # 注册任务的成功判定：账号本身(注册+token)+Codex 授权都成功才算 success。
        # Codex 失败时账号仍保存（token 拿到了、有补跑机会），但任务状态标失败，
        # 让 WebUI 任务表能清楚区分"完整成功"和"差 Codex"两种结果。
        codex_ok = codex_result.get("ok") or codex_result.get("status") == "skipped"
        task_success = codex_ok
        task_error = None
        if not task_success:
            task_error = f"Codex chưa hoàn tất: {codex_result.get('message', 'không xác định')}"
            logger.warning(f"[Kết quả tác vụ] Tài khoản {email} đã được lưu nhưng tác vụ bị đánh dấu thất bại, lý do: {task_error}")

        return {"success": task_success, "email": email, "account_id": account_id,
                "access_token": access_token, "totp_secret": totp_secret,
                "twofa_status": twofa_status, "twofa_error": twofa_error,
                "flow": flow_result, "codex": codex_result,
                "error": task_error}

    except Exception as e:
        logger.error(f"[Thất bại] {email}: {type(e).__name__}: {e}")
        logger.debug("Chi tiết lỗi:", exc_info=True)
        # 邮箱状态回收策略，三种情况：
        #   1. 账号已废（account_deactivated 等）：邮箱素材本身不可用，标 failed 直接剔除。
        #   2. 创建接口通过后失败：远端已消耗这个邮箱，直接废弃，避免重复注册。
        #   3. 创建接口通过前的普通失败：邮箱还可以下次继续尝试，放回 available。
        from core.openai_auth import AccountUnusableError
        account_dead = isinstance(e, AccountUnusableError)
        alias_provider = False
        try:
            from core.email_provider import resolve_email_source

            source = resolve_email_source(email) if email else ""
            if source == "gmail_api_url":
                from core.gmail_api_url_client import get_batch_account_context

                alias_provider = get_batch_account_context(email) is not None
        except Exception as exc:
            logger.debug("[Email] failed to inspect alias provider: %s", exc, exc_info=True)
        try:
            if email:
                from core.email_provider import release_email
                if account_dead or create_acknowledged or alias_provider:
                    if account_dead:
                        note = f"Tài khoản đã bị vô hiệu hóa, email không còn dùng được: {str(e)[:180]}"
                        reason = "tài khoản đã bị vô hiệu hóa"
                    elif create_acknowledged:
                        note = f"创建接口已通过但后续失败，已废弃: {str(e)[:180]}"
                        reason = "thất bại sau khi tạo"
                    else:
                        note = f"注册 alias 已失败，禁止复用: {str(e)[:180]}"
                        reason = "alias đăng ký không được dùng lại"
                    src = release_email(
                        email, status="failed",
                        note=note,
                    )
                    logger.warning(f"[Email:{src}] {email} {reason}, đánh dấu failed, không đăng ký lại")
                else:
                    src = release_email(email, status="available", note=f"Lần trước thất bại: {str(e)[:180]}")
                    logger.info(f"[Email:{src}] {email} đã trở lại trạng thái available")
        except Exception as exc:
            logger.debug("[Email] failed to update provider state: %s", exc, exc_info=True)
        return {"success": False, "email": email, "error": str(e)}


def main():
    """主函数"""
    parser = argparse.ArgumentParser(description="ChatGPT 协议注册 CLI")
    parser.add_argument("-n", "--count", type=int, default=1, help="连续注册数量，默认 1")
    parser.add_argument("--workers", type=int, default=1, help="并发注册线程数，默认 1（串行）")
    parser.add_argument("--delay", type=float, default=0, help="每次注册结束后的间隔秒数")
    parser.add_argument("--continue-on-fail", action="store_true", help="单个账号失败后继续注册下一个")
    parser.add_argument("--verbose", action="store_true", help="显示详细步骤日志和错误堆栈")
    args = parser.parse_args()
    configure_logging(args.verbose)

    if args.count < 1:
        logger.error("Số lượt đăng ký phải lớn hơn 0")
        sys.exit(1)

    if args.workers < 1:
        logger.error("Số luồng đồng thời phải lớn hơn 0")
        sys.exit(1)

    if args.count > 1 and REGISTER_EMAIL:
        logger.error("config.REGISTER_EMAIL đã đặt email cố định, không phù hợp với đăng ký hàng loạt; hãy để trống trước khi dùng --count")
        sys.exit(1)

    if args.workers > 1 and not _email_cfg.USE_EMAIL_SERVICE:
        logger.error("Đăng ký đa luồng cần tự động lấy thư Outlook; hãy bật USE_EMAIL_SERVICE hoặc dùng --workers 1")
        sys.exit(1)

    if args.workers > args.count:
        logger.info(f"[Hàng loạt] Số luồng đồng thời {args.workers} vượt quá số lượng mục tiêu, sẽ chạy theo {args.count} tác vụ")
        args.workers = args.count

    if args.workers > 1:
        batch_dir = create_batch_archive_dir(args.count, args.workers)
        logger.info("[Hàng loạt] Dữ liệu tài khoản sẽ được ghi trực tiếp vào SQLite")
        results = run_parallel_batch(args.count, args.workers, args.delay, args.continue_on_fail, batch_dir)
    else:
        batch_dir = create_batch_archive_dir(args.count, args.workers)
        logger.info("[Hàng loạt] Dữ liệu tài khoản sẽ được ghi trực tiếp vào SQLite")
        results = run_serial_batch(args.count, args.delay, args.continue_on_fail, batch_dir)

    success_count = sum(1 for r in results if _is_success(r))
    flow_success_count = sum(
        1 for r in results
        if _is_success(r) and isinstance(r.get("flow"), dict) and r["flow"].get("ok")
    )
    flow_failed_count = sum(
        1 for r in results
        if _is_success(r)
        and isinstance(r.get("flow"), dict)
        and r["flow"].get("status") == "failed"
    )
    flow_skipped_count = sum(
        1 for r in results
        if _is_success(r)
        and isinstance(r.get("flow"), dict)
        and r["flow"].get("status") == "skipped"
    )
    codex_success_count = sum(
        1 for r in results
        if _is_success(r) and isinstance(r.get("codex"), dict) and r["codex"].get("ok")
    )
    codex_failed_count = sum(
        1 for r in results
        if _is_success(r)
        and isinstance(r.get("codex"), dict)
        and r["codex"].get("status") == "failed"
    )
    codex_skipped_count = sum(
        1 for r in results
        if _is_success(r)
        and isinstance(r.get("codex"), dict)
        and r["codex"].get("status") == "skipped"
    )
    logger.info(f"[Hàng loạt] Hoàn tất: thành công {success_count} / đã thử {len(results)} / mục tiêu {args.count}")
    if success_count:
        logger.info(
            f"[Hàng loạt] Flow: thành công {flow_success_count} / thất bại {flow_failed_count} / bỏ qua {flow_skipped_count}"
        )
        logger.info(
            f"[Hàng loạt] Codex: thành công {codex_success_count} / thất bại {codex_failed_count} / bỏ qua {codex_skipped_count}"
        )
    sys.exit(0 if success_count == args.count else 1)


def run_one_batch_item(index: int, total: int, batch_dir=None, proxy_lane_id: int | None = None) -> dict:
    """执行批量注册中的一个任务，返回结构化结果。"""
    logger.info(f"[Hàng loạt] Bắt đầu lượt đăng ký {index + 1}/{total}")
    try:
        email, name, birthday = prepare_registration_inputs()
        return run_registration(
            email=email,
            name=name,
            birthday=birthday,
            batch_dir=batch_dir,
            proxy_lane_id=0 if proxy_lane_id is None else proxy_lane_id,
            lease_owner_id=f"registration-batch:{index}:{email}",
        )
    except Exception as exc:
        logger.error(f"[Hàng loạt] Lượt đăng ký thứ {index + 1} thất bại ở bước chuẩn bị: {type(exc).__name__}: {exc}")
        logger.debug("Chi tiết lỗi ở bước chuẩn bị:", exc_info=True)
        return {"success": False, "error": str(exc)}


def run_serial_batch(count: int, delay: float, continue_on_fail: bool, batch_dir=None) -> list[dict]:
    """按原有串行方式执行批量注册。"""
    from core.rotating_proxy_runtime import (
        REGISTRATION_PROXY_SCOPE,
        prepare_rotating_proxy_lanes,
    )

    if count > 0:
        prepare_rotating_proxy_lanes(1, scope=REGISTRATION_PROXY_SCOPE)
    results = []
    for index in range(count):
        result = run_one_batch_item(index, count, batch_dir)
        results.append(result)
        if not _is_success(result) and not continue_on_fail:
            logger.error("[Hàng loạt] Đăng ký tài khoản hiện tại thất bại, đã dừng. Thêm --continue-on-fail để tiếp tục khi có lỗi")
            break

        if delay > 0 and index < count - 1:
            logger.info(f"[Hàng loạt] Chờ {delay} giây rồi tiếp tục")
            time.sleep(delay)
    return results


def run_parallel_batch(
    count: int,
    workers: int,
    delay: float,
    continue_on_fail: bool,
    batch_dir=None,
) -> list[dict]:
    """使用线程池并发执行批量注册。"""
    logger.info(f"[Hàng loạt] Bật đăng ký đa luồng: mục tiêu {count}, số luồng đồng thời {workers}")
    from core.rotating_proxy_runtime import (
        REGISTRATION_PROXY_SCOPE,
        prepare_rotating_proxy_lanes,
    )

    if count > 0:
        prepare_rotating_proxy_lanes(min(max(1, workers), count), scope=REGISTRATION_PROXY_SCOPE)
    if delay > 0:
        logger.info(f"[Hàng loạt] Trong chế độ đa luồng, --delay={delay} là khoảng cách giữa các lần gửi tác vụ")

    results: list[dict] = []
    future_to_index = {}
    next_index = 0
    stop_submitting = False

    def submit_next(executor: ThreadPoolExecutor) -> bool:
        nonlocal next_index
        if stop_submitting or next_index >= count:
            return False
        future = executor.submit(
            run_one_batch_item,
            next_index,
            count,
            batch_dir,
            next_index % max(1, workers),
        )
        future_to_index[future] = next_index
        next_index += 1
        if delay > 0 and next_index < count:
            time.sleep(delay)
        return True

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="reg-cli") as executor:
        while len(future_to_index) < workers and submit_next(executor):
            pass

        while future_to_index:
            done, _ = wait(future_to_index, return_when=FIRST_COMPLETED)
            for future in done:
                index = future_to_index.pop(future)
                try:
                    result = future.result()
                except Exception as exc:
                    logger.error(f"[Hàng loạt] Luồng đăng ký thứ {index + 1}/{count} gặp lỗi: {type(exc).__name__}: {exc}")
                    logger.debug("Chi tiết lỗi của luồng:", exc_info=True)
                    result = {"success": False, "error": str(exc)}
                results.append(result)

                if not _is_success(result) and not continue_on_fail:
                    stop_submitting = True
                    logger.error("[Hàng loạt] Đăng ký tài khoản hiện tại thất bại, đã dừng gửi tác vụ mới. Các tác vụ đã bắt đầu vẫn chạy đến khi hoàn tất.")

            while len(future_to_index) < workers and submit_next(executor):
                pass

    return results


if __name__ == "__main__":
    main()

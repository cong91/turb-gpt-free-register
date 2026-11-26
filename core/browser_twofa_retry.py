"""Provider-neutral retry workflow for completing 2FA on an existing account."""
from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace

from core import db
from core.account_archive import _append_batch_archive
from core.twofa_setup import TwofaSetupNotStartedError, setup_2fa_in_page
from core.browser_transport import BrowserPageTransport
from core.account_network import preferred_account_proxy
from core.account_save_metadata import prepare_account_save_metadata
from core.browser_chatgpt_session import EmptyChatGPTSessionError
from core.browser_profile import open_browser_profile
from core.browser_twofa_login import LoginEmailOtpRequiredError, _login_existing_account
from core.email_provider import mark_email_consumed, resolve_email_source
from core.humanize import delay as human_delay
from core.personal_info_codex import _matches_identity
from core.rotating_proxy_runtime import TWOFA_RETRY_PROXY_SCOPE

logger = logging.getLogger(__name__)

# 每次浏览器重启 = 新代理租约 + 新环境 + 完整重登，成本高；两次重启 × 两次登录
# 已覆盖绝大多数临时失败（DB 统计 2FA 重试前两次成功率 ~70%），再多只是烧钱。
_TWOFA_BROWSER_RESTART_ATTEMPTS = 2
_TWOFA_LOGIN_ATTEMPTS = 2
_TWOFA_GENERATION_UNSET = object()


class _TwofaRetryUncertainError(RuntimeError):
    """A submitted enrollment or its local finalization needs reconciliation."""


class _TwofaRetryPartialError(_TwofaRetryUncertainError):
    """Setup was committed but its owned local finalization did not finish."""


def _account_credentials(account: dict) -> tuple[int, str, str] | None:
    account_id = int(account.get("id") or 0)
    email = str(account.get("email") or "").strip()
    password = str(account.get("registration_password") or "").strip()
    if not account_id or not email or not password:
        return None
    return account_id, email, password


def _account_extra(account: dict) -> dict:
    raw = account.get("extra_json")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) and raw else raw
    except (TypeError, ValueError):
        parsed = None
    return dict(parsed) if isinstance(parsed, dict) else {}


def _account_profile(account: dict) -> tuple[str, str]:
    """Reuse the registration profile when login returns to about-you."""
    extra = _account_extra(account)
    name = str(extra.get("registration_name") or "").strip()
    birthday = str(extra.get("registration_birthday") or "").strip()
    if not name:
        from core.name_samples import random_display_name

        name = random_display_name()
    if not birthday:
        from core.profile_utils import generate_random_birthday

        birthday = generate_random_birthday()
    return name, birthday


def _failure_result(account_id: int, email: str, error: str) -> dict[str, object]:
    return {
        "ok": False,
        "status": "failed",
        "retryable": False,
        "email": email,
        "account_id": account_id,
        "message": error,
    }


def _run_post_auth(account_id: int, email: str, password: str, secret: str, token: str, profile, proxy) -> dict:
    """Run optional post-auth automation in the still-open authenticated browser."""
    skipped = {"status": "skipped", "ok": True, "message": "2FA retry did not run Codex"}
    try:
        from config import codex as codex_config
        from config import register as register_config

        if not any((
            getattr(register_config, "AUTO_PLAN_CHECK_AFTER_REGISTER", False),
            getattr(register_config, "AUTO_CODEX_FOR_FREE_AFTER_REGISTER", False),
            getattr(register_config, "AUTO_PAY153_FOR_FREE_TRIAL_AFTER_REGISTER", False),
            getattr(codex_config, "ENABLE_CODEX_AUTO", False),
        )):
            return skipped
        from core.codex_login_credentials import CodexLoginCredentials
        from core.codex_oauth import run_codex_oauth
        from core.registration_auto_codex import run_registration_auto_codex

        credentials = CodexLoginCredentials(email=email, password=password, totp_secret=secret)
        opened = SimpleNamespace(profile_id=profile.provider, raw={"driver": profile.provider})

        def run_codex() -> dict:
            cloud = profile.provider in {"browser_use", "skyvern"}
            return run_codex_oauth(
                email,
                oauth_driver=profile.provider,
                force=True,
                credentials=credentials,
                existing_driver=None if cloud else profile.driver,
                existing_opened=None if cloud else opened,
                existing_browser=getattr(profile.driver, "browser", None) if cloud else None,
                existing_context=getattr(profile.driver, "context", None) if cloud else None,
                existing_page=getattr(profile.driver, "page", None) if cloud else None,
                existing_session_info=profile.session_info if cloud else None,
            )

        result = run_registration_auto_codex(
            account_id=account_id,
            email=email,
            access_token=token,
            proxy=proxy,
            browser_transport=BrowserPageTransport(profile.driver),
            run_codex=run_codex,
            twofa_status="active",
        )["codex"]
        if not isinstance(result, dict):
            raise TypeError("invalid Codex result")
        status = result.get("status")
        if status not in {"success", "failed", "skipped"}:
            status = "failed"
        return {
            "status": status,
            "ok": result.get("ok") is True,
            "message": "Codex post-auth failed; details withheld" if status == "failed" else "Codex post-auth completed",
        }
    except Exception as exc:  # noqa: BLE001 - enrollment succeeded even if optional Codex fails.
        logger.warning("[Browser 2FA] optional post-auth failed: %s", type(exc).__name__)
        return {"status": "failed", "ok": False, "message": "Codex post-auth failed; details withheld"}


def _finish_retry_setup(
    account: dict, *, profile, active_proxy: str | None, session_info: dict,
    secret: str, owner_id: str, generation: str,
) -> dict[str, object]:
    """Commit setup, consume the mailbox, export, then release the same owner."""
    account_id, email, password = _account_credentials(account) or (0, "", "")
    token = str(session_info.get("accessToken") or "").strip()
    codex = _run_post_auth(account_id, email, password, secret, token, profile, active_proxy)
    email_source = resolve_email_source(email)
    proxy_used = active_proxy or account.get("proxy_used")
    extra = _account_extra(account)
    extra.update({
        "user": session_info.get("user"),
        "account": session_info.get("account"),
        "expires": session_info.get("expires"),
        "registration_password": password,
        "registration_driver": profile.provider,
        "twofa_status": "active",
        "twofa_error": None,
        "twofa_retry_source_account_id": account_id,
        "codex": codex,
    })
    metadata = prepare_account_save_metadata(email, email_source, extra)
    extra = metadata["extra"]
    if not db.finish_twofa_setup(
        account_id, owner_id=owner_id, expected_email=email, expected_totp_secret="",
        expected_generation=generation, totp_secret=secret, access_token=token, extra=extra,
        email_source=email_source, proxy_used=proxy_used, registration_ip=account.get("registration_ip"),
        account_locale=metadata["account_locale"] or None,
        account_country=metadata["account_country"] or None,
        account_locale_source=metadata["account_locale_source"] or None,
        source_cdk=metadata["source_cdk"],
    ):
        raise _TwofaRetryUncertainError("2FA activation could not be saved; manual reconciliation is required")
    try:
        mark_email_consumed(email)
        _append_batch_archive(
            row_id=account_id, email=email, access_token=token, totp_secret=secret,
            email_source=email_source, proxy_used=proxy_used, extra=extra, batch_dir=None,
        )
        if not db.finalize_twofa_setup(
            account_id, owner_id=owner_id, expected_email=email, expected_totp_secret=secret,
            expected_generation=generation,
        ):
            raise _TwofaRetryPartialError("2FA finalization could not be confirmed")
    except Exception as exc:
        raise _TwofaRetryPartialError("2FA was saved but local finalization needs reconciliation") from exc
    return {
        "ok": True, "status": "success", "email": email, "account_id": account_id,
        "browser_provider": profile.provider, "codex": codex,
    }


@contextmanager
def _retry_browser_profile(
    proxy: str | None,
    *,
    proxy_lane_id: int | None = None,
    lease_owner_id: str | None = None,
) -> Iterator[tuple[object, str | None]]:
    """Open the retry browser with an explicit proxy lease when configured."""
    network = ExitStack()
    profile = None
    try:
        active_proxy, network_mode = network.enter_context(preferred_account_proxy(
            proxy,
            rotating_scope=TWOFA_RETRY_PROXY_SCOPE,
            lane_id=proxy_lane_id,
            lease_owner_id=lease_owner_id,
        ))
        logger.info("[Browser 2FA] network=%s lane=%s", network_mode, proxy_lane_id or "thread")
        profile = open_browser_profile(proxy=active_proxy)
        yield profile, active_proxy
    finally:
        if profile is not None:
            try:
                profile.close()
            except Exception as exc:  # noqa: BLE001 - driver shutdown is best effort.
                logger.debug("[Browser 2FA] driver cleanup failed: %s", type(exc).__name__)
            if getattr(profile, "keep_open", None) is True:
                try:
                    quit_driver = getattr(profile.driver, "quit", None)
                    if callable(quit_driver):
                        quit_driver()
                except Exception as exc:  # noqa: BLE001 - forced recovery shutdown is best effort.
                    logger.debug("[Browser 2FA] forced driver shutdown failed: %s", type(exc).__name__)
            try:
                profile.cleanup()
            except Exception as exc:  # noqa: BLE001 - profile cleanup is best effort.
                logger.debug("[Browser 2FA] profile cleanup failed: %s", type(exc).__name__)
        try:
            network.close()
        except Exception as exc:  # noqa: BLE001 - never mask an uncertain enrollment outcome.
            logger.debug("[Browser 2FA] proxy cleanup failed: %s", type(exc).__name__)


def _run_twofa_retry_in_profile(
    account: dict,
    *,
    profile,
    active_proxy: str | None,
    max_attempts: int,
    owner_id: str,
    generation: str,
) -> dict[str, object]:
    """Try the existing-account login and 2FA flow within one browser profile."""
    _, email, password = _account_credentials(account) or (0, "", "")
    attempts = max(1, int(max_attempts))
    last_error = ""
    for attempt in range(1, attempts + 1):
        try:
            logger.info(
                "[Browser 2FA] Bắt đầu lần đăng nhập tài khoản hiện có thứ %s/%s：%s provider=%s",
                attempt,
                attempts,
                email,
                profile.provider,
            )
            session_info = _login_existing_account(
                profile.driver,
                email,
                password,
                timeout=profile.timeout,
                totp_secret=str(account.get("totp_secret") or "").strip() or None,
                profile=_account_profile(account),
            )
            _matches_identity(session_info, email)
            try:
                secret = setup_2fa_in_page(
                    profile.driver, email, reauth=True, retry_enroll=False,
                )
            except TwofaSetupNotStartedError:
                raise
            except Exception as exc:
                raise _TwofaRetryUncertainError(
                    "2FA enrollment outcome is uncertain; manual reconciliation is required"
                ) from exc
            if not isinstance(secret, str) or not secret.strip():
                raise _TwofaRetryUncertainError(
                    "2FA enrollment returned no secret; manual reconciliation is required"
                )
            try:
                return _finish_retry_setup(
                    account, profile=profile, active_proxy=active_proxy, session_info=session_info,
                    secret=secret, owner_id=owner_id, generation=generation,
                )
            except _TwofaRetryUncertainError:
                raise
            except Exception as exc:
                raise _TwofaRetryUncertainError(
                    "2FA activation or local finalization is uncertain; manual reconciliation is required"
                ) from exc
        except (_TwofaRetryUncertainError, EmptyChatGPTSessionError, LoginEmailOtpRequiredError):
            # Never re-enroll after an ambiguous remote or persistence outcome.
            raise
        except Exception as exc:  # noqa: BLE001 - isolate only proven pre-enrollment failures.
            last_error = f"2FA login or pre-enrollment failed ({type(exc).__name__})"
            logger.warning(
                "[Browser 2FA] Lần %s/%s thất bại：provider=%s error=%s",
                attempt,
                attempts,
                profile.provider,
                last_error,
            )
            if attempt < attempts:
                try:
                    profile.driver.get("https://chatgpt.com/auth/login")
                    human_delay("navigate")
                except Exception as exc:  # noqa: BLE001 - retry navigation is best effort.
                    logger.debug("[Browser 2FA] retry navigation failed: %s", type(exc).__name__)
    return {"ok": False, "status": "failed", "message": last_error}


def run_twofa_retry(
    account: dict,
    *,
    max_attempts: int = _TWOFA_LOGIN_ATTEMPTS,
    browser_restart_attempts: int = _TWOFA_BROWSER_RESTART_ATTEMPTS,
    proxy: str | None = None,
    proxy_lane_id: int | None = None,
    lease_owner_id: str | None = None,
    expected_generation: object = _TWOFA_GENERATION_UNSET,
    expected_credential_generation: object = _TWOFA_GENERATION_UNSET,
) -> dict[str, object]:
    """Claim an existing account before opening any retry resources."""
    try:
        account_id = int(account.get("id") or 0)
    except (TypeError, ValueError):
        account_id = 0
    email = str(account.get("email") or "").strip()
    if not account_id or not email:
        return {"ok": False, "status": "failed", "retryable": False, "message": "账号信息不完整，无法补做 2FA"}
    try:
        current = db.get_account(account_id)
    except Exception as exc:  # noqa: BLE001 - fail closed before acquiring resources.
        logger.warning("[Browser 2FA] account snapshot unavailable: %s", type(exc).__name__)
        return _failure_result(account_id, email, "无法确认账号状态，未开始补做 2FA")
    if not isinstance(current, dict) or str(current.get("email") or "").strip().casefold() != email.casefold():
        return _failure_result(account_id, email, "账号不存在或邮箱已变化，未开始补做 2FA")
    credentials = _account_credentials(current)
    if credentials is None:
        return _failure_result(account_id, email, "账号缺少 OpenAI 登录密码，无法补做 2FA")
    _, email, password = credentials
    supplied_password = str(account.get("registration_password") or "").strip()
    if (supplied_password and supplied_password != password) or str(account.get("totp_secret") or "").strip():
        return _failure_result(account_id, email, "账号凭证已变化，未开始补做 2FA")
    if expected_credential_generation is _TWOFA_GENERATION_UNSET:
        expected_credential_generation = (
            account["credential_generation"]
            if "credential_generation" in account
            else current.get("credential_generation")
        )
    if expected_generation is _TWOFA_GENERATION_UNSET:
        expected_generation = (
            account["twofa_generation"]
            if "twofa_generation" in account
            else current.get("twofa_generation")
        )
    if expected_credential_generation != current.get("credential_generation"):
        return _failure_result(account_id, email, "账号凭证已变化，未开始补做 2FA")
    try:
        browser_attempts = max(1, int(browser_restart_attempts))
        login_attempts = max(1, int(max_attempts))
    except (TypeError, ValueError):
        return _failure_result(account_id, email, "2FA 重试次数无效")
    owner_id = uuid.uuid4().hex
    try:
        claim = db.claim_twofa_change(
            email=email, owner_id=owner_id, expected_account_id=account_id,
            expected_totp_secret="", expected_generation=expected_generation,
            registration_password=password, purpose="setup",
        )
    except Exception as exc:  # noqa: BLE001 - claim may have committed before an error.
        logger.warning("[Browser 2FA] account claim unavailable: %s", type(exc).__name__)
        return _failure_result(account_id, email, "无法确认 2FA 占用状态，请人工核对")
    if not claim:
        return _failure_result(account_id, email, "账号状态已变化或正在处理，未开始补做 2FA")
    generation = claim.get("generation")
    if claim.get("account_id") != account_id or claim.get("created") is not False or not isinstance(generation, str) or not generation:
        return _failure_result(account_id, email, "无法确认 2FA 占用状态，请人工核对")
    try:
        claimed_account = db.get_account(account_id)
    except Exception as exc:  # noqa: BLE001 - never open resources without a verified claim snapshot.
        logger.warning("[Browser 2FA] claimed account snapshot unavailable: %s", type(exc).__name__)
        return _failure_result(account_id, email, "无法确认 2FA 占用状态，请人工核对")
    claimed_credentials = _account_credentials(claimed_account or {})
    if (
        claimed_credentials is None
        or claimed_credentials[0] != account_id
        or claimed_credentials[1].casefold() != email.casefold()
        or claimed_credentials[2] != password
        or claimed_account.get("twofa_generation") != generation
        or claimed_account.get("credential_generation") != expected_credential_generation
    ):
        try:
            released = db.release_twofa_change(
                account_id, owner_id=owner_id, expected_email=email,
                expected_totp_secret="", expected_generation=generation,
            )
        except Exception as exc:  # noqa: BLE001 - an unconfirmed release remains blocked.
            logger.warning("[Browser 2FA] stale claim release unavailable: %s", type(exc).__name__)
            released = False
        if not released:
            return _failure_result(account_id, email, "Không thể xác nhận đã giải phóng quyền giữ chỗ 2FA, hãy kiểm tra thủ công")
        return _failure_result(account_id, email, "账号凭证或状态已变化，未开始补做 2FA")
    current = claimed_account
    current["access_token"] = claim.get("access_token") or ""

    last_error = "2FA login failed before enrollment"
    for browser_attempt in range(1, browser_attempts + 1):
        result = None
        try:
            with _retry_browser_profile(
                proxy,
                proxy_lane_id=proxy_lane_id,
                lease_owner_id=lease_owner_id,
            ) as (profile, active_proxy):
                result = _run_twofa_retry_in_profile(
                    current, profile=profile, active_proxy=active_proxy,
                    max_attempts=login_attempts, owner_id=owner_id, generation=generation,
                )
            if result.get("ok"):
                return result
            last_error = str(result.get("message") or last_error)
        except _TwofaRetryUncertainError as exc:
            if isinstance(exc, _TwofaRetryPartialError):
                return {
                    **_failure_result(account_id, email, "2FA đã lưu nhưng xuất cục bộ hoặc xác nhận cuối thất bại, hãy kiểm tra thủ công"),
                    "partial_success": True,
                }
            return _failure_result(account_id, email, "Chưa xác nhận kết quả 2FA, hãy kiểm tra thủ công và không tự động thử lại")
        except (EmptyChatGPTSessionError, LoginEmailOtpRequiredError) as exc:
            last_error = f"Không thể xác nhận phiên đăng nhập ({type(exc).__name__})"
            break
        except Exception as exc:  # noqa: BLE001 - startup failures precede enrollment.
            if result and result.get("ok"):
                logger.warning("[Browser 2FA] post-success resource cleanup failed: %s", type(exc).__name__)
                return result
            last_error = f"2FA browser startup failed ({type(exc).__name__})"
        if browser_attempt < browser_attempts:
            logger.warning(
                "[Browser 2FA] Đăng nhập hoặc bước trước khi enroll thất bại，khởi động lại trình duyệt（lần %s/%s）: %s",
                browser_attempt, browser_attempts, last_error,
            )
            try:
                human_delay("navigate")
            except Exception as exc:  # noqa: BLE001 - the enrollment has not started.
                last_error = f"2FA retry preparation failed ({type(exc).__name__})"
                break
    try:
        released = db.release_twofa_change(
            account_id, owner_id=owner_id, expected_email=email, expected_totp_secret="",
            expected_generation=generation,
        )
    except Exception as exc:  # noqa: BLE001 - an unconfirmed release remains blocked.
        logger.warning("[Browser 2FA] account release unavailable: %s", type(exc).__name__)
        released = False
    if not released:
        return _failure_result(account_id, email, "Không thể xác nhận đã giải phóng quyền giữ chỗ 2FA, hãy kiểm tra thủ công")
    return _failure_result(account_id, email, last_error)

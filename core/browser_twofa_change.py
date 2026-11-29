"""Browser lifecycle for replacing an existing ChatGPT TOTP factor."""
from __future__ import annotations

import base64
import binascii
import logging
import re
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack

from core import browser_twofa_security_cleanup as security_cleanup
from core import db, twofa_change_cleanup, twofa_change_post_auth
from core.account_network import preferred_account_proxy
from core.browser_session_cookies import capture_browser_cookies
from core.personal_info_security_cleanup import run_pre_change_security_cleanup
from core.twofa_diagnostics import safe_twofa_diagnostic_code
from core.account_security import (
    TwofaChangeInput,
    change_twofa_in_browser,
)
from core.browser_profile import (
    configured_browser_profile_provider,
    open_browser_profile,
)
from core.rotating_proxy_runtime import (
    TWOFA_CHANGE_PROXY_SCOPE,
    prepare_rotating_proxy_lanes,
)

logger = logging.getLogger(__name__)

# Recoverable browser/session failures may get a fresh profile. Keep the
# bound small because each attempt can consume a mailbox OTP and proxy capacity.
_TWOFA_CHANGE_BROWSER_RESTART_ATTEMPTS = 3
_TWOFA_CHANGE_LOCKS_GUARD = threading.Lock()
_TWOFA_CHANGE_ACTIVE: set[str] = set()


def _notify_progress(
    callback: Callable[[int, dict[str, object]], None] | None,
    index: int | None,
    update: dict[str, object],
) -> None:
    if callback is None or index is None:
        return
    try:
        callback(index, dict(update))
    except Exception:  # noqa: BLE001 - progress callbacks must not alter account state.
        logger.debug("Gọi hàm cập nhật tiến độ 2FA thất bại")


def _redacted_error(message: object, item: TwofaChangeInput, *extra_secrets: str) -> str:
    output = str(message or "")
    for secret in sorted((value for value in (item.password, item.current_totp_secret, *extra_secrets) if value),
                         key=len, reverse=True):
        output = output.replace(secret, "[redacted]")
    return re.sub(r"\b\d{6,8}\b", "[redacted-code]", output)[:400]


def _normalized_totp_secret(value: object) -> str:
    """Normalize presentation-only separators and Base32 padding before comparing seeds."""
    compact = re.sub(r"[\s-]+", "", str(value or "")).strip().upper()
    if not compact:
        return ""
    padded = compact + "=" * (-len(compact) % 8)
    try:
        return base64.b32encode(base64.b32decode(padded, casefold=True)).decode("ascii").rstrip("=")
    except (binascii.Error, ValueError):
        return compact


def _log_terminal_result(result: object) -> None:
    if not isinstance(result, dict):
        logger.error("[2FA] Kết quả cuối không hợp lệ")
        return
    cleanup = result.get("security_cleanup")
    cleanup_status = cleanup.get("status") if isinstance(cleanup, dict) else "none"
    logger.info(
        "[2FA] Kết quả cuối: account_id=%s status=%s diagnostic=%s remote_disabled=%s "
        "persisted=%s cleanup_status=%s rotation_skipped=%s",
        result.get("account_id") if type(result.get("account_id")) is int else "unknown",
        "success" if result.get("ok") is True else "failed",
        safe_twofa_diagnostic_code(result.get("diagnostic_code")) or "unknown",
        result.get("remote_disabled") is True,
        result.get("persisted") is True,
        cleanup_status if isinstance(cleanup_status, str) else "unknown",
        result.get("rotation_skipped") is True,
    )


def _record_remote_disable_failure(
    account_id: int,
    item: TwofaChangeInput,
    result: dict[str, object],
    *, owner_id: str, expected_totp_secret: str, expected_generation: str,
) -> dict[str, object]:
    """Clear the local factor after a remote disable cannot be completed."""
    result["persisted"] = False
    error = _redacted_error(result.get("error"), item, str(result.get("new_totp_secret") or ""))
    try:
        persisted = db.update_account_2fa(
            account_id,
            status="failed",
            totp_secret=None,
            error=f"remote 2FA disabled; replacement failed: {error}",
            activation_not_submitted=True, rotation_owner_id=owner_id,
            expected_email=item.email, expected_totp_secret=expected_totp_secret,
            expected_generation=expected_generation, registration_password=item.password,
        )
    except Exception as exc:  # noqa: BLE001 - preserve the remote failure result.
        result["warning"] = _redacted_error(exc, item)
        result["retryable"] = False
        return result
    if not persisted:
        result["warning"] = "local 2FA failure state was not updated"
        result["retryable"] = False
    return result


def _should_resume_after_remote_disable(account: dict) -> bool:
    """Identify a failed replacement whose old remote factor is already off."""
    error = str(account.get("twofa_error") or "").strip().casefold()
    return (
        str(account.get("twofa_status") or "").strip().casefold() == "failed"
        and not str(account.get("totp_secret") or "").strip()
        and account.get("twofa_activation_not_submitted") is True
        and error.startswith("remote 2fa disabled; replacement failed:")
    )


def run_twofa_change(
    item: TwofaChangeInput,
    *,
    proxy_lane_id: int | None = None,
    progress_callback: Callable[[int, dict[str, object]], None] | None = None,
    progress_index: int | None = None,
    login_codex_after_change: bool = False,
    cleanup_only: bool = False,
) -> dict[str, object]:
    """Run one account's 2FA change without overlapping another call for it."""
    key = str(item.email or "").strip().casefold()
    with _TWOFA_CHANGE_LOCKS_GUARD:
        if key in _TWOFA_CHANGE_ACTIVE:
            return {
                "ok": False,
                "persisted": False,
                "email": item.email,
                "busy": True,
                "retryable": True,
                "error": "Tài khoản này đang thay đổi 2FA; vui lòng thử lại sau.",
            }
        _TWOFA_CHANGE_ACTIVE.add(key)
    try:
        result = _run_twofa_change(
            item,
            proxy_lane_id=proxy_lane_id,
            progress_callback=progress_callback,
            progress_index=progress_index,
            login_codex_after_change=login_codex_after_change,
            cleanup_only=cleanup_only,
        )
        _log_terminal_result(result)
        return result
    finally:
        with _TWOFA_CHANGE_LOCKS_GUARD:
            _TWOFA_CHANGE_ACTIVE.discard(key)


def _run_twofa_change(
    item: TwofaChangeInput,
    *,
    proxy_lane_id: int | None = None,
    progress_callback: Callable[[int, dict[str, object]], None] | None = None,
    progress_index: int | None = None,
    login_codex_after_change: bool = False,
    cleanup_only: bool = False,
) -> dict[str, object]:
    """Replace one account's TOTP and upsert its local persistence row."""
    _notify_progress(
        progress_callback,
        progress_index,
        {"status": "running", "detail": "Đang chuẩn bị phiên xử lý"},
    )
    account = db.get_account_by_email(item.email)
    if account is None and cleanup_only:
        return {
            "ok": False, "persisted": False, "email": item.email, "retryable": False,
            "error": "Không tìm thấy trạng thái dọn bảo mật đã lưu; cần đối soát thủ công.",
        }
    is_new_account = account is None
    account_id_value = (account or {}).get("id")
    if account is not None and account_id_value is None:
        return {"ok": False, "persisted": False, "email": item.email, "error": "account id missing"}
    account_id = int(account_id_value) if account_id_value is not None else 0
    stored_access_token = str((account or {}).get("access_token") or "").strip()
    if account and "twofa_change_in_flight" in account:
        return {
            "ok": False, "persisted": False, "email": item.email, "account_id": account_id,
            "retryable": False,
            "error": "Trạng thái đổi 2FA trước đó chưa rõ; cần đối soát thủ công.",
        }
    cleanup_stage = twofa_change_cleanup.resume_stage(account)
    if cleanup_stage and twofa_change_cleanup.cleanup_requires_reconciliation(cleanup_stage):
        return twofa_change_cleanup.blocked_result(
            item.email, account_id,
            "Bước bảo mật trước đó chưa rõ kết quả; cần đối soát thủ công trước khi tiếp tục.",
            stage=cleanup_stage,
        )
    saved_secret = str((account or {}).get("totp_secret") or "").strip()
    if cleanup_stage and (
        not saved_secret or str((account or {}).get("twofa_status") or "").strip().casefold() != "active"
    ):
        return twofa_change_cleanup.blocked_result(
            item.email, account_id,
            "Không tìm thấy 2FA mới đã lưu; cần đối soát thủ công trước khi tiếp tục.",
            stage=cleanup_stage, totp_saved=False,
        )
    if cleanup_stage:
        return twofa_change_cleanup.resume_cleanup(
            account_id=account_id,
            item=item,
            totp_secret=saved_secret,
            access_token=stored_access_token,
            stage=cleanup_stage,
            claim_owner_id=uuid.uuid4().hex, generation=str(account.get("twofa_generation") or ""),
            previous=account.get("twofa_security_cleanup") or {},
            proxy_lane_id=proxy_lane_id,
            progress_callback=progress_callback,
            progress_index=progress_index,
            preferred_proxy=preferred_account_proxy,
            configured_provider=configured_browser_profile_provider,
            open_profile=open_browser_profile,
            cleanup_runner=security_cleanup.run_twofa_security_cleanup,
        )

    if cleanup_only:
        cleanup = (account or {}).get("twofa_security_cleanup")
        if (
            isinstance(cleanup, dict)
            and cleanup.get("status") == "complete"
            and cleanup.get("passkeys_removed") is True
            and cleanup.get("logout_all_confirmed") is True
            and cleanup.get("access_token_saved") is True
            and saved_secret
            and str((account or {}).get("twofa_status") or "").strip().casefold() == "active"
        ):
            return {
                "ok": True, "persisted": True, "email": item.email, "account_id": account_id,
                "twofa_updated": True, "rotation_skipped": True,
                "security_cleanup_required": True, "access_token_saved": True,
                "security_cleanup": {
                    "status": "complete", "passkeys_removed": True, "logout_all_confirmed": True,
                    "removed_count": cleanup.get("removed_count", 0), "error": None, "retryable": False,
                },
            }
        return twofa_change_cleanup.blocked_result(
            item.email, account_id,
            "Không tìm thấy trạng thái dọn bảo mật hoàn chỉnh; cần đối soát thủ công.",
        )

    resume_after_remote_disable = bool(account and _should_resume_after_remote_disable(account))
    if account and str(account.get("twofa_error") or "").strip().casefold().startswith(
        "remote 2fa disabled; replacement failed:"
    ) and not resume_after_remote_disable:
        return {
            "ok": False, "persisted": False, "email": item.email, "account_id": account_id,
            "retryable": False, "error": "Trạng thái kích hoạt 2FA chưa rõ; cần đối soát thủ công.",
        }
    rotation_owner = uuid.uuid4().hex
    snapshot_secret = str((account or {}).get("totp_secret") or "").strip() if account else str(item.current_totp_secret or "").strip()
    comparison_secret = snapshot_secret or str(item.current_totp_secret or "").strip()
    if account and not resume_after_remote_disable and snapshot_secret and _normalized_totp_secret(snapshot_secret) != _normalized_totp_secret(item.current_totp_secret):
        return {"ok": False, "persisted": False, "email": item.email, "account_id": account_id,
                "retryable": False, "error": "Mã 2FA đã lưu không khớp yêu cầu; cần kiểm tra lại."}
    try:
        claim = db.claim_twofa_change(
            email=item.email, owner_id=rotation_owner, expected_account_id=account_id if account else None,
            expected_totp_secret=snapshot_secret, expected_generation=(account or {}).get("twofa_generation"),
            registration_password=item.password, resume_after_remote_disable=resume_after_remote_disable,
        )
    except Exception:  # noqa: BLE001 - never start without a durable claim.
        claim = None
    if not claim:
        return {"ok": False, "persisted": False, "email": item.email, "account_id": account_id or None,
                "retryable": False, "error": "Trạng thái tài khoản đã thay đổi; cần kiểm tra trước khi đổi 2FA."}
    account_id = int(claim["account_id"])
    is_new_account = bool(claim["created"])
    rotation_generation = str(claim["generation"])
    stored_access_token = str(claim.get("access_token") or "").strip()
    remote_disabled_seen = resume_after_remote_disable
    remote_started = False

    profile = None
    attempt_network: ExitStack | None = None
    try:
        def report_cleanup(detail: str) -> None:
            _notify_progress(progress_callback, progress_index, {"status": "running", "detail": detail})

        _notify_progress(
            progress_callback,
            progress_index,
            {"status": "running", "detail": "Đang đăng nhập và dọn bảo mật (xóa passkey, đăng xuất mọi thiết bị)"},
        )
        result: dict[str, object] | None = None
        browser_provider = ""
        last_error = ""
        last_access_token = ""
        pre_cleanup: dict[str, object] | None = None
        session_cookies: list[dict[str, object]] = []
        for browser_attempt in range(1, _TWOFA_CHANGE_BROWSER_RESTART_ATTEMPTS + 1):
            profile = None
            attempt_network = ExitStack()
            try:
                active_proxy, network_mode = attempt_network.enter_context(preferred_account_proxy(
                    None,
                    rotating_scope=TWOFA_CHANGE_PROXY_SCOPE,
                    lane_id=proxy_lane_id,
                    lease_owner_id=f"twofa-change:{account_id}",
                ))
                if active_proxy is not None and configured_browser_profile_provider() == "skyvern":
                    raise RuntimeError(
                        "Skyvern không hỗ trợ route proxy hiện tại; chưa bắt đầu đổi 2FA. Hãy chọn route direct rõ ràng hoặc provider hỗ trợ proxy."
                    )
                logger.info("[2FA] chế độ mạng=%s, luồng=%s", network_mode, proxy_lane_id or "mặc định")
                profile = (
                    open_browser_profile(proxy=active_proxy)
                    if active_proxy is not None
                    else open_browser_profile()
                )
                if str(getattr(profile, "provider", "") or "").strip().lower() == "skyvern" and active_proxy is not None:
                    raise RuntimeError(
                        "Skyvern không hỗ trợ route proxy hiện tại; không thể bắt đầu đổi 2FA khi chưa có phiên direct được chọn rõ ràng"
                    )
                browser_provider = str(getattr(profile, "provider", "") or "")
                # Phase 1: Login -> remove all passkeys -> logout all devices BEFORE touching 2FA.
                pre_cleanup_ok = True
                if not resume_after_remote_disable:
                    pre_cleanup = run_pre_change_security_cleanup(
                        profile.driver,
                        email=item.email,
                        password=item.password,
                        totp_secret=item.current_totp_secret,
                        cleanup_runner=security_cleanup.run_twofa_security_cleanup,
                        progress=report_cleanup,
                    )
                    logger.info(
                        "[2FA] Kết quả dọn bảo mật trước khi đổi 2FA: account_id=%s status=%s passkeys_removed=%s logout_all_confirmed=%s",
                        account_id,
                        pre_cleanup.get("status") if isinstance(pre_cleanup.get("status"), str) else "unknown",
                        pre_cleanup.get("passkeys_removed") is True,
                        pre_cleanup.get("logout_all_confirmed") is True,
                    )
                    if (
                        pre_cleanup.get("status") != "complete"
                        or pre_cleanup.get("passkeys_removed") is not True
                        or pre_cleanup.get("logout_all_confirmed") is not True
                    ):
                        diag = str(pre_cleanup.get("diagnostic_code") or pre_cleanup.get("error") or "cleanup_failed")
                        last_error = diag
                        result = {
                            "ok": False,
                            "email": item.email,
                            "remote_disabled": False,
                            "remote_change_not_started": True,
                            "twofa_updated": False,
                            "security_cleanup_required": False,
                            "security_cleanup": pre_cleanup,
                            "diagnostic_code": diag,
                            "retryable": pre_cleanup.get("retryable") is True,
                            "error": diag,
                        }
                        pre_cleanup_ok = False
                    else:
                        _notify_progress(
                            progress_callback,
                            progress_index,
                            {"status": "running", "detail": "Đã xóa passkey và đăng xuất mọi thiết bị; đang đăng nhập lại và đổi 2FA"},
                        )
                if pre_cleanup_ok:
                    # Phase 2: Fresh login -> rotate 2FA -> keep live session to save token & cookies.
                    change_kwargs = {
                        "proxy": active_proxy,
                        "access_token": "" if pre_cleanup is not None else (last_access_token or stored_access_token),
                        "allow_oauth_fallback": True,
                        "keep_session": True,
                    }
                    if resume_after_remote_disable:
                        change_kwargs["resume_after_remote_disable"] = True
                    remote_started = True
                    result = change_twofa_in_browser(profile.driver, item, **change_kwargs)
                    last_error = str(result.get("error") or "")
                    last_access_token = str(result.get("access_token") or "").strip() or last_access_token
                    remote_disabled_seen = remote_disabled_seen or bool(result.get("remote_disabled"))
                    if bool(result.get("ok")) and not resume_after_remote_disable:
                        session_cookies = capture_browser_cookies(profile.driver)
            except Exception as exc:  # noqa: BLE001 - retry browser startup/flow failures.
                last_error = _redacted_error(f"{type(exc).__name__}: {exc}", item)
                result = {
                    "ok": False,
                    "email": item.email,
                    "remote_disabled": remote_disabled_seen,
                    "error": last_error,
                }
            finally:
                if result is None or not bool(result.get("ok")):
                    # Failed attempts tear down immediately; a successful attempt
                    # keeps the browser and proxy lease open for the plan check.
                    if profile is not None:
                        try:
                            profile.close()
                        except Exception:  # noqa: BLE001 - cleanup must not mask result.
                            logger.debug("Dọn dẹp trình điều khiển trình duyệt thất bại")
                        try:
                            profile.cleanup()
                        except Exception:  # noqa: BLE001 - cleanup must not mask result.
                            logger.debug("Dọn dẹp hồ sơ trình duyệt thất bại")
                    profile = None
                    try:
                        if attempt_network is not None:
                            attempt_network.close()
                    except Exception:  # noqa: BLE001 - proxy release must not mask the account result.
                        logger.debug("Giải phóng lượt thuê proxy 2FA thất bại")
                    attempt_network = None

            if remote_started or result.get("ok") or result.get("retryable") is False:
                break
            if browser_attempt < _TWOFA_CHANGE_BROWSER_RESTART_ATTEMPTS:
                logger.warning(
                    "[2FA] Đăng nhập hoặc thay đổi 2FA thất bại; khởi động lại hồ sơ (%s/%s)",
                    browser_attempt + 1,
                    _TWOFA_CHANGE_BROWSER_RESTART_ATTEMPTS,
                )
        if result is None:
            result = {
                "ok": False,
                "persisted": False,
                "email": item.email,
                "error": "2FA browser flow did not return a result",
            }
        if last_access_token and not result.get("access_token"):
            result["access_token"] = last_access_token
        access_token = str(result.pop("access_token", "") or "").strip()
        token_persisted = False
        result["access_token_saved"] = False
        result["account_id"] = account_id
        result["browser_provider"] = browser_provider
        if not bool(result.get("ok")):
            if remote_started:
                if result.get("remote_disabled") and result.get("activation_not_submitted") is True:
                    result = _record_remote_disable_failure(
                        account_id, item, result, owner_id=rotation_owner,
                        expected_totp_secret=snapshot_secret, expected_generation=rotation_generation,
                    )
                elif result.get("remote_disabled") is False and result.get("remote_change_not_started") is True:
                    token_saved: list[bool] = []
                    token_args = {
                        "access_token": access_token, "expected_access_token": stored_access_token,
                        "expected_token_generation": claim.get("token_generation"), "token_saved": token_saved,
                    } if access_token else {}
                    try:
                        released = db.release_twofa_change(
                            account_id, owner_id=rotation_owner, expected_email=item.email,
                            expected_totp_secret=snapshot_secret, expected_generation=rotation_generation,
                            failure_error=_redacted_error(result.get("error"), item) if is_new_account else None,
                            **token_args,
                        )
                    except Exception:  # noqa: BLE001 - an unconfirmed release must remain blocked.
                        released = False
                    result["access_token_saved"] = released and token_saved == [True]
                    result["persisted"] = False
                    if not released:
                        result["retryable"] = False
                        result["warning"] = "Không thể xác nhận trạng thái đổi 2FA; cần đối soát thủ công."
                else:
                    result["persisted"] = False
                    result["retryable"] = False
                    result["warning"] = "Trạng thái đổi 2FA chưa rõ; cần đối soát thủ công."
            else:
                try:
                    released = db.release_twofa_change(
                        account_id, owner_id=rotation_owner, expected_email=item.email,
                        expected_totp_secret=snapshot_secret, expected_generation=rotation_generation,
                        failure_error=_redacted_error(result.get("error"), item) if is_new_account else None,
                    )
                except Exception:  # noqa: BLE001 - ownership stays blocked on failure.
                    released = False
                result["persisted"] = False
                if not released:
                    result["retryable"] = False
            if login_codex_after_change:
                twofa_change_post_auth.record_skipped_change(item.email, result)
            return result


        new_secret = str(result.get("new_totp_secret") or "").strip()
        if not new_secret:
            result.update({
                "ok": False, "persisted": False, "twofa_updated": False, "retryable": False,
                "diagnostic_code": "twofa_setup_failed",
                "error": "new TOTP secret was empty; manual reconciliation required",
            })
            return result
        if _normalized_totp_secret(new_secret) == _normalized_totp_secret(comparison_secret):
            result.update({
                "ok": False, "persisted": False, "twofa_updated": False, "retryable": False,
                "diagnostic_code": "twofa_secret_unchanged",
                "error": "The newly enrolled TOTP secret matched the previous secret; manual reconciliation required",
            })
            return result
        pre_cleanup_complete = bool(
            isinstance(pre_cleanup, dict)
            and pre_cleanup.get("status") == "complete"
            and pre_cleanup.get("passkeys_removed") is True
            and pre_cleanup.get("logout_all_confirmed") is True
        )
        cleanup_owner = "" if pre_cleanup_complete else uuid.uuid4().hex
        cleanup_payload = (
            {
                "status": "complete",
                "passkeys_removed": True,
                "logout_all_confirmed": True,
                "removed_count": int(pre_cleanup.get("removed_count") or 0) if isinstance(pre_cleanup, dict) else 0,
                "access_token_saved": bool(access_token),
            }
            if pre_cleanup_complete
            else {
                "status": "pending",
                "passkeys_removed": False,
                "logout_all_confirmed": False,
                "removed_count": 0,
                "access_token_saved": bool(access_token),
            }
        )
        try:
            persisted = db.update_account_2fa(
                account_id,
                status="active",
                totp_secret=new_secret,
                error=None,
                registration_password=item.password,
                rotation_owner_id=rotation_owner, expected_email=item.email,
                expected_totp_secret=snapshot_secret, expected_generation=rotation_generation,
                claim_owner_id=cleanup_owner or None, access_token=access_token,
                session_cookies=session_cookies or None,
                security_cleanup=cleanup_payload,
            )
        except Exception as exc:  # noqa: BLE001 - remote result must remain visible.
            persisted = False
            result["warning"] = _redacted_error(exc, item, new_secret)
        result["persisted"] = persisted
        token_persisted = bool(persisted and access_token)
        result["access_token_saved"] = token_persisted
        result["cookies_saved"] = bool(persisted and session_cookies)
        result["twofa_updated"] = True
        result["security_cleanup_required"] = True
        if not persisted:
            result["ok"] = False
            result["twofa_updated"] = False
            result["diagnostic_code"] = "local_totp_persistence_failed"
            result["warning"] = result.get("warning") or "local 2FA persistence was not updated"
            result["retryable"] = False
            logger.error(
                "[2FA] Ghi nhận thay đổi cục bộ thất bại: account_id=%s stage=local_persistence code=local_totp_persistence_failed remote_disabled=%s",
                account_id, result.get("remote_disabled") is True,
            )
            if login_codex_after_change:
                twofa_change_post_auth.record_skipped_change(item.email, result)
            return result

        logger.info(
            "[2FA] Đã ghi nhận xoay TOTP mới: account_id=%s stage=rotation_persisted remote_disabled=%s token_saved=%s cookies_saved=%s",
            account_id, result.get("remote_disabled") is True, token_persisted, result["cookies_saved"],
        )

        try:
            twofa_change_post_auth.run_twofa_post_auth(
                account_id=account_id,
                item=item,
                access_token=access_token if token_persisted else "",
                profile=profile,
                active_proxy=active_proxy,
                new_totp_secret=new_secret,
                persisted=bool(result.get("persisted")),
                login_codex_after_change=login_codex_after_change,
                progress_callback=progress_callback,
                progress_index=progress_index,
                result=result,
            )
        except Exception:  # noqa: BLE001 - post-auth errors must not undo rotation.
            logger.error("Tác vụ tiếp theo sau xác thực 2FA thất bại")
            if login_codex_after_change:
                twofa_change_post_auth.record_failed_codex(item.email, result)

        if pre_cleanup_complete:
            result["security_cleanup"] = {
                **pre_cleanup,
                "access_token_saved": token_persisted,
            }
            if not token_persisted:
                result["ok"] = False
                result["retryable"] = False
                result["diagnostic_code"] = "access_token_not_saved"
                result["error"] = "Không thể xác nhận trạng thái lưu access token"
            return result

        if not token_persisted:
            released = twofa_change_cleanup.release_claim(
                account_id, cleanup_owner, email=item.email, totp_secret=new_secret, generation=rotation_generation,
            )
            twofa_change_cleanup.apply_cleanup_result(result, {
                "status": "failed", "passkeys_removed": False, "logout_all_confirmed": False,
                "removed_count": 0, "error": "Chưa lưu được access token; hãy thử lại dọn bảo mật.",
                "diagnostic_code": "access_token_not_saved",
                "retryable": released,
            })
            logger.warning(
                "[2FA] Dọn bảo mật chưa chạy vì access token chưa được lưu: account_id=%s code=access_token_not_saved",
                account_id,
            )
            return result

        cleanup = twofa_change_cleanup.run_cleanup(
            profile.driver, account_id=account_id, email=item.email,
            password=item.password, totp_secret=new_secret,
            access_token=access_token if token_persisted else stored_access_token, stage="pending",
            claim_owner_id=cleanup_owner, generation=rotation_generation,
            cleanup_runner=security_cleanup.run_twofa_security_cleanup,
            progress=report_cleanup,
        )
        twofa_change_cleanup.apply_cleanup_result(result, cleanup)
        logger.info(
            "[2FA] Kết quả dọn bảo mật: account_id=%s status=%s passkeys_removed=%s logout_all_confirmed=%s",
            account_id,
            cleanup.get("status") if isinstance(cleanup.get("status"), str) else "unknown",
            cleanup.get("passkeys_removed") is True,
            cleanup.get("logout_all_confirmed") is True,
        )
        return result
    except Exception as exc:  # noqa: BLE001 - isolate each account in a batch.
        result = {
            "ok": False,
            "persisted": False,
            "email": item.email,
            "account_id": account_id,
            "diagnostic_code": "cleanup_failed" if remote_started else "browser_session_missing",
            "error": _redacted_error(exc, item),
        }
        logger.error(
            "[2FA] Worker gặp lỗi: account_id=%s stage=%s code=%s exception=%s remote_disabled=%s",
            account_id, "post_rotation" if remote_started else "browser_start",
            result["diagnostic_code"], type(exc).__name__, remote_disabled_seen,
        )
        if remote_started:
            result["retryable"] = False
        else:
            try:
                released = db.release_twofa_change(
                    account_id, owner_id=rotation_owner, expected_email=item.email,
                    expected_totp_secret=snapshot_secret, expected_generation=rotation_generation,
                    failure_error=_redacted_error(exc, item) if is_new_account else None,
                )
            except Exception:  # noqa: BLE001 - retain an uncertain claim.
                released = False
            if not released:
                result["retryable"] = False
        return result
    finally:
        if profile is not None:
            try:
                profile.close()
            except Exception:  # noqa: BLE001 - local cleanup must not mask the result.
                logger.debug("Dọn dẹp trình điều khiển trình duyệt thất bại")
            try:
                profile.cleanup()
            except Exception:  # noqa: BLE001 - local cleanup must not mask the result.
                logger.debug("Dọn dẹp hồ sơ trình duyệt thất bại")
        if attempt_network is not None:
            try:
                attempt_network.close()
            except Exception:  # noqa: BLE001 - proxy release must not mask the account result.
                logger.debug("Giải phóng lượt thuê proxy 2FA thất bại")


def run_twofa_change_batch(
    items: list[TwofaChangeInput],
    *,
    workers: int = 1,
    progress_callback: Callable[[int, dict[str, object]], None] | None = None,
    login_codex_after_change: bool = False,
    cleanup_only_indexes: set[int] | None = None,
) -> list[dict[str, object]]:
    """Run isolated configured browser sessions concurrently in input order."""
    max_workers = max(1, min(4, int(workers or 1), len(items) or 1))
    for index, item in enumerate(items):
        _notify_progress(
            progress_callback,
            index,
            {"status": "queued", "email": item.email, "detail": "Đang chờ luồng xử lý"},
        )
    if items:
        prepare_rotating_proxy_lanes(max_workers, scope=TWOFA_CHANGE_PROXY_SCOPE)
    results: list[dict[str, object] | None] = [None] * len(items)
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="twofa-change") as executor:
        futures = {}
        for index, item in enumerate(items):
            kwargs = {
                "proxy_lane_id": index % max_workers,
                "progress_callback": progress_callback,
                "progress_index": index,
            }
            if login_codex_after_change:
                kwargs["login_codex_after_change"] = True
            if cleanup_only_indexes is not None and index in cleanup_only_indexes:
                kwargs["cleanup_only"] = True
            futures[executor.submit(run_twofa_change, item, **kwargs)] = index
        for future in as_completed(futures):
            index = futures[future]
            try:
                result = future.result()
            except Exception as exc:  # noqa: BLE001 - isolate unexpected worker failures.
                item = items[index]
                result = {
                    "ok": False,
                    "persisted": False,
                    "email": item.email,
                    "error": _redacted_error(f"{type(exc).__name__}: {exc}", item),
                }
            results[index] = result
            status = "success" if (
                result.get("ok")
                and result.get("persisted", True)
                and result.get("access_token_saved", True)
            ) else (
                "partial_failure" if result.get("remote_disabled") else "failed"
            )
            _notify_progress(
                progress_callback,
                index,
                {
                    "status": status,
                    "email": items[index].email,
                    "detail": result.get("error") or result.get("warning") or "Đã hoàn tất xử lý",
                    "result": result,
                },
            )
    return [result for result in results if result is not None]

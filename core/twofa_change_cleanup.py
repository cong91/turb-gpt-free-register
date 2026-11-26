"""Coordinate mandatory security cleanup after a persisted TOTP replacement."""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from core import db
from core.browser_chatgpt_session import _read_chatgpt_session_once
from core.twofa_diagnostics import safe_twofa_diagnostic_code

logger = logging.getLogger(__name__)

_PENDING_STAGES = frozenset({"pending", "passkeys_removed"})
_UNCERTAIN_STAGES = frozenset({"passkey_submitted", "logout_submitted", "uncertain"})


def resume_stage(account: dict | None) -> str | None:
    """Return the checkpoint for an unfinished cleanup, if one exists."""
    if not isinstance(account, dict) or "twofa_security_cleanup" not in account:
        return None
    cleanup = account["twofa_security_cleanup"]
    if not isinstance(cleanup, dict):
        return "uncertain"
    status = cleanup.get("status")
    if status in _PENDING_STAGES | _UNCERTAIN_STAGES:
        return str(status)
    if status == "complete":
        if (
            cleanup.get("passkeys_removed") is not True
            or cleanup.get("logout_all_confirmed") is not True
        ):
            return "uncertain"
        return "complete" if cleanup.get("access_token_saved") is not True else None
    return "uncertain"


def blocked_result(
    email: str, account_id: int, reason: str, *, stage: str = "uncertain",
    totp_saved: bool = True,
) -> dict[str, object]:
    """Keep an already changed TOTP visible without repeating an uncertain action."""
    diagnostic_code = {
        "Trạng thái đổi 2FA trước đó chưa rõ; cần đối soát thủ công.": "browser_session_verification_failed",
        "Bước bảo mật trước đó chưa rõ kết quả; cần đối soát thủ công trước khi tiếp tục.": "resume_requires_reconciliation",
        "Không tìm thấy 2FA mới đã lưu; cần đối soát thủ công trước khi tiếp tục.": "local_totp_persistence_failed",
        "Không tìm thấy trạng thái dọn bảo mật hoàn chỉnh; cần đối soát thủ công.": "resume_stage_unknown",
    }.get(reason)
    return {
        "ok": False,
        "rotation_skipped": True,
        "email": email,
        "account_id": account_id,
        "persisted": totp_saved is True,
        "twofa_updated": totp_saved is True,
        "security_cleanup_required": True,
        "security_cleanup": {
            "status": "uncertain",
            "passkeys_removed": stage == "logout_submitted",
            "logout_all_confirmed": False,
            "removed_count": 0,
            "error": reason,
            "retryable": False,
        },
        "retryable": False,
        "error": reason,
        **({"diagnostic_code": diagnostic_code} if diagnostic_code else {}),
    }


def cleanup_requires_reconciliation(stage: str) -> bool:
    return stage not in _PENDING_STAGES | {"complete"}


def release_claim(account_id: int, owner_id: str, *, email: str, totp_secret: str, generation: str) -> bool:
    """Release ownership only at a durably safe cleanup checkpoint."""
    try:
        return db.release_twofa_security_cleanup_claim(
            account_id, owner_id=owner_id, expected_email=email,
            expected_totp_secret=totp_secret, expected_generation=generation,
        )
    except Exception:  # noqa: BLE001 - keep the account blocked rather than guessing.
        logger.warning("Không thể giải phóng quyền sở hữu bền vững cho tác vụ dọn bảo mật")
        return False


def ensure_browser_identity(driver: Any, *, email: str, password: str, totp_secret: str) -> str:
    """Reuse or establish a matching browser session and return its token."""
    from core.browser_twofa_login import _login_existing_account

    current = str(getattr(driver, "current_url", "") or "")
    try:
        url = urlsplit(current)
        trusted_app = (
            url.scheme == "https"
            and url.netloc.casefold() in {"chatgpt.com", "chatgpt.com:443"}
            and (url.path == "/" or url.path.startswith("/settings"))
        )
    except ValueError:
        trusted_app = False
    if not trusted_app:
        driver.get("https://chatgpt.com/")

    session = _read_chatgpt_session_once(driver)
    if not isinstance(session, dict):
        raise TypeError("Không thể xác minh phiên ChatGPT")
    user = session.get("user")
    if session.get("accessToken") or user:
        actual_email = user.get("email") if isinstance(user, dict) else None
        token = session.get("accessToken")
        if (
            not isinstance(actual_email, str) or actual_email.strip().casefold() != email.strip().casefold()
            or not isinstance(token, str) or not token.strip()
        ):
            raise RuntimeError("Tài khoản trong phiên trình duyệt không khớp")
        return token.strip()
    if set(session) - {"_http_status"}:
        raise RuntimeError("Không thể xác minh phiên ChatGPT")

    session = _login_existing_account(driver, email, password, totp_secret=totp_secret)
    user = session.get("user") if isinstance(session, dict) else None
    actual_email = user.get("email") if isinstance(user, dict) else None
    token = session.get("accessToken") if isinstance(session, dict) else None
    if (
        not isinstance(actual_email, str) or actual_email.strip().casefold() != email.strip().casefold()
        or not isinstance(token, str) or not token.strip()
    ):
        raise RuntimeError("Tài khoản trong phiên trình duyệt không khớp")
    return token.strip()


def run_cleanup(
    driver: Any,
    *,
    account_id: int,
    email: str,
    password: str,
    totp_secret: str,
    access_token: str,
    stage: str,
    removed_count: int = 0,
    access_token_saved: bool = True,
    claim_owner_id: str,
    generation: str,
    cleanup_runner: Callable[..., dict[str, object]],
    progress: Callable[[str], None] | None = None,
) -> dict[str, object]:
    """Run cleanup while holding a previously acquired durable claim."""
    owner = str(claim_owner_id or "").strip()
    if not owner or stage not in _PENDING_STAGES:
        return {
            "status": "uncertain", "passkeys_removed": False, "logout_all_confirmed": False,
            "removed_count": 0, "access_token_saved": access_token_saved is True,
            "error": "Không thể xác nhận quyền dọn bảo mật", "retryable": False,
        }
    previous_count = max(0, removed_count) if type(removed_count) is int else 0
    try:
        owned = db.owns_twofa_security_cleanup_claim(
            account_id, owner_id=owner, stage=stage, email=email,
            totp_secret=totp_secret, generation=generation, removed_count=previous_count,
        )
    except Exception:  # noqa: BLE001 - never open an unowned browser workflow.
        owned = False
    if not owned:
        return {
            "status": "uncertain", "passkeys_removed": False, "logout_all_confirmed": False,
            "removed_count": previous_count, "access_token_saved": access_token_saved is True,
            "error": "Không thể xác nhận quyền dọn bảo mật", "retryable": False,
        }
    last_stage = stage
    completion_failed = False
    checkpoint_failed = False
    last_facts: dict[str, object] = {
        "passkeys_removed": stage == "passkeys_removed",
        "logout_all_confirmed": False,
        "removed_count": previous_count,
    }

    def checkpoint(next_stage: str, facts: dict[str, object]) -> None:
        nonlocal last_stage, last_facts, completion_failed, checkpoint_failed
        current_count = facts.get("removed_count")
        safe_facts = {
            "passkeys_removed": facts.get("passkeys_removed") is True,
            "logout_all_confirmed": facts.get("logout_all_confirmed") is True,
            "removed_count": previous_count + max(0, current_count)
            if type(current_count) is int else last_facts["removed_count"],
        }
        checkpoint_failed = True
        if next_stage == "complete":
            completion_failed = True
            if (
                safe_facts["passkeys_removed"] is not True
                or safe_facts["logout_all_confirmed"] is not True
                or not db.complete_twofa_security_cleanup(
                    account_id,
                    expected_access_token=access_token,
                    removed_count=safe_facts["removed_count"],
                    claim_owner_id=owner, expected_email=email,
                    expected_totp_secret=totp_secret, expected_generation=generation,
                )
            ):
                raise RuntimeError("security cleanup completion was not saved")
            completion_failed = False
        elif not db.update_twofa_security_cleanup(
            account_id, status=next_stage, claim_owner_id=owner, expected_email=email,
            expected_totp_secret=totp_secret, expected_generation=generation, **safe_facts,
        ):
            raise RuntimeError("security cleanup checkpoint was not saved")
        checkpoint_failed = False
        last_stage, last_facts = next_stage, safe_facts

    failure_code = "browser_session_verification_failed"
    try:
        verified_token = ensure_browser_identity(
            driver, email=email, password=password, totp_secret=totp_secret,
        )
        if not isinstance(verified_token, str) or not verified_token.strip():
            raise RuntimeError("browser token was not verified")
        verified_token = verified_token.strip()
        if verified_token != access_token or access_token_saved is not True:
            failure_code = "access_token_not_saved"
            if not db.save_twofa_cleanup_access_token(
                account_id, access_token=verified_token,
                expected_access_token=access_token, claim_owner_id=owner,
                expected_email=email, expected_totp_secret=totp_secret, expected_generation=generation,
            ):
                raise RuntimeError("browser token was not saved")
            access_token = verified_token
            access_token_saved = True
        failure_code = "cleanup_failed"
        result = cleanup_runner(
            driver,
            expected_email=email,
            password=password,
            totp_secret=totp_secret,
            resume_stage=stage,
            checkpoint=checkpoint,
            progress=progress,
        )
        if not isinstance(result, dict):
            raise TypeError("security cleanup returned no result")
    except Exception as exc:  # noqa: BLE001 - fail closed on browser or checkpoint errors.
        logger.warning(
            "[2FA] Cleanup failed: account_id=%s code=%s exception=%s",
            account_id, failure_code, type(exc).__name__,
        )
        result = {
            "status": "uncertain" if last_stage in _UNCERTAIN_STAGES else "failed",
            **last_facts,
            "error": failure_code,
            "retryable": last_stage in _PENDING_STAGES,
        }

    completed = (
        result.get("status") == "complete"
        and result.get("passkeys_removed") is True
        and result.get("logout_all_confirmed") is True
        and last_stage == "complete"
    )
    if completed:
        return {
            **result,
            "removed_count": last_facts["removed_count"],
            "access_token_saved": access_token_saved is True,
            "retryable": False,
        }

    uncertain = (
        completion_failed or checkpoint_failed or result.get("status") == "uncertain"
        or last_stage in _UNCERTAIN_STAGES
    )
    released = False
    if not uncertain and last_stage in _PENDING_STAGES:
        released = release_claim(account_id, owner, email=email, totp_secret=totp_secret, generation=generation)
    diagnostic_code = safe_twofa_diagnostic_code(
        result.get("diagnostic_code") or result.get("error")
    ) or "cleanup_failed"
    safe_result = {
        "status": "uncertain" if uncertain else "failed",
        "passkeys_removed": result.get("passkeys_removed") is True,
        "logout_all_confirmed": False,
        "removed_count": last_facts["removed_count"],
        "access_token_saved": access_token_saved is True,
        "error": diagnostic_code,
        "diagnostic_code": diagnostic_code,
        "retryable": not uncertain and released and result.get("retryable") is True,
    }
    if uncertain and not completion_failed and last_stage != "complete":
        try:
            db.update_twofa_security_cleanup(
                account_id, status="uncertain", claim_owner_id=owner, expected_email=email,
                expected_totp_secret=totp_secret, expected_generation=generation, **last_facts,
            )
        except Exception:  # noqa: BLE001 - the previous submitted stage remains durable.
            logger.warning("Không thể lưu trạng thái chưa xác định của tác vụ dọn bảo mật")
    return safe_result


def apply_cleanup_result(result: dict[str, object], cleanup: dict[str, object]) -> None:
    result["security_cleanup_required"] = True
    result["twofa_updated"] = True
    result["security_cleanup"] = cleanup
    diagnostic_code = safe_twofa_diagnostic_code(cleanup.get("diagnostic_code") or cleanup.get("error"))
    if diagnostic_code:
        result["diagnostic_code"] = diagnostic_code
    complete = (
        cleanup.get("status") == "complete"
        and cleanup.get("passkeys_removed") is True
        and cleanup.get("logout_all_confirmed") is True
    )
    if not complete:
        result["ok"] = False
        result["retryable"] = cleanup.get("retryable") is True
        result["error"] = str(cleanup.get("error") or "Chưa hoàn tất dọn dẹp bảo mật")
    elif result.get("access_token_saved") is not True:
        result["ok"] = False
        result["retryable"] = False
        result["error"] = "Không thể xác nhận trạng thái lưu access token"


def resume_cleanup(
    *,
    account_id: int,
    item: Any,
    totp_secret: str,
    access_token: str,
    stage: str,
    previous: dict[str, object],
    proxy_lane_id: int | None,
    progress_callback: Callable[[int, dict[str, object]], None] | None,
    progress_index: int | None,
    preferred_proxy: Callable[..., Any],
    configured_provider: Callable[[], str],
    open_profile: Callable[..., Any],
    cleanup_runner: Callable[..., dict[str, object]],
    claim_owner_id: str,
    generation: str,
) -> dict[str, object]:
    """Resume only the security work, never rotate the saved TOTP again."""
    from contextlib import ExitStack

    from core.rotating_proxy_runtime import TWOFA_CHANGE_PROXY_SCOPE

    result: dict[str, object] = {
        "ok": True, "persisted": True, "twofa_updated": True,
        "rotation_skipped": True,
        "security_cleanup_required": True, "email": item.email,
        "account_id": account_id, "access_token_saved": previous.get("access_token_saved") is True,
    }
    if stage == "complete":
        result.update({
            "ok": False, "retryable": False,
            "error": "Đã đăng xuất mọi thiết bị nhưng chưa lưu được access token; cần đối soát thủ công.",
            "security_cleanup": {
                "status": "complete", "passkeys_removed": True, "logout_all_confirmed": True,
                "removed_count": previous.get("removed_count", 0), "error": None, "retryable": False,
            },
        })
        return result

    owner = str(claim_owner_id or "").strip()
    try:
        claimed = bool(owner and db.claim_twofa_security_cleanup(
            account_id, stage=stage, owner_id=owner,
            expected_email=item.email, expected_totp_secret=totp_secret, expected_generation=generation,
            expected_removed_count=previous.get("removed_count", 0),
        ))
    except Exception:  # noqa: BLE001 - a persistence failure must block browser actions.
        logger.warning("Không thể nhận quyền sở hữu bền vững cho tác vụ dọn bảo mật")
        claimed = False
    if not claimed:
        apply_cleanup_result(result, {
            "status": "failed", "passkeys_removed": stage == "passkeys_removed",
            "logout_all_confirmed": False, "removed_count": previous.get("removed_count", 0),
            "error": "Không thể chiếm quyền dọn bảo mật; chủ cũ có thể chưa kết thúc, cần đối soát thủ công.",
            "retryable": False,
        })
        return result

    def progress(detail: str) -> None:
        if progress_callback is not None and progress_index is not None:
            try:
                progress_callback(progress_index, {"status": "running", "detail": detail})
            except Exception:  # noqa: BLE001 - progress cannot alter the workflow.
                logger.debug("Gọi hàm cập nhật tiến độ dọn bảo mật thất bại")

    progress("Đang tiếp tục xóa passkey và đăng xuất mọi thiết bị")
    profile = None
    runner_started = False
    failure_stage = "proxy"
    try:
        with ExitStack() as network:
            proxy, _ = network.enter_context(preferred_proxy(
                None, rotating_scope=TWOFA_CHANGE_PROXY_SCOPE,
                lane_id=proxy_lane_id, lease_owner_id=f"twofa-change:{account_id}",
            ))
            failure_stage = "profile_open"
            if proxy is not None and configured_provider() == "skyvern":
                raise RuntimeError("Trình duyệt không hỗ trợ proxy của phiên hiện tại")
            profile = open_profile(proxy=proxy) if proxy is not None else open_profile()
            try:
                if proxy is not None and str(getattr(profile, "provider", "")).strip().lower() == "skyvern":
                    raise RuntimeError("Trình duyệt không hỗ trợ proxy của phiên hiện tại")
                result["browser_provider"] = str(getattr(profile, "provider", "") or "")
                runner_started = True
                cleanup = run_cleanup(
                    profile.driver, account_id=account_id, email=item.email,
                    password=item.password, totp_secret=totp_secret,
                    access_token=access_token, stage=stage,
                    removed_count=previous.get("removed_count", 0),
                    access_token_saved=result["access_token_saved"],
                    claim_owner_id=owner, generation=generation,
                    cleanup_runner=cleanup_runner, progress=progress,
                )
                result["access_token_saved"] = cleanup.get("access_token_saved") is True
                apply_cleanup_result(result, cleanup)
            finally:
                try:
                    profile.close()
                except Exception:  # noqa: BLE001 - local cleanup must not hide the result.
                    logger.debug("Đóng trình duyệt sau khi dọn bảo mật thất bại")
                try:
                    profile.cleanup()
                except Exception:  # noqa: BLE001 - local cleanup must not hide the result.
                    logger.debug("Dọn dẹp hồ sơ sau khi dọn bảo mật thất bại")
    except Exception as exc:  # noqa: BLE001 - resume failures stay isolated per account.
        if isinstance(result.get("security_cleanup"), dict):
            return result
        released = not runner_started and release_claim(
            account_id, owner, email=item.email, totp_secret=totp_secret, generation=generation,
        )
        diagnostic_code = (
            "resume_requires_reconciliation" if not released else
            "account_proxy_unavailable" if failure_stage == "proxy" else "browser_profile_open_failed"
        )
        from core.roxybrowser_client import RoxyOpenError

        roxy_kind = exc.kind if isinstance(exc, RoxyOpenError) else None
        retryable = released
        logger.warning(
            "[2FA] Cleanup resume failed: account_id=%s stage=%s code=%s exception=%s roxy_kind=%s http_status=%s api_code=%s",
            account_id, failure_stage, diagnostic_code, type(exc).__name__,
            roxy_kind if roxy_kind in {
                "http_rejected", "api_rejected", "missing_endpoint", "ws_only",
                "transport_timeout", "transport_connection", "transport_error",
            } else "none",
            exc.http_status if isinstance(exc, RoxyOpenError) else None,
            exc.api_code if isinstance(exc, RoxyOpenError) else None,
        )
        apply_cleanup_result(result, {
            "status": "failed" if released else "uncertain",
            "passkeys_removed": stage == "passkeys_removed",
            "logout_all_confirmed": False, "removed_count": previous.get("removed_count", 0),
            "diagnostic_code": diagnostic_code, "error": diagnostic_code, "retryable": retryable,
        })
    return result

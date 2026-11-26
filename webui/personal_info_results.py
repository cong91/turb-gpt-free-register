"""Public result and history contracts for personal-information changes."""
from __future__ import annotations

import uuid

from flask import jsonify

from core import db
from core.account_security import redact_twofa_result
from core.twofa_diagnostics import safe_twofa_diagnostic


def _change_response(mode: str, results: list[dict], submitted: int, succeeded: int):
    public_results = [_public_result(result) for result in results]
    try:
        batch = db.save_personal_info_change_batch(
            uuid.uuid4().hex,
            mode,
            public_results,
        )
    except Exception:  # noqa: BLE001
        return jsonify({
            "ok": False,
            "error": "无法保存本次变更记录",
            "submitted": submitted,
            "succeeded": succeeded,
            "failed": submitted - succeeded,
            "results": public_results,
        }), 500
    return jsonify({
        "ok": succeeded == submitted,
        "submitted": submitted,
        "succeeded": succeeded,
        "failed": submitted - succeeded,
        "change_batch_id": batch["batch_id"],
        "exportable_count": batch["exportable_count"],
        "results": public_results,
    })


def _codex_public(result: object) -> dict:
    if not isinstance(result, dict):
        return {"status": "failed", "ok": False, "reason": "Đăng nhập Codex không trả về kết quả hợp lệ"}
    status = str(result.get("status") or "failed").strip().lower()
    if status not in {"waiting_change", "running", "success", "receipt", "failed", "skipped"}:
        status = "failed"
    output = {"status": status, "ok": bool(result.get("ok")) and status in {"success", "receipt"}}
    reason = str(result.get("reason") or "").strip()
    if reason:
        output["reason"] = reason[:300]
    if "credential_saved" in result:
        output["credential_saved"] = bool(result.get("credential_saved"))
    return output


def _plan_check_note(plan_check: object) -> str:
    """Human-readable plan suffix appended to a successful change row detail."""
    if not isinstance(plan_check, dict) or not plan_check.get("accepted"):
        return ""
    if plan_check.get("ok"):
        plan = str(plan_check.get("current_plan_type") or "unknown").strip()
        trial = " (có Plus trial)" if bool(plan_check.get("plus_trial_eligible")) else ""
        return f" Gói: {plan}{trial}."
    error = str(plan_check.get("error") or "").strip()
    return f" Kiểm tra gói thất bại: {error[:120]}." if error else " Kiểm tra gói thất bại."


_MISSING = object()

def _safe_diagnostic(result: object) -> dict | None:
    if not isinstance(result, dict):
        return None
    return safe_twofa_diagnostic(result.get("diagnostic_code"))


def _requires_cleanup(result: dict) -> bool:
    marker = result.get("security_cleanup_required", _MISSING)
    updated = result.get("twofa_updated", _MISSING)
    return (
        "security_cleanup" in result
        or marker is True
        or (marker is not _MISSING and marker is not False)
        or updated is True
        or (updated is not _MISSING and updated is not False)
    )


def _cleanup_public(cleanup: object) -> dict:
    if not isinstance(cleanup, dict):
        cleanup = {}
    status = cleanup.get("status")
    passkeys_removed = cleanup.get("passkeys_removed") is True
    logout_all_confirmed = cleanup.get("logout_all_confirmed") is True
    count = cleanup.get("removed_count")
    if status == "complete" and not (passkeys_removed and logout_all_confirmed):
        status = "uncertain"
    if not isinstance(status, str) or status not in {"complete", "failed", "uncertain"}:
        status = "uncertain"
    cleanup_diagnostic = cleanup.get("diagnostic")
    diagnostic_code = cleanup.get("diagnostic_code")
    if diagnostic_code is None and isinstance(cleanup_diagnostic, dict):
        diagnostic_code = cleanup_diagnostic.get("code")
    diagnostic = _safe_diagnostic({
        "diagnostic_code": diagnostic_code or cleanup.get("error"),
    })
    public = {
        "status": status,
        "passkeys_removed": passkeys_removed,
        "logout_all_confirmed": logout_all_confirmed,
        "removed_count": count if type(count) is int and count >= 0 else 0,
        "error": None if status == "complete" else (
            diagnostic["message"] if diagnostic else "Không thể xác nhận hoàn tất dọn bảo mật."
        ),
        "retryable": status == "failed" and cleanup.get("retryable") is True,
    }
    if diagnostic:
        public["diagnostic"] = diagnostic
    return public

def _public_result(result: dict, *, require_cleanup: bool = False) -> dict:
    if not isinstance(result, dict):
        return {"change_status": "failed", "error": "Không thể hoàn tất thao tác tài khoản."}
    if _requires_cleanup(result) and "twofa_updated" in result and type(result["twofa_updated"]) is not bool:
        safe = {
            key: result[key]
            for key in ("email", "old_email", "new_email")
            if isinstance(result.get(key), str)
        }
        if type(result.get("account_id")) is int and result["account_id"] > 0:
            safe["account_id"] = result["account_id"]
        safe.update({
            "ok": False,
            "twofa_updated": False,
            "security_cleanup_required": True,
            "security_cleanup": _cleanup_public(None),
            "retryable": False,
            "change_status": "partial_failure",
            "error": "Không thể xác nhận trạng thái đổi 2FA và dọn bảo mật.",
        })
        return safe
    if require_cleanup and result.get("ok") and not _requires_cleanup(result):
        safe = {
            key: result[key]
            for key in ("email", "old_email", "new_email")
            if isinstance(result.get(key), str)
        }
        if type(result.get("account_id")) is int and result["account_id"] > 0:
            safe["account_id"] = result["account_id"]
        safe.update({
            "ok": False,
            "security_cleanup_required": True,
            "security_cleanup": _cleanup_public(None),
            "retryable": False,
            "change_status": "partial_failure",
            "error": "Không thể xác nhận trạng thái đổi 2FA và dọn bảo mật.",
        })
        return safe
    if _requires_cleanup(result):
        # Cleanup workers may receive browser responses or exception text. Project
        # only known fields and use fixed messages at the public boundary.
        safe = {
            key: result[key]
            for key in ("email", "old_email", "new_email")
            if isinstance(result.get(key), str)
        }
        account_id = result.get("account_id")
        if type(account_id) is int and account_id > 0:
            safe["account_id"] = account_id
        for key in ("ok", "persisted", "access_token_saved", "remote_disabled", "twofa_updated"):
            if key in result:
                safe[key] = result[key] is True
        if result.get("rotation_skipped") is True:
            safe["rotation_skipped"] = True
        safe["security_cleanup_required"] = True
        safe["security_cleanup"] = _cleanup_public(
            result.get("security_cleanup") if result.get("security_cleanup_required") is True else None
        )
        diagnostic = _safe_diagnostic(result)
        if diagnostic is None:
            diagnostic = safe["security_cleanup"].get("diagnostic")
        if diagnostic is None:
            diagnostic = _safe_diagnostic({"diagnostic_code": safe["security_cleanup"].get("error")})
        if diagnostic:
            safe["diagnostic"] = diagnostic
        safe["retryable"] = result.get("retryable") is True and safe["security_cleanup"]["retryable"]
        if result.get("error"):
            safe["error"] = diagnostic["message"] if diagnostic else "Không thể hoàn tất thao tác 2FA."
        if result.get("warning"):
            safe["warning"] = "Không thể xác nhận tất cả các bước sau khi đổi 2FA."
        if isinstance(result.get("plan_check"), dict):
            plan = result["plan_check"]
            plan_type = plan.get("current_plan_type")
            safe["plan_check"] = {
                "accepted": plan.get("accepted") is True,
                "ok": plan.get("ok") is True,
                "current_plan_type": plan_type if plan_type in ("free", "plus", "pro", "team", "business", "enterprise", "edu", "unknown") else "unknown",
                "plus_trial_eligible": plan.get("plus_trial_eligible") is True,
                "error": "Không thể kiểm tra gói." if plan.get("error") else None,
            }
        if isinstance(result.get("codex"), dict):
            safe["codex"] = _codex_public({
                key: value for key, value in result["codex"].items()
                if key in {"status", "ok", "credential_saved"}
            })
    else:
        safe = redact_twofa_result(result)
        safe.pop("diagnostic", None)
        diagnostic = _safe_diagnostic(result)
        if diagnostic:
            safe["diagnostic"] = diagnostic
        if result.get("error"):
            safe["error"] = diagnostic["message"] if diagnostic else (
                "Không thể xác định nguyên nhân an toàn; kiểm tra log máy chủ theo mã batch."
                if require_cleanup else "Không thể hoàn tất thao tác tài khoản."
            )
        if result.get("warning"):
            safe["warning"] = diagnostic["message"] if diagnostic else "Không thể xác nhận tất cả các bước của thao tác."
        if isinstance(safe.get("codex"), dict):
            safe["codex"] = _codex_public(safe["codex"])
    if require_cleanup and "retryable" in safe and type(safe["retryable"]) is not bool:
        safe["retryable"] = False
    if _result_succeeded(result, require_cleanup=require_cleanup):
        safe["change_status"] = "success"
    elif result.get("twofa_updated") is True or result.get("remote_disabled"):
        safe["change_status"] = "partial_failure"
    else:
        safe["change_status"] = "failed"
    return safe


def _result_succeeded(result: dict, *, require_cleanup: bool = False) -> bool:
    if not isinstance(result, dict):
        return False
    if _requires_cleanup(result) and "twofa_updated" in result and type(result["twofa_updated"]) is not bool:
        return False
    succeeded = bool(
        result.get("ok") is True
        and result.get("persisted", True) is True
        and result.get("access_token_saved", True) is True
    )
    if not require_cleanup and not _requires_cleanup(result):
        return succeeded
    cleanup = result.get("security_cleanup")
    return bool(
        succeeded
        and result.get("ok") is True
        and result.get("persisted") is True
        and result.get("access_token_saved") is True
        and result.get("security_cleanup_required") is True
        and isinstance(cleanup, dict)
        and cleanup.get("status") == "complete"
        and cleanup.get("passkeys_removed") is True
        and cleanup.get("logout_all_confirmed") is True
    )


def _is_exportable_result(result: dict, *, require_cleanup: bool = False) -> bool:
    """Return whether a public row represents a safe, persisted export."""
    if not isinstance(result, dict) or result.get("change_status") != "success":
        return False
    account_id = result.get("account_id")
    if type(account_id) is not int or account_id <= 0:
        return False
    if not require_cleanup and not _requires_cleanup(result):
        return True
    cleanup = result.get("security_cleanup")
    return bool(
        result.get("persisted") is True
        and result.get("access_token_saved") is True
        and result.get("security_cleanup_required") is True
        and isinstance(cleanup, dict)
        and cleanup.get("status") == "complete"
        and cleanup.get("passkeys_removed") is True
        and cleanup.get("logout_all_confirmed") is True
    )

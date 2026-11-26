"""Sanitize personal-information batch results for persistence and display."""
from __future__ import annotations

from core.twofa_diagnostics import safe_twofa_diagnostic
from core.twofa_persistence import sanitize_cleanup

_CHANGE_STATUSES = frozenset({"success", "failed", "partial_failure"})
_SAFE_ERROR = "Không thể hoàn tất thao tác; chi tiết đã được ẩn."
_SAFE_WARNING = "Không thể xác nhận tất cả các bước; chi tiết đã được ẩn."


def _string(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def sanitize_personal_info_change_results(results: object) -> list[dict]:
    """Project batch rows onto persisted, secret-safe history fields."""
    safe_results: list[dict] = []
    for raw in results if isinstance(results, list) else []:
        if not isinstance(raw, dict):
            continue
        account_id = raw.get("account_id") if type(raw.get("account_id")) is int else None
        if account_id is not None and account_id <= 0:
            account_id = None
        status = _string(raw.get("change_status")).casefold() or "failed"
        if status not in _CHANGE_STATUSES:
            status = "failed"
        diagnostic = raw.get("diagnostic")
        diagnostic_code = raw.get("diagnostic_code")
        if diagnostic_code is None and isinstance(diagnostic, dict):
            diagnostic_code = diagnostic.get("code")
        safe_diagnostic = safe_twofa_diagnostic(diagnostic_code)
        entry = {
            "account_id": account_id,
            "email": _string(raw.get("email")),
            "old_email": _string(raw.get("old_email")),
            "new_email": _string(raw.get("new_email")),
            "change_status": status,
            "error": safe_diagnostic["message"] if safe_diagnostic and raw.get("error") else (
                _SAFE_ERROR if raw.get("error") else ""
            ),
            "warning": _SAFE_WARNING if raw.get("warning") else "",
        }
        codex = raw.get("codex")
        if isinstance(codex, dict):
            codex_status = _string(codex.get("status")).lower()
            if codex_status in {"success", "receipt", "failed", "skipped"}:
                entry["codex"] = {
                    "status": codex_status,
                    "ok": codex.get("ok") is True and codex_status in {"success", "receipt"},
                    "credential_saved": codex.get("credential_saved") is True,
                    "reason": "Codex operation failed." if codex_status == "failed" else "",
                }
        for flag in (
            "retryable", "twofa_updated", "persisted", "security_cleanup_required",
            "access_token_saved", "rotation_skipped",
        ):
            if isinstance(raw.get(flag), bool):
                entry[flag] = raw[flag]
        if safe_diagnostic:
            entry["diagnostic"] = safe_diagnostic
        cleanup = sanitize_cleanup(raw.get("security_cleanup"), history=True)
        if cleanup is not None:
            entry["security_cleanup"] = cleanup
        safe_results.append(entry)
    return safe_results

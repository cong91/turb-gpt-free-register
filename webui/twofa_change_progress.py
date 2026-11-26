"""In-memory lifecycle for 2FA change progress and retries."""
from __future__ import annotations

import logging
import threading
import uuid

from core import db
from core.browser_twofa_change import run_twofa_change_batch
from webui.personal_info_progress import (
    _MAX_PROGRESS_BATCHES,
    _PROGRESS_TERMINAL_STATUSES,
    _progress_lock,
    _public_results_for_batch,
)
from webui.personal_info_results import (
    _codex_public,
    _is_exportable_result,
    _plan_check_note,
    _public_result,
    _requires_cleanup,
)

_twofa_progress: dict[str, dict] = {}
logger = logging.getLogger(__name__)

_SAFE_PROGRESS_DETAILS = {
    "Đang chuẩn bị phiên xử lý",
    "Đang đăng nhập và đổi 2FA",
    "Đang chờ luồng xử lý",
    "Đang tiếp tục xóa passkey và đăng xuất mọi thiết bị",
    "Đang xóa passkey",
    "Đang đăng xuất mọi thiết bị",
}
_SAFE_PROGRESS_DETAIL_MAP = {
    "removing passkey": "Đang xóa passkey",
    "logging out all devices": "Đang đăng xuất mọi thiết bị",
}


def _safe_progress_detail(value: object, fallback: str) -> str:
    detail = str(value or "").strip()
    if detail in _SAFE_PROGRESS_DETAIL_MAP:
        return _SAFE_PROGRESS_DETAIL_MAP[detail]
    if detail in _SAFE_PROGRESS_DETAILS:
        return detail
    return fallback


def _uncertain_cleanup_result(previous: dict) -> dict:
    cleanup = dict(previous.get("security_cleanup") or {})
    cleanup.update({"status": "uncertain", "retryable": False})
    return {
        **previous,
        "ok": False,
        "retryable": False,
        "security_cleanup": cleanup,
        "error": "Không thể xác nhận trạng thái sau khi thử lại dọn bảo mật.",
    }


def _twofa_retry_allowed(row: dict) -> bool:
    if "retryable" in row and type(row.get("retryable")) is not bool:
        return False
    if row.get("retryable") is False:
        return False
    if _requires_cleanup(row):
        cleanup = row.get("security_cleanup")
        return bool(
            row.get("retryable") is True
            and row.get("security_cleanup_required") is True
            and isinstance(cleanup, dict)
            and cleanup.get("status") == "failed"
            and cleanup.get("retryable") is True
        )
    return True


def _twofa_public_result(result: dict, email: str) -> dict:
    """Project worker data onto the approved 2FA response/history fields."""
    projected = _public_result(result, require_cleanup=True)
    safe = {"email": email, "change_status": projected["change_status"]}
    account_id = projected.get("account_id")
    if type(account_id) is int and account_id > 0:
        safe["account_id"] = account_id
    for key in ("ok", "persisted", "access_token_saved", "remote_disabled", "twofa_updated"):
        if key in projected:
            safe[key] = projected[key] is True
    if projected.get("rotation_skipped") is True:
        safe["rotation_skipped"] = True
    if "retryable" in projected:
        safe["retryable"] = projected["retryable"] is True
    if projected.get("remote_disabled") and not _requires_cleanup(projected):
        safe["retryable"] = False
    if projected.get("security_cleanup_required") is True:
        safe["security_cleanup_required"] = True
        safe["security_cleanup"] = projected["security_cleanup"]
    if projected.get("diagnostic"):
        safe["diagnostic"] = projected["diagnostic"]
    if projected.get("error"):
        safe["error"] = projected.get("error") or "Không thể hoàn tất thao tác 2FA."
    if projected.get("warning"):
        safe["warning"] = "Không thể xác nhận tất cả các bước sau khi đổi 2FA."
    codex = result.get("codex")
    if isinstance(codex, dict):
        safe["codex"] = _codex_public({
            key: codex[key] for key in ("status", "ok", "credential_saved") if key in codex
        })
    plan = result.get("plan_check")
    if isinstance(plan, dict):
        plan_type = plan.get("current_plan_type")
        safe["plan_check"] = {
            "accepted": plan.get("accepted") is True,
            "ok": plan.get("ok") is True,
            "current_plan_type": plan_type if plan_type in (
                "free", "plus", "pro", "team", "business", "enterprise", "edu", "unknown",
            ) else "unknown",
            "plus_trial_eligible": plan.get("plus_trial_eligible") is True,
            "error": "Không thể kiểm tra gói." if plan.get("error") else None,
        }
    return safe


def _apply_twofa_progress(batch_id: str, index: int, update: dict, *, attempt: int | None = None) -> None:
    with _progress_lock:
        batch = _twofa_progress.get(batch_id)
        if not batch:
            return
        rows = batch.get("results") or []
        if not isinstance(index, int) or index < 0 or index >= len(rows):
            return
        if attempt is not None:
            if batch["attempts"][index] != attempt:
                return
            if attempt == 0 and batch["original_finished"]:
                return
            if attempt > 0 and (index, attempt) not in batch["active_retries"]:
                return
        row = rows[index]
        status = str(update.get("status") or "running").strip().lower()
        if status not in {"queued", "running", "success", "partial_failure", "failed"}:
            status = "running"
        if (
            status in _PROGRESS_TERMINAL_STATUSES
            and not isinstance(update.get("result"), dict)
            and row.get("status") in _PROGRESS_TERMINAL_STATUSES
        ):
            return
        if status == "queued" and row.get("status") == "running":
            # A one-record manual retry is already dispatched; do not briefly
            # show it as queued when the worker emits its initial callback.
            status = "running"
        if status == "success" and not isinstance(update.get("result"), dict):
            status = "running"
        row["status"] = status
        detail = _safe_progress_detail(update.get("detail"), "Đang xử lý")
        if detail:
            row["detail"] = detail[:500]
        update = dict(update)
        result = update.get("result")
        if isinstance(result, dict) and isinstance(result.get("codex"), dict):
            update["codex"] = result["codex"]
        if isinstance(update.get("codex"), dict) and not isinstance(result, dict):
            codex = update["codex"]
            row["codex"] = _codex_public({
                key: codex[key] for key in ("status", "ok", "credential_saved") if key in codex
            })
        if isinstance(result, dict):
            public_results = batch.get("public_results")
            previous = public_results[index] if isinstance(public_results, list) and index < len(public_results) else None
            if (
                isinstance(previous, dict)
                and previous.get("change_status") in {"failed", "partial_failure"}
                and previous.get("security_cleanup_required") is True
                and result.get("security_cleanup_required") is not True
            ):
                # A busy result is returned before the worker starts any account action.
                if (
                    _twofa_retry_allowed(previous)
                    and result.get("busy") is True
                    and result.get("retryable") is True
                    and not _requires_cleanup(result)
                    and not result.get("remote_disabled")
                    and not result.get("ok")
                    and not result.get("persisted")
                ):
                    result = previous
                else:
                    result = _uncertain_cleanup_result(previous)
            cleanup_retry = (
                attempt is not None and attempt > 0
                and isinstance(previous, dict)
                and previous.get("security_cleanup_required") is True
                and result.get("security_cleanup_required") is True
            )
            if cleanup_retry and (
                type(result.get("account_id")) is not int
                or result["account_id"] != previous.get("account_id")
                or str(result.get("email") or "").strip().casefold()
                != str(batch["emails"][index]).strip().casefold()
            ):
                result = _uncertain_cleanup_result(previous)
            safe = _twofa_public_result(result, batch["emails"][index])
            if cleanup_retry and safe.get("account_id") == previous.get("account_id"):
                # Cleanup-only retries do not rerun these post-auth operations.
                for key in ("codex", "plan_check"):
                    if key not in safe and isinstance(previous.get(key), dict):
                        safe[key] = dict(previous[key])
            for key in ("error", "warning", "plan_check", "retryable", "codex", "persisted", "access_token_saved", "security_cleanup", "security_cleanup_required", "twofa_updated", "rotation_skipped", "diagnostic"):
                row.pop(key, None)

            public_results = batch.get("public_results")
            if isinstance(public_results, list) and index < len(public_results):
                public_results[index] = dict(safe)
            if isinstance(safe.get("codex"), dict):
                row["codex"] = _codex_public(safe["codex"])
            for key in ("account_id", "email", "old_email", "new_email", "change_status", "error", "warning", "plan_check", "retryable", "persisted", "access_token_saved", "security_cleanup_required", "security_cleanup", "twofa_updated", "rotation_skipped", "diagnostic"):
                if key in safe and safe[key] not in (None, ""):
                    row[key] = safe[key]
            row["status"] = str(safe.get("change_status") or status)
            result_detail = safe.get("error") or safe.get("warning")
            if result_detail:
                row["detail"] = str(result_detail).strip()[:500]
            elif row["status"] == "success":
                plan_check = safe.get("plan_check")
                if isinstance(plan_check, dict) and plan_check.get("accepted"):
                    row["detail"] = f"Đã cập nhật dữ liệu tài khoản.{_plan_check_note(plan_check)}"
                else:
                    row["detail"] = "Đã cập nhật dữ liệu tài khoản. Đang kiểm tra loại gói."
            elif safe.get("security_cleanup_required") is True:
                row["detail"] = safe["security_cleanup"]["error"] or "Dọn bảo mật chưa hoàn tất."


def _create_twofa_progress(batch_id: str, items: list, login_codex_after_change: bool) -> bool:
    with _progress_lock:
        _trim_progress_locked(target_size=_MAX_PROGRESS_BATCHES - 1)
        if len(_twofa_progress) >= _MAX_PROGRESS_BATCHES:
            return False
        _twofa_progress[batch_id] = {
            "batch_id": batch_id,
            "status": "running",
            "created_at": uuid.uuid1().time,
            "submitted": len(items),
            "login_codex_after_change": login_codex_after_change,
            "emails": [item.email for item in items],
            "attempts": [0] * len(items),
            "active_retries": set(),
            "original_finished": False,
            "public_results": [None] * len(items),
            "results": [
                {
                    "index": index,
                    "email": item.email,
                    "status": "queued",
                    "detail": "Đang chờ luồng xử lý",
                    **({"codex": {"status": "waiting_change", "ok": False}} if login_codex_after_change else {}),
                }
                for index, item in enumerate(items)
            ],
        }
        _trim_progress_locked()
        return True


def _finish_twofa_progress(batch_id: str, results: list[dict]) -> None:
    normalized_results = results if isinstance(results, list) else []
    with _progress_lock:
        current = _twofa_progress.get(batch_id)
        if not current or current.get("original_finished"):
            return
        rows = current.get("results") or []
        for index, row in enumerate(rows):
            result = normalized_results[index] if index < len(normalized_results) else None
            if not isinstance(result, dict) and isinstance(current["public_results"][index], dict):
                continue
            if not isinstance(result, dict):
                result = {
                    "ok": False,
                    "persisted": False,
                    "email": row.get("email"),
                    "error": "2FA change returned an invalid result" if index < len(normalized_results)
                    else "2FA change did not return a result",
                }
            _apply_twofa_progress(batch_id, index, {"email": result.get("email"), "result": result}, attempt=0)
        current["original_finished"] = True
        _complete_twofa_progress_batch(batch_id)


def _complete_twofa_progress_batch(batch_id: str) -> None:
    # Keep the snapshot and persistence ordered against retries.
    with _progress_lock:
        current = _twofa_progress.get(batch_id)
        if not current or not current.get("original_finished") or current.get("active_retries"):
            return
        rows = current.get("results") or []
        if not rows or any(row.get("status") not in _PROGRESS_TERMINAL_STATUSES for row in rows):
            return
        public_results = _public_results_for_batch(
            _twofa_progress, batch_id, missing_error="2FA change did not return a result",
        )
        if public_results is not None:
            _persist_twofa_progress_batch(batch_id, public_results)


def _persist_twofa_progress_batch(batch_id: str, public_results: list[dict]) -> None:
    succeeded = sum(1 for result in public_results if result.get("change_status") == "success")
    exportable = sum(1 for result in public_results if _is_exportable_result(result, require_cleanup=True))
    try:
        batch = db.save_personal_info_change_batch(batch_id, "twofa", public_results)
    except Exception:  # noqa: BLE001 - persistence must fail the whole batch safely.
        logger.error("Không thể lưu lô thay đổi 2FA: batch=%s", batch_id)
        current = _twofa_progress.get(batch_id)
        if current:
            current["status"] = "failed"
            current["batch_error"] = "Không thể lưu bản ghi thay đổi này."
            current["change_batch_id"] = None
            current["exportable_count"] = 0
        return
    current = _twofa_progress.get(batch_id)
    if current:
        current["status"] = "completed"
        current["change_batch_id"] = batch["batch_id"]
        try:
            persisted_exportable = max(0, int(batch.get("exportable_count") or 0))
        except (TypeError, ValueError):
            persisted_exportable = 0
        current["exportable_count"] = min(exportable, persisted_exportable)
        current["succeeded"] = succeeded


def _run_twofa_progress_batch(batch_id: str, items: list, workers: int) -> None:
    try:
        with _progress_lock:
            batch = _twofa_progress.get(batch_id) or {}
            login_codex_after_change = bool(batch.get("login_codex_after_change"))
        results = run_twofa_change_batch(
            items,
            workers=workers,
            progress_callback=lambda index, update: _apply_twofa_progress(batch_id, index, update, attempt=0),
            login_codex_after_change=login_codex_after_change,
        )
        _finish_twofa_progress(batch_id, results)
    except Exception:  # noqa: BLE001 - finalize worker failures without exposing exception data.
        logger.error("Lỗi trong lô thay đổi 2FA: batch=%s", batch_id)
        with _progress_lock:
            current = _twofa_progress.get(batch_id)
            if current and not current.get("original_finished"):
                current["status"] = "failed"
                current["batch_error"] = "Luồng xử lý hàng loạt gặp lỗi; vui lòng thử lại."
                for index, row in enumerate(current.get("results") or []):
                    if row.get("status") not in _PROGRESS_TERMINAL_STATUSES:
                        _apply_twofa_progress(batch_id, index, {
                            "status": "failed",
                            "result": {
                                "ok": False, "persisted": False, "email": row.get("email"),
                                "error": "Luồng xử lý hàng loạt gặp lỗi; vui lòng thử lại.",
                            },
                        }, attempt=0)
                current["original_finished"] = True
                if current["active_retries"] or any(
                    row.get("status") in {"queued", "running"} for row in current.get("results") or []
                ):
                    current["status"] = "running"
                _complete_twofa_progress_batch(batch_id)


def _run_twofa_retry(batch_id: str, index: int, item, attempt: int) -> None:
    try:
        with _progress_lock:
            batch = _twofa_progress.get(batch_id) or {}
            login_codex_after_change = bool(batch.get("login_codex_after_change"))
            row = batch["results"][index]
            cleanup_only_indexes = {0} if _requires_cleanup(row) else set()
        results = run_twofa_change_batch(
            [item],
            workers=1,
            progress_callback=lambda _worker_index, update: _apply_twofa_progress(
                batch_id,
                index,
                update,
                attempt=attempt,
            ),
            login_codex_after_change=login_codex_after_change,
            cleanup_only_indexes=cleanup_only_indexes,
        )
        result = results[0] if isinstance(results, list) and results else None
        if not isinstance(result, dict):
            result = {
                "ok": False,
                "persisted": False,
                "email": item.email,
                "error": "2FA retry returned no valid result",
            }
        _apply_twofa_progress(batch_id, index, {"email": item.email, "result": result}, attempt=attempt)
    except Exception:  # noqa: BLE001 - finalize worker failures without exposing exception data.
        logger.error("Lần thử lại 2FA thủ công thất bại: batch=%s index=%s", batch_id, index)
        failure = {
            "ok": False,
            "persisted": False,
            "email": item.email,
            "error": "Thử lại 2FA thất bại, hãy thử lại thủ công",
        }
        _apply_twofa_progress(batch_id, index, {"status": "failed", "result": failure}, attempt=attempt)
        with _progress_lock:
            current = _twofa_progress.get(batch_id)
            if current and current["attempts"][index] == attempt and (index, attempt) in current["active_retries"]:
                current["batch_error"] = "Thử lại 2FA thất bại"
    finally:
        _finish_twofa_retry(batch_id, {index: attempt})


def _finish_twofa_retry(batch_id: str, attempts: dict[int, int]) -> None:
    with _progress_lock:
        batch = _twofa_progress.get(batch_id)
        if not batch:
            return
        active = batch["active_retries"]
        finished = {(index, attempt) for index, attempt in attempts.items()} & active
        if not finished:
            return
        active.difference_update(finished)
        _complete_twofa_progress_batch(batch_id)


def _fail_unfinished_retries(batch_id: str, attempts: dict[int, int], detail: str) -> None:
    with _progress_lock:
        batch = _twofa_progress.get(batch_id) or {}
        rows = batch.get("results") or []
        for index, attempt in attempts.items():
            if 0 <= index < len(rows) and rows[index].get("status") in {"queued", "running"}:
                _apply_twofa_progress(batch_id, index, {
                    "status": "failed",
                    "result": {"ok": False, "persisted": False, "email": rows[index].get("email"), "error": detail},
                }, attempt=attempt)


def _run_twofa_retry_failed_batch(
    batch_id: str, row_indexes: list[int], items: list, workers: int, attempts: dict[int, int],
) -> None:
    """Re-run every failed row of a batch under the configured worker count."""
    row_by_position = {position: row_index for position, row_index in enumerate(row_indexes)}
    try:
        with _progress_lock:
            batch = _twofa_progress.get(batch_id) or {}
            login_codex_after_change = bool(batch.get("login_codex_after_change"))
            rows = batch.get("results") or []
            cleanup_only_indexes = {
                position for position, row_index in row_by_position.items()
                if _requires_cleanup(rows[row_index])
            }
        results = run_twofa_change_batch(
            items,
            workers=workers,
            progress_callback=lambda position, update: _apply_twofa_progress(
                batch_id,
                row_by_position.get(position),
                update,
                attempt=attempts.get(row_by_position.get(position)),
            ),
            login_codex_after_change=login_codex_after_change,
            cleanup_only_indexes=cleanup_only_indexes,
        )
        for position, result in enumerate(results if isinstance(results, list) else []):
            row_index = row_by_position.get(position)
            if not isinstance(result, dict):
                with _progress_lock:
                    rows = (_twofa_progress.get(batch_id) or {}).get("results") or []
                    email = rows[row_index].get("email") if isinstance(row_index, int) and row_index < len(rows) else None
                result = {
                    "ok": False,
                    "persisted": False,
                    "email": email,
                    "error": "2FA retry returned an invalid result",
                }
            _apply_twofa_progress(
                batch_id,
                row_index,
                {"email": result.get("email"), "result": result},
                attempt=attempts.get(row_index),
            )
    except Exception:  # noqa: BLE001 - finalize worker failures without exposing exception data.
        logger.error("Lô thử lại các mục 2FA thất bại gặp sự cố: batch=%s", batch_id)
    finally:
        _fail_unfinished_retries(batch_id, attempts, "Thử lại 2FA thất bại, hãy thử lại thủ công")
        _finish_twofa_retry(batch_id, attempts)


def _start_twofa_progress_batch(batch_id: str, items: list, workers: int) -> None:
    thread = threading.Thread(
        target=_run_twofa_progress_batch,
        args=(batch_id, items, workers),
        name=f"twofa-change-batch-{batch_id[:8]}",
        daemon=True,
    )
    thread.start()


def _start_twofa_retry(batch_id: str, index: int, item, attempt: int) -> None:
    thread = threading.Thread(
        target=_run_twofa_retry,
        args=(batch_id, index, item, attempt),
        name=f"twofa-change-retry-{batch_id[:8]}-{index}",
        daemon=True,
    )
    thread.start()


def _start_twofa_retry_failed(
    batch_id: str, row_indexes: list[int], items: list, workers: int, attempts: dict[int, int],
) -> None:
    thread = threading.Thread(
        target=_run_twofa_retry_failed_batch,
        args=(batch_id, row_indexes, items, workers, attempts),
        name=f"twofa-change-retry-failed-{batch_id[:8]}",
        daemon=True,
    )
    thread.start()


class TwofaProgressError(Exception):
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def _retry_batch_locked(batch_id: str, retry_items: list) -> tuple[dict, list, list]:
    batch = _twofa_progress.get(batch_id)
    rows = batch.get("results") if batch else None
    emails = batch.get("emails") if batch else None
    if batch is None or not isinstance(rows, list) or not isinstance(emails, list):
        raise TwofaProgressError("Không tìm thấy tiến độ đổi 2FA", 404)
    if len(retry_items) != len(rows) or len(emails) != len(rows):
        raise TwofaProgressError("Danh sách credential không khớp batch 2FA", 409)
    return batch, rows, emails


def _claim_rows_locked(batch: dict, rows: list, indexes: list[int]) -> tuple[dict[int, int], dict[int, str]]:
    attempts = {}
    previous_statuses = {}
    for index in indexes:
        row = rows[index]
        previous_statuses[index] = row["status"]
        batch["attempts"][index] += 1
        attempt = batch["attempts"][index]
        attempts[index] = attempt
        batch["active_retries"].add((index, attempt))
        row["status"] = "running"
        row["detail"] = (
            "Đang thử lại dọn bảo mật" if row.get("security_cleanup_required") is True
            else "Đang đăng nhập và thử lại đổi 2FA"
        )
    batch["status"] = "running"
    batch["batch_error"] = None
    return attempts, previous_statuses


def _claim_twofa_retry(batch_id: str, index: int, retry_items: list) -> tuple:
    with _progress_lock:
        batch, rows, emails = _retry_batch_locked(batch_id, retry_items)
        if index < 0 or index >= len(rows):
            raise TwofaProgressError("index không hợp lệ", 400)
        row = rows[index]
        if row.get("status") in {"queued", "running"}:
            raise TwofaProgressError("Tài khoản này đang xử lý, hãy chờ hoàn tất trước khi thử lại", 409)
        if row.get("status") not in {"failed", "partial_failure"}:
            raise TwofaProgressError("Tài khoản này chưa ở trạng thái lỗi để thử lại", 409)
        if not _twofa_retry_allowed(row):
            raise TwofaProgressError("Lỗi này cần đối soát trạng thái tài khoản, không thể tự động thử lại", 409)
        if str(emails[index]).casefold() != retry_items[index].email.casefold():
            raise TwofaProgressError("Credential không khớp tài khoản cần thử lại", 409)
        attempts, previous = _claim_rows_locked(batch, rows, [index])
        return retry_items[index], attempts, previous


def _claim_twofa_retry_failed(batch_id: str, retry_items: list) -> tuple:
    with _progress_lock:
        batch, rows, emails = _retry_batch_locked(batch_id, retry_items)
        indexes = []
        for index, row in enumerate(rows):
            if row.get("status") not in {"failed", "partial_failure"} or not _twofa_retry_allowed(row):
                continue
            if str(emails[index]).casefold() != retry_items[index].email.casefold():
                raise TwofaProgressError(f"Credential không khớp tài khoản cần thử lại: {emails[index]}", 409)
            indexes.append(index)
        if not indexes:
            raise TwofaProgressError("Không có tài khoản lỗi đủ điều kiện thử lại", 409)
        attempts, previous = _claim_rows_locked(batch, rows, indexes)
        return indexes, [retry_items[index] for index in indexes], attempts, previous


def _rollback_twofa_retry_start(
    batch_id: str, attempts: dict[int, int], previous_statuses: dict[int, str],
) -> None:
    with _progress_lock:
        batch = _twofa_progress.get(batch_id)
        if not batch:
            return
        restored = False
        retired = False
        for index, attempt in attempts.items():
            if (index, attempt) not in batch["active_retries"]:
                continue
            batch["active_retries"].discard((index, attempt))
            retired = True
            if batch["attempts"][index] == attempt:
                batch["results"][index]["status"] = previous_statuses[index]
                batch["results"][index]["detail"] = "Không thể khởi chạy lần thử lại thủ công."
                restored = True
        if restored:
            batch["status"] = "running"
            batch["batch_error"] = "Không thể khởi chạy lần thử lại thủ công."
        if retired:
            _complete_twofa_progress_batch(batch_id)


def _fail_twofa_progress_start(batch_id: str) -> None:
    with _progress_lock:
        batch = _twofa_progress.get(batch_id)
        if not batch or batch.get("original_finished"):
            return
        batch["status"] = "failed"
        batch["original_finished"] = True
        batch["batch_error"] = "Không thể khởi chạy luồng xử lý."
        for row in batch.get("results") or []:
            if row.get("status") not in _PROGRESS_TERMINAL_STATUSES:
                row["status"] = "failed"
                row["detail"] = "Không thể khởi chạy luồng xử lý hàng loạt; vui lòng thử lại từng tài khoản."


def _trim_progress_locked(target_size: int = _MAX_PROGRESS_BATCHES) -> None:
    if len(_twofa_progress) <= target_size:
        return
    ordered = sorted(
        _twofa_progress.items(),
        key=lambda pair: str(pair[1].get("created_at") or ""),
    )
    for batch_id, batch in ordered:
        if len(_twofa_progress) <= target_size:
            break
        if batch.get("status") == "running":
            continue
        _twofa_progress.pop(batch_id, None)


def _twofa_progress_snapshot(batch_id: str) -> dict | None:
    with _progress_lock:
        batch = _twofa_progress.get(batch_id)
        if not batch:
            return None
        rows = [dict(row) for row in (batch.get("results") or []) if isinstance(row, dict)]
        terminal = sum(1 for row in rows if row.get("status") in _PROGRESS_TERMINAL_STATUSES)
        succeeded = sum(1 for row in rows if row.get("status") == "success")
        failed = sum(1 for row in rows if row.get("status") in {"failed", "partial_failure"})
        pending = sum(1 for row in rows if row.get("status") == "queued")
        running = sum(1 for row in rows if row.get("status") == "running")
        status = batch.get("status") or ("completed" if terminal == len(rows) else "running")
        return {
            "ok": status == "running" or (status == "completed" and failed == 0),
            "batch_id": batch_id,
            "status": status,
            "submitted": len(rows),
            "succeeded": succeeded,
            "failed": failed,
            "pending": pending,
            "running": running,
            "completed": terminal,
            "results": rows,
            "change_batch_id": batch.get("change_batch_id"),
            "exportable_count": int(batch.get("exportable_count") or 0),
            "batch_error": batch.get("batch_error"),
        }



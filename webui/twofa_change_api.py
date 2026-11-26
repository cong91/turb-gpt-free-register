"""Authenticated HTTP routes for 2FA changes."""
from __future__ import annotations

import logging
import uuid

from flask import jsonify, request

from core.account_security import parse_twofa_change_inputs
from webui import twofa_change_progress as progress
from webui.personal_info_request import (
    _MAX_ITEMS,
    _MAX_JSON_BYTES,
    _same_origin_mutation,
    _strict_bool,
)

logger = logging.getLogger(__name__)
_twofa_progress = progress._twofa_progress  # Used by the export route.


def register_twofa_change_routes(app) -> None:
    @app.post("/api/accounts/change-twofa")
    def api_accounts_change_twofa():
        if not _same_origin_mutation():
            return jsonify({"ok": False, "error": "Nguồn gửi yêu cầu không đáng tin cậy."}), 403
        if request.content_length and request.content_length > _MAX_JSON_BYTES:
            return jsonify({"ok": False, "error": "Nội dung yêu cầu vượt quá giới hạn cho phép."}), 413
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "Dữ liệu yêu cầu phải là một đối tượng."}), 400
        try:
            items = parse_twofa_change_inputs(str(data.get("credentials") or ""))
            if len(items) > _MAX_ITEMS:
                raise ValueError(f"maximum {_MAX_ITEMS} accounts per request")
            workers = max(1, min(4, int(data.get("workers", 1) or 1)))
            login_codex_after_change = _strict_bool(data, "login_codex_after_change")
        except (TypeError, ValueError) as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        batch_id = uuid.uuid4().hex
        if not progress._create_twofa_progress(batch_id, items, login_codex_after_change):
            return jsonify({"ok": False, "error": "Đang có quá nhiều batch đổi 2FA, hãy chờ batch cũ hoàn tất"}), 429
        try:
            progress._start_twofa_progress_batch(batch_id, items, workers)
        except Exception:  # noqa: BLE001 - thread startup failures need a safe HTTP response.
            logger.error("Không thể khởi chạy lô thay đổi 2FA: batch=%s", batch_id)
            progress._fail_twofa_progress_start(batch_id)
            return jsonify({"ok": False, "error": "Không thể khởi chạy tác vụ xử lý 2FA.", "batch_id": batch_id}), 500
        snapshot = progress._twofa_progress_snapshot(batch_id) or {
            "ok": True,
            "batch_id": batch_id,
            "status": "running",
            "submitted": len(items),
            "pending": len(items),
            "running": 0,
            "succeeded": 0,
            "failed": 0,
            "completed": 0,
            "results": [],
        }
        return jsonify(snapshot), 202

    @app.get("/api/accounts/change-twofa-status")
    def api_accounts_change_twofa_status():
        batch_id = str(request.args.get("batch_id") or "").strip()
        if not batch_id:
            return jsonify({"ok": False, "error": "batch_id là bắt buộc"}), 400
        snapshot = progress._twofa_progress_snapshot(batch_id)
        if snapshot is None:
            return jsonify({"ok": False, "error": "Không tìm thấy tiến độ đổi 2FA"}), 404
        return jsonify(snapshot)

    @app.post("/api/accounts/change-twofa-retry")
    def api_accounts_change_twofa_retry():
        if not _same_origin_mutation():
            return jsonify({"ok": False, "error": "Nguồn gửi yêu cầu không đáng tin cậy."}), 403
        if request.content_length and request.content_length > _MAX_JSON_BYTES:
            return jsonify({"ok": False, "error": "Nội dung yêu cầu vượt quá giới hạn cho phép."}), 413
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "Dữ liệu yêu cầu phải là một đối tượng."}), 400
        batch_id = str(data.get("batch_id") or "").strip()
        credentials = str(data.get("credentials") or "").strip()
        try:
            index = int(data.get("index"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "index là bắt buộc"}), 400
        if not batch_id:
            return jsonify({"ok": False, "error": "batch_id là bắt buộc"}), 400
        if not credentials:
            return jsonify({"ok": False, "error": "credentials là bắt buộc để thử lại"}), 400
        try:
            retry_items = parse_twofa_change_inputs(credentials)
            if len(retry_items) > _MAX_ITEMS:
                raise ValueError(f"maximum {_MAX_ITEMS} accounts per request")
        except (TypeError, ValueError) as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        try:
            item, attempts, previous = progress._claim_twofa_retry(batch_id, index, retry_items)
        except progress.TwofaProgressError as exc:
            return jsonify({"ok": False, "error": str(exc)}), exc.status
        try:
            progress._start_twofa_retry(batch_id, index, item, attempts[index])
        except Exception:  # noqa: BLE001 - thread startup failures need a safe HTTP response.
            logger.error("Không thể khởi chạy lần thử lại 2FA thủ công: batch=%s index=%s", batch_id, index)
            progress._rollback_twofa_retry_start(batch_id, attempts, previous)
            return jsonify({"ok": False, "error": "Không thể khởi chạy lần thử lại thủ công."}), 500
        return jsonify(progress._twofa_progress_snapshot(batch_id)), 202

    @app.post("/api/accounts/change-twofa-retry-failed")
    def api_accounts_change_twofa_retry_failed():
        if not _same_origin_mutation():
            return jsonify({"ok": False, "error": "Nguồn gửi yêu cầu không đáng tin cậy."}), 403
        if request.content_length and request.content_length > _MAX_JSON_BYTES:
            return jsonify({"ok": False, "error": "Nội dung yêu cầu vượt quá giới hạn cho phép."}), 413
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "Dữ liệu yêu cầu phải là một đối tượng."}), 400
        batch_id = str(data.get("batch_id") or "").strip()
        credentials = str(data.get("credentials") or "").strip()
        try:
            workers = max(1, min(4, int(data.get("workers", 1) or 1)))
        except (TypeError, ValueError):
            workers = 1
        if not batch_id:
            return jsonify({"ok": False, "error": "batch_id là bắt buộc"}), 400
        if not credentials:
            return jsonify({"ok": False, "error": "credentials là bắt buộc để thử lại"}), 400
        try:
            retry_items = parse_twofa_change_inputs(credentials)
            if len(retry_items) > _MAX_ITEMS:
                raise ValueError(f"maximum {_MAX_ITEMS} accounts per request")
        except (TypeError, ValueError) as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        try:
            row_indexes, items, attempts, previous = progress._claim_twofa_retry_failed(batch_id, retry_items)
        except progress.TwofaProgressError as exc:
            return jsonify({"ok": False, "error": str(exc)}), exc.status
        try:
            progress._start_twofa_retry_failed(batch_id, row_indexes, items, workers, attempts)
        except Exception:  # noqa: BLE001 - thread startup failures need a safe HTTP response.
            logger.error("Không thể khởi chạy lô thử lại các mục 2FA thất bại: batch=%s", batch_id)
            progress._rollback_twofa_retry_start(batch_id, attempts, previous)
            return jsonify({"ok": False, "error": "Không thể khởi chạy lần thử lại thủ công."}), 500
        return jsonify(progress._twofa_progress_snapshot(batch_id)), 202

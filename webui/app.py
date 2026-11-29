"""
Flask 本地控制台。

复用现有后端：
    core.db                     —— 账号 / 邮箱池 / 任务的 SQLite 持久化与查询
    core.registration_service   —— 线程池批量注册 + 任务日志
    webui.config_editor         —— 安全读写 config/*.py

所有接口返回 JSON；前端是单文件 templates/index.html（原生 JS + fetch）。
默认绑定 127.0.0.1，仅本地访问。
"""
import gzip
import json
import logging
import threading
import time
import uuid
from datetime import timezone
from urllib.parse import urlparse

import pyotp
from flask import Flask, Response, jsonify, render_template, request

from core import (
    codex_agent_service,
    codex_retry_service,
    db,
    extract_link_service,
    free_plus_export,
    live_check_service,
    plan_check_service,
)
from core import registration_service as svc
from core.gmail_api_url_batch_store import GmailApiUrlBatchConflict
from core.openai_auth import account_unusable_message
from webui import config_editor
from webui.auth import init_auth, register_auth_routes

logger = logging.getLogger(__name__)

def _pool_source_arg(default: str = "outlook") -> str:
    src = (request.args.get("source") or "").strip()
    if not src and request.method == "POST":
        data = request.get_json(silent=True) or {}
        src = (data.get("source") or data.get("type") or "").strip()
    return src if src in ("all", "outlook", "generic_api", "imap", "gmail_api_url", "automated_email_api", "otpmail", "bamboommo", "cloudflare_domain") else default




def _with_pool_source(rows: list[dict], source: str) -> list[dict]:
    out = []
    for r in rows:
        x = dict(r)
        x["source"] = source
        if not x.get("copy_line"):
            x["copy_line"] = x.get("email") or ""
        out.append(x)
    return out




def _matches_query(row: dict, q: str | None) -> bool:
    q = str(q or "").strip().lower()
    if not q:
        return True
    try:
        return q in "\n".join(str(v) for v in row.values()).lower()
    except Exception:  # noqa: BLE001
        return False


def _paginate_items(items: list[dict], *, page: int, page_size: int) -> dict:
    page = max(1, int(page or 1))
    page_size = max(1, min(500, int(page_size or 50)))
    total = len(items)
    offset = (page - 1) * page_size
    return {
        "ok": True,
        "items": items[offset:offset + page_size],
        "total": total,
        "page": page,
        "page_size": page_size,
        "offset": offset,
        "limit": page_size,
    }


def _compact_account_for_list(row: dict) -> dict:
    """账号列表轻量对象：只返回当前表格渲染和按钮判断必需字段。

    原则：
    - 不返回完整 Token / Token 预览 / TOTP Secret / Agent Token。
    - 时间戳、错误原因、提链详情等只在前端确实要展示时返回；空值不返回。
    - 复制/下载敏感内容时再通过 /secret 接口按需读取。
    """
    twofa_status = str(row.get("twofa_status") or ("active" if row.get("totp_secret") else "disabled"))
    out = {
        "id": row.get("id"),
        "email": row.get("email"),
        "has_access_token": bool(str(row.get("access_token") or "").strip()),
        "has_session_cookies": bool(isinstance(row.get("session_cookies"), list) and len(row.get("session_cookies")) > 0),
        "totp_enabled": twofa_status == "active" and bool(row.get("totp_secret")),
        "twofa_status": twofa_status,
        "twofa_reactivate_available": twofa_status != "active",
        "codex_agent_has_token": bool(str(row.get("codex_agent_token") or "").strip()),
    }

    extra_raw = row.get("extra_json")
    extra = {}
    if isinstance(extra_raw, str) and extra_raw.strip():
        try:
            extra = json.loads(extra_raw)
        except Exception:  # noqa: BLE001
            extra = {}
    elif isinstance(extra_raw, dict):
        extra = extra_raw
    password = str(
        extra.get("registration_password")
        or row.get("registration_password")
        or ""
    ).strip()
    if password:
        out["password"] = password

    # 这些是列表固定列直接展示字段。
    for key in (
        "user_name", "email_source", "email_domain", "registration_driver", "source_cdk", "registration_ip", "account_locale", "account_country", "account_locale_source", "note", "archived", "created_at",
        "plan_type", "current_plan_type", "plus_trial_eligible",
        "plan_check_status", "codex_status", "codex_agent_status",
        "totp_setup_status",
        "pay153_status", "pay153_checkout_session_kind",
        "free_plus_exported_at", "free_plus_export_count", "free_plus_export_format",
        "free_plus_export_source",
    ):
        if key in row:
            out[key] = row.get(key)

    if row.get("plan_check_status") in ("queued", "running") or row.get("plan_check_ok") is False:
        out["plan_check_ok"] = row.get("plan_check_ok")

    # 下面字段仅在有值时返回，避免每行堆满 null/空字符串/内部状态。
    optional_keys = (
        # 套餐展示补充：付费到期/折扣/失败原因，以及上次成功查询时间（供套餐列在
        # 查询失败时仍能展示已知套餐）。
        "plan_check_error", "plan_checked_at", "plan_last_success_at",
        "plan_expires_at", "plan_renews_at", "renews_at",
        "billing_period", "billing_currency", "discount_amount", "discount_type",
        "discount_expires_at", "discount_promo_campaign_id",
        "token_expired", "token_expires_at",
        # 查活状态。
        "live_check_status", "live_check_error", "live_checked_at",
        "live_check_proxy_used", "live_check_fingerprint_text",
        # 提链成功/失败时才需要。
        "extract_link_status", "extract_link_type", "extract_link_message", "extract_link_error",
        "extract_link_long_url", "extract_link_copy_paste", "extract_link_image_url_png",
        "extract_link_image_url_svg", "extract_link_expires_at",
        # PAY.153 registration-time classification; raw session id stays server-side.
        "pay153_status", "pay153_checkout_session_kind", "pay153_message", "pay153_error",
        "pay153_recovery_required",
        "pay153_checkout_url", "pay153_checked_at", "pay153_completed_at",
        # PAY.153 promotion probe; never expose the raw checkout session id.
        "pay153_promotion_status", "pay153_promotion_ok", "pay153_promotion_message",
        "pay153_promotion_error", "pay153_promotion_proxy_country", "pay153_promotion_proxy_mode",
        "pay153_promotion_checkout_session_kind", "pay153_promotion_amount_verification",
        "pay153_promotion_plus_trial_eligible_before", "pay153_promotion_plus_trial_eligible_after",
        "pay153_promotion_checked_at",
        "pay153_promotion_completed_at",
        # Codex / Agent 状态提示。
        "codex_error", "codex_agent_message", "codex_agent_runtime_id",
        "twofa_status", "twofa_error",
        "codex_agent_sub2api_url", "codex_agent_sub2api_mode", "codex_agent_sub2api_total",
        "totp_setup_error", "totp_setup_message", "totp_setup_started_at", "totp_setup_completed_at",
    )
    for key in optional_keys:
        value = row.get(key)
        if value is not None and value != "":
            out[key] = value
    plan = str(row.get("current_plan_type") or row.get("plan_type") or "").lower()
    if any(x in plan for x in ("plus", "pro", "team", "go")):
        expire = row.get("expires_at")
        if expire:
            out["expires_at"] = expire
    return out


def _account_secret_value(row: dict, field: str, format_name: str = "modern") -> str:
    field = (field or "").strip()
    normalized_format = db._normalize_account_line_format(format_name)
    if field == "access_token":
        return str(row.get("access_token") or "")
    if field == "copy_line":
        return db.account_line(row, normalized_format)
    if field == "codex_agent_token":
        return str(row.get("codex_agent_token") or "")
    if field == "totp_secret":
        return str(row.get("totp_secret") or "")
    if field == "totp_code":
        secret = str(row.get("totp_secret") or "").strip()
        return pyotp.TOTP(secret).now() if secret else ""
    if field == "password":
        extra_raw = row.get("extra_json")
        extra = {}
        if isinstance(extra_raw, str) and extra_raw.strip():
            try:
                extra = json.loads(extra_raw)
            except Exception:  # noqa: BLE001
                extra = {}
        elif isinstance(extra_raw, dict):
            extra = extra_raw
        return str(extra.get("registration_password") or row.get("registration_password") or "未设置")
    if field == "email":
        return str(row.get("email") or "")
    raise ValueError("field 仅支持 email/access_token/copy_line/codex_agent_token/totp_secret/totp_code/password")


def _compact_job_for_list(row: dict) -> dict:
    """注册任务列表轻量对象：只返回表格展示和按钮判断需要的字段。"""
    out = {
        "id": row.get("id"),
        "status": row.get("status"),
    }
    for key in (
        "job_type", "email_source", "parent_job_id", "retry_attempt", "email",
        "started_at", "completed_at", "display_status", "retryable",
        "retry_action", "retry_label", "manual_otp_required", "network_identity",
    ):
        value = row.get(key)
        if value is not None and value != "" and value is not False:
            out[key] = value
    err = str(row.get("error_message") or "").strip()
    if err:
        # 列表只需要摘要；完整错误和堆栈看“任务日志”。
        out["error_message"] = err[:240] + ("…" if len(err) > 240 else "")
    traffic = row.get("network_traffic")
    if isinstance(traffic, dict) and traffic.get("available"):
        # 流量统计只包含字节计数，不带 URL/Header/请求体，可直接随任务列表返回。
        out["network_traffic"] = traffic
    return out


def _job_status_counts(rows: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for row in rows:
        status = str(row.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    counts["active"] = sum(int(counts.get(s, 0) or 0) for s in ("pending", "running", "stopping"))
    return counts


def _read_log_tail(path, *, max_bytes: int, default_running: bool = False, running_fn=None) -> dict:
    if not path.exists():
        return {"ok": True, "log": "", "running": bool(default_running)}
    size = path.stat().st_size
    with path.open("rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
        content = f.read().decode("utf-8", errors="replace")
    running = bool(default_running)
    if callable(running_fn):
        try:
            running = bool(running_fn())
        except Exception:  # noqa: BLE001, S110
            pass
    return {"ok": True, "log": content, "running": running}

def _reenqueue_recovered_plan_checks(account_ids: list[int]) -> None:
    """重启后自动重新入队 token 仍可用的套餐查询，替代人工重新查询。"""
    from core.plan_check_service import enqueue_account_plan_check

    for acc_id in account_ids:
        try:
            account = db.get_account(int(acc_id))
            if not isinstance(account, dict):
                continue
            queued = enqueue_account_plan_check(
                account_id=int(acc_id),
                email=str(account.get("email") or ""),
                access_token=str(account.get("access_token") or ""),
                trigger="startup_recovery",
            )
        except Exception:
            logger.exception("[Plan] Lỗi khi đưa lại lượt kiểm tra gói vào hàng đợi lúc khởi động: id=%s", acc_id)
            continue
        if queued.get("accepted"):
            logger.info("[Plan] Đã đưa lại lượt kiểm tra gói vào hàng đợi lúc khởi động: id=%s", acc_id)
        elif queued.get("error"):
            logger.warning(
                "[Plan] Không thể đưa lại lượt kiểm tra gói vào hàng đợi lúc khởi động: id=%s, error=%s",
                acc_id,
                queued.get("error"),
            )


def create_app(auth_code: str | None = None) -> Flask:
    app = Flask(__name__, template_folder="templates")
    _prepared_downloads: dict[str, dict] = {}

    @app.after_request
    def _compress_json_response(response: Response):
        """默认对 JSON API 响应启用 gzip，减少本地前端拉取大列表的传输体积。"""
        accept_encoding = (request.headers.get("Accept-Encoding") or "").lower()
        # 只有客户端明确声明 gzip 时才压缩；缺少 Accept-Encoding 不等于支持 gzip。
        gzip_allowed = "gzip" in accept_encoding
        if (
            response.direct_passthrough
            or response.headers.get("Content-Encoding")
            or not gzip_allowed
        ):
            return response
        mimetype = (response.mimetype or "").lower()
        if mimetype != "application/json":
            return response
        data = response.get_data()
        if not data or len(data) < 1024:
            return response
        compressed = gzip.compress(data, compresslevel=6)
        if len(compressed) >= len(data):
            return response
        response.set_data(compressed)
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Content-Length"] = str(len(compressed))
        vary = response.headers.get("Vary")
        response.headers["Vary"] = "Accept-Encoding" if not vary else f"{vary}, Accept-Encoding"
        return response

    def _put_prepared_download(
        content: bytes,
        filename: str,
        mimetype: str = "application/zip",
        on_download=None,
    ) -> str:
        now = time.time()
        # 顺手清理 10 分钟前的临时下载，避免内存堆积。
        for k, v in list(_prepared_downloads.items()):
            if now - float(v.get("created_at") or 0) > 600:
                _prepared_downloads.pop(k, None)
        download_id = uuid.uuid4().hex
        _prepared_downloads[download_id] = {
            "content": bytes(content),
            "filename": filename,
            "mimetype": mimetype,
            "created_at": now,
            "on_download": on_download,
        }
        return download_id

    @app.get("/api/downloads/<download_id>")
    def api_prepared_download(download_id: str):
        item = _prepared_downloads.get(str(download_id or ""))
        if not item:
            return jsonify({"ok": False, "error": "下载已过期或不存在，请重新生成"}), 404
        content = item.get("content") or b""
        filename = item.get("filename") or "download.zip"
        mimetype = item.get("mimetype") or "application/octet-stream"
        on_download = item.get("on_download")
        if on_download:
            try:
                on_download()
            except Exception as exc:
                logger.exception("Callback tải xuống thất bại: download_id=%s", download_id)
                return jsonify({"ok": False, "error": f"记录导出状态失败: {type(exc).__name__}: {exc}"}), 500
        _prepared_downloads.pop(str(download_id or ""), None)
        return Response(
            content,
            mimetype=mimetype,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(len(content)),
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "X-Content-Type-Options": "nosniff",
                "X-Download-Options": "noopen",
            },
        )

    init_auth(app, auth_code=auth_code)
    register_auth_routes(app)
    from webui.sub2api_automation_api import register_sub2api_automation_routes

    register_sub2api_automation_routes(app)
    plan_check_recovery = db.recover_interrupted_plan_checks()
    recovered_plan_checks = plan_check_recovery.get("recovered") or []
    if recovered_plan_checks:
        logger.warning("Đã khôi phục %s trạng thái kiểm tra gói bị gián đoạn do WebUI khởi động lại", len(recovered_plan_checks))
        _reenqueue_recovered_plan_checks(plan_check_recovery.get("requeueable") or [])
    recovered_extract_links = db.recover_interrupted_extract_links()
    if recovered_extract_links:
        logger.warning("Đã khôi phục %s trạng thái lấy liên kết bị gián đoạn do WebUI khởi động lại", recovered_extract_links)
    recovered_pay153 = db.recover_interrupted_pay153()
    if recovered_pay153:
        logger.warning("Đã khôi phục %s trạng thái PAY.153 bị gián đoạn do WebUI khởi động lại; hãy xác nhận trước khi thử lại", recovered_pay153)
    recovered_live_checks = db.recover_interrupted_live_checks()
    if recovered_live_checks:
        logger.warning("Đã khôi phục %s trạng thái kiểm tra hoạt động bị gián đoạn do WebUI khởi động lại", recovered_live_checks)
    recovered_codex_agents = db.recover_interrupted_codex_agents()
    if recovered_codex_agents:
        logger.warning("Đã khôi phục %s trạng thái Codex Agent Token bị gián đoạn do WebUI khởi động lại", recovered_codex_agents)
    recovered_totp_setups = db.recover_interrupted_totp_setups()
    if recovered_totp_setups:
        logger.warning("Đã khôi phục %s trạng thái 2FA bị gián đoạn do WebUI khởi động lại", recovered_totp_setups)

    # ----------------------------------------------------------
    # 页面
    # ----------------------------------------------------------
    @app.get("/")
    def index():
        from config import roxybrowser as driver_config
        from core.browser_registry import resolve_browser_profile_provider

        try:
            resolve_browser_profile_provider(getattr(driver_config, "REGISTRATION_DRIVER", ""))
            codex_live_session_supported = True
        except RuntimeError:
            codex_live_session_supported = False
        return render_template(
            "index.html",
            codex_live_session_supported=codex_live_session_supported,
        )

    # ----------------------------------------------------------
    # 统计概览
    # ----------------------------------------------------------
    @app.get("/api/summary")
    def api_summary():
        from config import email as _email_cfg
        from core.email_provider import parse_email_sources
        pool = {"total": 0, "available": 0, "used": 0, "failed": 0}
        summaries = {}
        for src in parse_email_sources(_email_cfg.EMAIL_SOURCE):
            # GPTMail/MailNest/CloudMail 地址按需生成，不属于本地邮箱池。
            if src in ("gptmail", "mailnest", "cloudmail", "cloudflare"):
                continue
            if src not in summaries:
                if src == "automated_email_api":
                    from core.automated_email_api_client import pool_summary

                    summaries[src] = pool_summary()
                elif src == "otpmail":
                    from core.otpgmail_client import pool_summary

                    summaries[src] = pool_summary()
                elif src == "bamboommo":
                    from core.bamboommo_client import pool_summary

                    summaries[src] = pool_summary()
                else:
                    summaries[src] = (
                        db.generic_api_email_pool_summary() if src == "generic_api"
                        else db.imap_email_pool_summary() if src == "imap"
                        else db.gmail_api_url_email_pool_summary() if src == "gmail_api_url"
                        else db.domain_email_pool_summary() if src == "cloudflare_domain"
                        else db.outlook_pool_summary()
                    )
            one = summaries[src]
            for k in pool:
                pool[k] += int(one.get(k, 0) or 0)
        domain_pool = summaries.get("cloudflare_domain") or db.domain_email_pool_summary()
        gmail_api_url_pool = summaries.get("gmail_api_url") or db.gmail_api_url_email_pool_summary()
        return jsonify({
            "accounts": db.count_accounts(),
            "outlook_total": pool.get("total", 0),
            "outlook_available": pool.get("available", 0),
            "outlook_used": pool.get("used", 0),
            "outlook_failed": pool.get("failed", 0),
            "gmail_api_url_total": gmail_api_url_pool.get("total", 0),
            "gmail_api_url_available": gmail_api_url_pool.get("available", 0),
            "gmail_api_url_alias_total": gmail_api_url_pool.get("alias_total", 0),
            "gmail_api_url_alias_available": gmail_api_url_pool.get("alias_available", 0),
            "gmail_api_url_alias_source_available": gmail_api_url_pool.get("alias_source_available", 0),
            "domain_total": domain_pool.get("total", 0),
            "domain_available": domain_pool.get("available", 0),
            "domain_used": domain_pool.get("used", 0),
            "domain_failed": domain_pool.get("failed", 0),
        })

    # ----------------------------------------------------------
    # 已注册账号
    # ----------------------------------------------------------
    @app.get("/api/accounts")
    def api_accounts():
        limit = request.args.get("limit", default=500, type=int)
        archived = str(request.args.get("archived", default="0") or "0").lower()
        plan_filter = str(request.args.get("plan", default="") or "").lower()
        pay153_kind = str(request.args.get("pay153_kind", default="") or "").strip().lower()
        twofa_filter = str(request.args.get("twofa_status", default="") or "").strip().lower()
        codex_filter = str(request.args.get("codex_status", default="") or "").strip().lower()
        totp_filter = str(
            request.args.get("totp_status")
            or request.args.get("totp_filter")
            or ""
        ).strip().lower()
        q = str(request.args.get("q", default="") or "").strip()
        date_from = str(request.args.get("date_from", default="") or "").strip() or None
        date_to = str(request.args.get("date_to", default="") or "").strip() or None
        account_locale_filter = str(request.args.get("account_locale", default="") or "").strip().lower()
        email_source_filter = str(request.args.get("email_source", default="") or "").strip().lower()
        email_domain_filter = str(request.args.get("email_domain", default="") or "").strip().lower()
        registration_driver_filter = str(request.args.get("registration_driver", default="") or "").strip().lower()
        free_plus_export_filter = str(request.args.get("free_plus_export", default="") or "").lower()
        # 新分页接口：传 page/page_size 或 paged=1 时返回 {items,total,page,page_size,...}
        paged = str(request.args.get("paged", default="") or "").lower() in {"1", "true", "yes"}
        page_arg = request.args.get("page", default=None, type=int)
        page_size_arg = request.args.get("page_size", default=None, type=int)
        if paged or page_arg is not None or page_size_arg is not None:
            page = max(1, int(page_arg or 1))
            page_size = max(1, min(500, int(page_size_arg or limit or 50)))
            offset = (page - 1) * page_size
            page_kwargs = {
                "limit": page_size,
                "offset": offset,
                "archived": archived,
                "plan_filter": plan_filter,
                "pay153_kind_filter": pay153_kind or None,
                "twofa_filter": twofa_filter,
                "codex_filter": codex_filter,
                "q": q,
                "free_plus_export_filter": free_plus_export_filter,
                "date_from": date_from,
                "date_to": date_to,
                "account_locale_filter": account_locale_filter,
                "email_source_filter": email_source_filter,
                "email_domain_filter": email_domain_filter,
                "totp_filter": totp_filter,
            }
            if registration_driver_filter:
                page_kwargs["registration_driver_filter"] = registration_driver_filter
            result = db.list_accounts_page(**page_kwargs)
            result["items"] = [_compact_account_for_list(r) for r in (result.get("items") or [])]
            result.update({"ok": True, "page": page, "page_size": page_size, "compact": True})
            return jsonify(result)
        list_kwargs = {
            "limit": limit,
            "archived": archived,
            "plan_filter": plan_filter,
            "pay153_kind_filter": pay153_kind or None,
            "twofa_filter": twofa_filter,
            "codex_filter": codex_filter,
            "q": q,
            "free_plus_export_filter": free_plus_export_filter,
            "date_from": date_from,
            "date_to": date_to,
            "account_locale_filter": account_locale_filter,
            "email_source_filter": email_source_filter,
            "email_domain_filter": email_domain_filter,
            "totp_filter": totp_filter,
        }
        if registration_driver_filter:
            list_kwargs["registration_driver_filter"] = registration_driver_filter
        accounts = [
            {k: v for k, v in row.items() if k not in {"session_cookies", "session_cookies_updated_at"}}
            for row in db.list_accounts(**list_kwargs)
        ]
        return jsonify(accounts)

    @app.get("/api/accounts/filtered-ids")
    def api_accounts_filtered_ids():
        """Return IDs matching exactly the current account filters for bulk actions."""
        limit = request.args.get("limit", default=5001, type=int)
        archived = str(request.args.get("archived", default="0") or "0").lower()
        plan_filter = str(request.args.get("plan", default="") or "").lower()
        pay153_kind = str(request.args.get("pay153_kind", default="") or "").strip().lower()
        twofa_filter = str(request.args.get("twofa_status", default="") or "").strip().lower()
        codex_filter = str(request.args.get("codex_status", default="") or "").strip().lower()
        q = str(request.args.get("q", default="") or "").strip()
        date_from = str(request.args.get("date_from", default="") or "").strip() or None
        date_to = str(request.args.get("date_to", default="") or "").strip() or None
        account_locale_filter = str(request.args.get("account_locale", default="") or "").strip().lower()
        email_source_filter = str(request.args.get("email_source", default="") or "").strip().lower()
        email_domain_filter = str(request.args.get("email_domain", default="") or "").strip().lower()
        registration_driver_filter = str(request.args.get("registration_driver", default="") or "").strip().lower()
        totp_filter = str(request.args.get("totp_status") or request.args.get("totp_filter") or "").strip().lower()
        free_plus_export_filter = str(request.args.get("free_plus_export", default="") or "").lower()
        normalized_limit = max(1, min(5001, int(limit or 5001)))
        list_kwargs = {
            "limit": normalized_limit,
            "archived": archived,
            "plan_filter": plan_filter,
            "pay153_kind_filter": pay153_kind or None,
            "twofa_filter": twofa_filter,
            "codex_filter": codex_filter,
            "q": q,
            "free_plus_export_filter": free_plus_export_filter,
            "date_from": date_from,
            "date_to": date_to,
            "account_locale_filter": account_locale_filter,
            "email_source_filter": email_source_filter,
            "email_domain_filter": email_domain_filter,
            "totp_filter": totp_filter,
        }
        if registration_driver_filter:
            list_kwargs["registration_driver_filter"] = registration_driver_filter
        rows = db.list_accounts(**list_kwargs)
        return jsonify({
            "ok": True,
            "account_ids": [int(row["id"]) for row in rows if row.get("id") is not None],
            "count": len(rows),
            "limit": normalized_limit,
        })

    @app.get("/api/accounts/email-domains")
    def api_accounts_email_domains():
        """Return the non-sensitive email-domain taxonomy used by the account filter."""
        from collections import Counter

        archived = str(request.args.get("archived", default="0") or "0").lower()
        rows = db.list_accounts(limit=5001, archived=archived)
        counts = Counter(str(row.get("email_domain") or "unknown").lower() for row in rows)
        domains = [
            {"value": domain, "count": count}
            for domain, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
            if domain != "unknown"
        ]
        return jsonify({
            "ok": True,
            "domains": domains,
            "unknown_count": counts.get("unknown", 0),
        })

    @app.get("/api/accounts/plan-check-status")
    def api_account_plan_check_status():
        """套餐查询轻量状态，不返回 Token、邮箱密码等敏感字段。"""
        limit = request.args.get("limit", default=5000, type=int)
        archived = str(request.args.get("archived", default="0") or "0").lower()
        plan_filter = str(request.args.get("plan", default="") or "").lower()
        pay153_kind = str(request.args.get("pay153_kind", default="") or "").strip().lower()
        twofa_filter = str(request.args.get("twofa_status", default="") or "").strip().lower()
        codex_filter = str(request.args.get("codex_status", default="") or "").strip().lower()
        totp_filter = str(
            request.args.get("totp_status")
            or request.args.get("totp_filter")
            or ""
        ).strip().lower()
        q = str(request.args.get("q", default="") or "").strip()
        date_from = str(request.args.get("date_from", default="") or "").strip() or None
        date_to = str(request.args.get("date_to", default="") or "").strip() or None
        free_plus_export_filter = str(request.args.get("free_plus_export", default="") or "").lower()
        date_from = str(request.args.get("date_from", default="") or "").strip() or None
        date_to = str(request.args.get("date_to", default="") or "").strip() or None
        account_locale_filter = str(request.args.get("account_locale", default="") or "").strip().lower()
        email_source_filter = str(request.args.get("email_source", default="") or "").strip().lower()
        email_domain_filter = str(request.args.get("email_domain", default="") or "").strip().lower()
        registration_driver_filter = str(request.args.get("registration_driver", default="") or "").strip().lower()
        page_arg = request.args.get("page", default=None, type=int)
        page_size_arg = request.args.get("page_size", default=None, type=int)
        if page_arg is not None or page_size_arg is not None:
            page = max(1, int(page_arg or 1))
            page_size = max(1, min(500, int(page_size_arg or limit or 50)))
            offset = (page - 1) * page_size
            status_kwargs = {
                "limit": page_size,
                "offset": offset,
                "archived": archived,
                "plan_filter": plan_filter,
                "pay153_kind_filter": pay153_kind or None,
                "twofa_filter": twofa_filter,
                "codex_filter": codex_filter,
                "q": q,
                "free_plus_export_filter": free_plus_export_filter,
                "date_from": date_from,
                "date_to": date_to,
                "account_locale_filter": account_locale_filter,
                "email_source_filter": email_source_filter,
                "email_domain_filter": email_domain_filter,
                "totp_filter": totp_filter,
            }
            if registration_driver_filter:
                status_kwargs["registration_driver_filter"] = registration_driver_filter
            snapshot = db.list_account_plan_check_statuses(**status_kwargs)
            snapshot.update({"page": page, "page_size": page_size})
        else:
            status_kwargs = {
                "limit": max(1, min(5000, limit)),
                "archived": archived,
                "plan_filter": plan_filter,
                "pay153_kind_filter": pay153_kind or None,
                "twofa_filter": twofa_filter,
                "codex_filter": codex_filter,
                "q": q,
                "free_plus_export_filter": free_plus_export_filter,
                "date_from": date_from,
                "date_to": date_to,
                "account_locale_filter": account_locale_filter,
                "email_source_filter": email_source_filter,
                "email_domain_filter": email_domain_filter,
                "totp_filter": totp_filter,
            }
            if registration_driver_filter:
                status_kwargs["registration_driver_filter"] = registration_driver_filter
            snapshot = db.list_account_plan_check_statuses(**status_kwargs)
        snapshot["queue"] = plan_check_service.queue_settings()
        return jsonify(snapshot)

    @app.post("/api/accounts/<int:acc_id>/cookie-browser-login")
    def api_account_cookie_browser_login(acc_id: int):
        """Mở trình duyệt theo cấu hình, nạp cookie đã lưu và mở ChatGPT để kiểm tra tài khoản."""
        from core.cookie_browser_login import launch_cookie_browser_login

        result = launch_cookie_browser_login(acc_id)
        status = int(result.pop("status", 200 if result.get("ok") else 400))
        return jsonify(result), status

    @app.post("/api/accounts/<int:acc_id>/twofa/reactivate")
    def api_account_twofa_reactivate(acc_id: int):
        """从账号列表重新登录并补做 2FA。"""
        data = request.get_json(silent=True) or {}
        try:
            workers = max(1, min(16, int(data.get("workers", svc.get_executor_workers()))))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "workers 非法"}), 400
        result = svc.retry_account_twofa(acc_id, workers=workers)
        if not result.get("ok"):
            return jsonify(result), int(result.get("status") or 400)
        return jsonify(result)

    @app.post("/api/accounts/twofa/reactivate-bulk")
    def api_accounts_twofa_reactivate_bulk():
        """批量重新登录账号并补做 2FA。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "Khôi phục 2FA chỉ xử lý tối đa 500 tài khoản mỗi lần"}), 400
        try:
            workers = max(1, min(16, int(data.get("workers", svc.get_executor_workers()))))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Số luồng không hợp lệ"}), 400
        result = svc.retry_accounts_twofa(ids, workers=workers)
        if not result.get("ok"):
            return jsonify(result), int(result.get("status") or 400)
        return jsonify(result), 202


    @app.get("/api/accounts/<int:acc_id>/secret")
    def api_account_secret(acc_id: int):
        """按需读取单账号敏感值，避免账号列表一次性下发完整 Token/整行。"""
        field = str(request.args.get("field") or "").strip()
        format_name = str(request.args.get("format") or "modern").strip()
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        try:
            value = _account_secret_value(acc, field, format_name)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "id": acc_id, "field": field, "format": format_name, "value": value})

    @app.post("/api/accounts/secret-bulk")
    def api_accounts_secret_bulk():
        """按需批量读取账号敏感值。Body {account_ids:[...], field}."""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        field = str(data.get("field") or "").strip()
        format_name = str(data.get("format") or "modern").strip()
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids phải là một danh sách không rỗng"}), 400
        if len(ids) > 5000:
            return jsonify({"ok": False, "error": "单次最多读取 5000 个账号"}), 400
        values = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            try:
                value = _account_secret_value(acc, field, format_name)
            except ValueError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            if value:
                values.append({"id": acc_id, "email": acc.get("email"), "value": value})
            else:
                skipped.append({"id": acc_id, "email": acc.get("email"), "reason": "值为空"})
        return jsonify({"ok": True, "field": field, "format": format_name, "values": values, "count": len(values), "skipped": skipped})

    @app.post("/api/accounts/free-plus/export")
    def api_accounts_free_plus_export():
        data = request.get_json(silent=True) or {}
        export_kwargs = {
            "scope": data.get("scope") or "selected",
            "account_ids": data.get("account_ids") or data.get("ids"),
            "format_name": data.get("format") or "modern",
            "archived": data.get("archived") or "all",
            "q": data.get("q") or "",
            "codex_filter": data.get("codex_status") or "",
            "date_from": data.get("date_from") or "",
            "date_to": data.get("date_to") or "",
            "account_locale_filter": data.get("account_locale") or "",
            "email_source_filter": data.get("email_source") or "",
            "email_domain_filter": data.get("email_domain") or "",
            "twofa_filter": data.get("twofa_status") or "",
            "totp_filter": data.get("totp_status") or data.get("totp_filter") or "",
        }
        registration_driver_filter = str(data.get("registration_driver") or "").strip()
        if registration_driver_filter:
            export_kwargs["registration_driver_filter"] = registration_driver_filter
        plan_filter = str(data.get("plan") or "").strip()
        if plan_filter:
            export_kwargs["plan_filter"] = plan_filter
        try:
            prepared = free_plus_export.prepare_export(**export_kwargs)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

        updated, skipped = db.mark_accounts_free_plus_exported(
            prepared["account_ids"],
            format_name=prepared["format"],
        )
        if len(updated) != len(prepared["account_ids"]):
            details = "; ".join(str(item.get("reason") or item.get("id")) for item in skipped)
            return jsonify({"ok": False, "error": details or "部分账号状态未更新", "skipped": skipped}), 409

        download_id = _put_prepared_download(
            prepared["content"],
            prepared["filename"],
            "text/plain; charset=utf-8",
        )
        return jsonify({
            "ok": True,
            "prepared": True,
            "download_url": f"/api/downloads/{download_id}",
            "filename": prepared["filename"],
            "count": prepared["count"],
            "accounts": prepared["accounts"],
            "skipped": prepared["skipped"],
            "skipped_count": len(prepared["skipped"]),
        })

    @app.post("/api/accounts/free-plus/export-state")
    def api_accounts_free_plus_export_state():
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 5000:
            return jsonify({"ok": False, "error": "单次最多更新 5000 个账号"}), 400
        try:
            normalized_ids = [int(item) for item in ids]
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "account_ids 包含非法 ID"}), 400
        updated, skipped = db.set_accounts_free_plus_export_state(
            normalized_ids,
            exported=bool(data.get("exported")),
        )
        return jsonify({
            "ok": True,
            "updated": updated,
            "updated_count": len(updated),
            "skipped": skipped,
            "skipped_count": len(skipped),
        })

    @app.post("/api/accounts/free-plus/recover-latest")
    def api_accounts_free_plus_recover_latest():
        data = request.get_json(silent=True) or {}
        try:
            prepared = free_plus_export.prepare_recovery_export(
                format_name=data.get("format") or None,
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        download_id = _put_prepared_download(
            prepared["content"],
            prepared["filename"],
            "text/plain; charset=utf-8",
        )
        return jsonify({
            "ok": True,
            "download_url": f"/api/downloads/{download_id}",
            "filename": prepared["filename"],
            "format": prepared["format"],
            "exported_at": prepared["exported_at"],
            "count": prepared["count"],
        })

    @app.post("/api/accounts/<int:acc_id>/archive")
    def api_account_archive(acc_id: int):
        """归档/取消归档一个账号。Body {archived: true|false}。"""
        data = request.get_json(silent=True) or {}
        archived = bool(data.get("archived", True))
        updated = db.archive_account(acc_id=acc_id, archived=archived)
        if not updated:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        return jsonify({"ok": True, "updated": True, "id": acc_id, "archived": archived})

    @app.post("/api/accounts/archive-bulk")
    def api_accounts_archive_bulk():
        """批量归档/取消归档账号。Body {account_ids:[...], archived:true|false}。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        archived = bool(data.get("archived", True))
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 5000:
            return jsonify({"ok": False, "error": "单次最多归档 5000 个账号"}), 400
        account_ids = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            account_ids.append(acc_id)
        updated, db_skipped = db.archive_accounts(account_ids=account_ids, archived=archived)
        skipped.extend(db_skipped)
        return jsonify({"ok": True, "updated": updated, "updated_count": len(updated), "archived": archived, "skipped": skipped})

    @app.post("/api/accounts/<int:acc_id>/delete")
    def api_account_delete(acc_id: int):
        """删除一个已注册账号记录。只删除本地保存的账号/token记录，不改邮箱池状态。"""
        deleted = db.delete_account(acc_id=acc_id)
        if not deleted:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        return jsonify({"ok": True, "deleted": True})

    @app.post("/api/accounts/delete-bulk")
    def api_accounts_delete_bulk():
        """批量删除已注册账号记录。Body {account_ids: [...]} 或 {ids: [...]}。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 5000:
            return jsonify({"ok": False, "error": "单次最多删除 5000 个账号"}), 400
        account_ids = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            account_ids.append(acc_id)
        deleted, db_skipped = db.delete_accounts(account_ids=account_ids)
        skipped.extend(db_skipped)
        return jsonify({
            "ok": True,
            "deleted": deleted,
            "deleted_count": len(deleted),
            "skipped": skipped,
        })

    @app.post("/api/accounts/<int:acc_id>/note")
    def api_account_note(acc_id: int):
        """更新单个已注册账号备注。Body {note: "..."}，空字符串表示清空。"""
        data = request.get_json(silent=True) or {}
        note = str(data.get("note") or "")
        if len(note) > 2000:
            return jsonify({"ok": False, "error": "备注最多 2000 个字符"}), 400
        updated = db.update_account_note(acc_id=acc_id, note=note)
        if not updated:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        return jsonify({"ok": True, "updated": True, "id": acc_id, "note": note})

    @app.post("/api/accounts/<int:acc_id>/totp-setup")
    def api_account_totp_setup(acc_id: int):
        """兼容旧入口，但强制通过浏览器重新登录完成 2FA。"""
        data = request.get_json(silent=True) or {}
        try:
            workers = max(1, min(16, int(data.get("workers", svc.get_executor_workers()))))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "workers 非法"}), 400
        result = svc.retry_account_twofa(acc_id, workers=workers)
        if not result.get("ok"):
            return jsonify(result), int(result.get("status") or 400)
        return jsonify(result)

    @app.post("/api/accounts/totp-setup-bulk")
    def api_accounts_totp_setup_bulk():
        """旧路径别名：统一走重新登录后补做 2FA 的流程。"""
        return api_accounts_twofa_reactivate_bulk()

    @app.post("/api/accounts/note-bulk")
    def api_accounts_note_bulk():
        """批量更新已注册账号备注。Body {account_ids: [...], note: "..."}，空字符串表示清空。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        note = str(data.get("note") or "")
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 5000:
            return jsonify({"ok": False, "error": "单次最多备注 5000 个账号"}), 400
        if len(note) > 2000:
            return jsonify({"ok": False, "error": "备注最多 2000 个字符"}), 400

        account_ids = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            account_ids.append(acc_id)
        updated, db_skipped = db.update_accounts_note(account_ids=account_ids, note=note)
        skipped.extend(db_skipped)
        return jsonify({
            "ok": True,
            "updated": updated,
            "updated_count": len(updated),
            "skipped": skipped,
            "skipped_count": len(skipped),
        })

    @app.post("/api/accounts/check-live-bulk")
    def api_accounts_check_live_bulk():
        """批量查活：加入后台队列；协议 BrowserSession 指纹环境重新登录并刷新最新 AT。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多查活 500 个账号"}), 400

        account_ids: list[int] = []
        skipped: list[dict] = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            account_ids.append(acc_id)

        accounts = []
        for acc_id in account_ids:
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            email = str(acc.get("email") or "").strip()
            if not email:
                skipped.append({"id": acc_id, "reason": "邮箱为空"})
                continue
            accounts.append(acc)

        started = []
        busy_count = 0
        failed = []
        for acc in accounts:
            acc_id = int(acc.get("id") or 0)
            email = str(acc.get("email") or "")
            queued = live_check_service.enqueue_account_live_check(
                account_id=acc_id,
                email=email,
                trigger="manual",
                # 查活按“查套餐”同一套网络选路：
                # PLAN_CHECK_PROXY_MODE / PLAN_CHECK_PROXY / PROXY_POOL。
                # 不复用账号注册时的 proxy_used，避免旧注册出口被 CF 403 后一直失败。
                proxy=None,
            )
            if queued.get("accepted"):
                started.append({"id": acc_id, "email": email, "status": "queued"})
            elif queued.get("busy"):
                busy_count += 1
                skipped.append({"id": acc_id, "email": email, "reason": queued.get("error") or "正在查活"})
            else:
                failed.append({"id": acc_id, "email": email, "error": queued.get("error") or "入队失败"})

        return jsonify({
            "ok": True,
            "message": f"已入队 {len(started)} 个查活任务",
            "started": started,
            "started_count": len(started),
            "busy_count": busy_count,
            "failed": failed,
            "failed_count": len(failed),
            "skipped": skipped,
            "queue": live_check_service.queue_settings(),
        }), 202


    @app.post("/api/accounts/check-plan")
    def api_account_check_plan():
        """把单账号套餐查询加入后台队列。Body {account_id|email, proxy?, timezone_offset_min?}"""
        data = request.get_json(silent=True) or {}
        acc_id = data.get("account_id") or data.get("id")
        email = (data.get("email") or "").strip()
        acc = None
        if acc_id is not None:
            try:
                acc = db.get_account(int(acc_id))
            except Exception:  # noqa: BLE001
                acc = None
        if acc is None and email:
            acc = db.get_account_by_email(email)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        token = (acc.get("access_token") or "").strip()
        if not token:
            return jsonify({"ok": False, "error": "该账号没有 access_token"}), 400
        account_id = int(acc.get("id"))
        queued = plan_check_service.enqueue_account_plan_check(
            account_id=account_id,
            email=acc.get("email") or "",
            access_token=token,
            trigger="manual",
            proxy=data.get("proxy") if "proxy" in data else None,
            timezone_offset_min=str(data.get("timezone_offset_min") or "-"),
        )
        if queued.get("busy"):
            return jsonify({"ok": False, **queued}), 409
        if not queued.get("accepted"):
            return jsonify({"ok": False, **queued}), 503
        return jsonify({"ok": True, "started": True, **queued}), 202

    @app.post("/api/accounts/<int:acc_id>/pay153/retry")
    def api_account_pay153_retry(acc_id: int):
        """显式重试 PAY.153；中断状态必须由操作者确认后才会再次 checkout。"""
        data = request.get_json(silent=True) or {}
        from core.registration_auto_pay153 import enqueue_registration_pay153_retry

        queued = enqueue_registration_pay153_retry(
            account_id=acc_id,
            proxy=data.get("proxy") if "proxy" in data else None,
            confirm_ambiguous_checkout=data.get("confirm_ambiguous_checkout") is True,
        )
        if queued.get("recovery_required"):
            return jsonify({"ok": False, **queued}), 409
        if queued.get("busy"):
            return jsonify({"ok": False, **queued}), 409
        if not queued.get("accepted"):
            status = 404 if queued.get("error") == "账号不存在" else 503
            return jsonify({"ok": False, **queued}), status
        return jsonify({"ok": True, "started": True, **queued}), 202

    @app.post("/api/accounts/<int:acc_id>/pay153/promotion")
    def api_account_pay153_promotion(acc_id: int):
        """使用越南代理把 Free 账号的 PAY.153 promotion probe 加入后台队列。"""
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        token = str(acc.get("access_token") or "").strip()
        if not token:
            return jsonify({"ok": False, "error": "该账号没有 access_token"}), 400

        raw_data = request.get_json(silent=True)
        data = raw_data if isinstance(raw_data, dict) else {}
        queued = plan_check_service.enqueue_account_plan_check(
            account_id=int(acc.get("id") or acc_id),
            email=acc.get("email") or "",
            access_token=token,
            trigger="manual_pay153_promotion",
            # The worker owns route selection and must use rotating/proxy-pool
            # policy; do not accept a direct or browser-supplied route here.
            proxy=None,
            timezone_offset_min=str(data.get("timezone_offset_min") or "-"),
        )
        if queued.get("busy"):
            return jsonify({"ok": False, **queued}), 409
        if not queued.get("accepted"):
            return jsonify({"ok": False, **queued}), 503
        return jsonify({
            "ok": True,
            "started": True,
            "message": "Promotion VN đã được đưa vào hàng đợi PAY.153",
            **queued,
        }), 202

    @app.post("/api/accounts/check-plan-bulk")
    def api_accounts_check_plan_bulk():
        """批量把套餐查询加入统一后台队列。Body {account_ids:[...], proxy?, timezone_offset_min?}"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多查询 500 个账号"}), 400
        # 与单账号查询保持一致：未传时使用独立网络策略。
        proxy = data.get("proxy") if "proxy" in data else None
        timezone_offset_min = str(data.get("timezone_offset_min") or "-")

        items = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except Exception:  # noqa: BLE001
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            if not (acc.get("access_token") or "").strip():
                skipped.append({"id": acc_id, "email": acc.get("email"), "reason": "缺少 access_token"})
                continue
            items.append(acc)

        started = []
        busy = []
        failed = []
        for acc in items:
            queued = plan_check_service.enqueue_account_plan_check(
                account_id=int(acc.get("id")),
                email=acc.get("email") or "",
                access_token=acc.get("access_token") or "",
                trigger="manual_bulk",
                proxy=proxy,
                timezone_offset_min=timezone_offset_min,
            )
            item = {"id": acc.get("id"), "email": acc.get("email"), **queued}
            if queued.get("accepted"):
                started.append(item)
            elif queued.get("busy"):
                busy.append(item)
            else:
                failed.append(item)
        return jsonify({
            "ok": True,
            "started": started,
            "started_count": len(started),
            "busy": busy,
            "busy_count": len(busy),
            "failed": failed,
            "failed_count": len(failed),
            "skipped": skipped,
            "skipped_count": len(skipped),
        }), 202

    @app.post("/api/accounts/check-plan-import")
    def api_accounts_check_plan_import():
        """Đối chiếu email, đăng nhập/lưu tài khoản thiếu token, rồi kiểm tra gói."""
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "Body phải là một đối tượng JSON"}), 400
        emails = data.get("emails")
        if not isinstance(emails, str) or not emails.strip():
            return jsonify({"ok": False, "error": "emails phải chứa danh sách email, mỗi dòng một email"}), 400
        if len(emails) > 256_000:
            return jsonify({"ok": False, "error": "Nội dung quá lớn, mỗi lần tối đa 256 KB"}), 413

        from core import account_plan_import

        try:
            login_network_mode = data.get("login_network_mode") or "auto"
            force_login_emails = data.get("force_login_emails") or []
            if not isinstance(force_login_emails, list) or any(not isinstance(email, str) for email in force_login_emails):
                return jsonify({"ok": False, "error": "force_login_emails phải là danh sách email"}), 400
            if len(force_login_emails) > 500:
                return jsonify({"ok": False, "error": "force_login_emails tối đa 500 email"}), 400
            result = account_plan_import.queue_imported_plan_checks(
                emails,
                get_account_by_email=db.get_account_by_email,
                enqueue=plan_check_service.enqueue_account_plan_check,
                login_network_mode=login_network_mode,
                force_login_emails=force_login_emails,
                preflight_login_network=account_plan_import.preflight_login_network,
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if result.get("parsed_count", 0) == 0:
            return jsonify({"ok": False, "error": "Không tìm thấy dòng email hợp lệ"}), 400
        return jsonify(result), 202

    @app.get("/api/accounts/check-plan-import-status")
    def api_accounts_check_plan_import_status():
        """Trả về trạng thái kiểm tra và các tài khoản có gói Free."""
        raw_ids = request.args.get("account_ids") or request.args.get("ids") or ""
        raw_values = [value.strip() for value in str(raw_ids).split(",") if value.strip()]
        if not raw_values:
            return jsonify({"ok": False, "error": "account_ids phải là danh sách ID, ngăn cách bằng dấu phẩy"}), 400
        if len(raw_values) > 500:
            return jsonify({"ok": False, "error": "Mỗi lần chỉ được kiểm tra tối đa 500 tài khoản"}), 400

        account_ids: list[int] = []
        seen: set[int] = set()
        for raw in raw_values:
            try:
                account_id = int(raw)
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": f"account_id không hợp lệ: {raw}"}), 400
            if account_id not in seen:
                seen.add(account_id)
                account_ids.append(account_id)

        from core import account_plan_import

        rows = [row for account_id in account_ids if (row := db.get_account(account_id))]
        result = account_plan_import.build_import_plan_status(rows)
        result["not_found_count"] = len(account_ids) - len(rows)
        return jsonify(result)

    @app.get("/api/extract-link/cdk")
    def api_extract_link_cdk():
        """查询当前配置或传入 CDK 的剩余次数。"""
        try:
            backend = extract_link_service.backend_status()
            if backend.get("mode") == "local":
                return jsonify({"ok": True, **backend, "cdk_remaining": None})
            code = (request.args.get("code") or "").strip() or None
            return jsonify({"ok": True, **extract_link_service.query_cdk(cdk=code)})
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400

    @app.get("/api/extract-link/status")
    def api_extract_link_status():
        """Return active extraction backend without exposing credentials."""
        try:
            return jsonify({"ok": True, **extract_link_service.backend_status()})
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400

    @app.get("/api/extract-link/options")
    def api_extract_link_options():
        """Return the payment-method selector data for the active backend."""
        try:
            return jsonify({"ok": True, **extract_link_service.payment_method_options()})
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400

    @app.get("/api/extract-link/proxies")
    def api_extract_link_proxies():
        """Return masked configured-pool entries for the Extract URL workspace."""
        try:
            return jsonify({"ok": True, **extract_link_service.proxy_options()})
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400

    def _extract_proxy_args(data: dict) -> dict:
        """Resolve proxy input fields without returning proxy credentials to clients."""
        return {
            "proxy": data.get("proxy") or None,
            "payment_proxy": data.get("payment_proxy") or None,
            "promotion_proxy": data.get("promotion_proxy") or None,
            "proxy_pool_index": data.get("proxy_pool_index"),
            "payment_proxy_pool_index": data.get("payment_proxy_pool_index"),
            "promotion_proxy_pool_index": data.get("promotion_proxy_pool_index"),
        }

    def _is_extract_eligible(acc: dict) -> bool:
        plan = str(acc.get("current_plan_type") or acc.get("plan_type") or "").lower()
        return plan == "free" and bool(acc.get("plus_trial_eligible"))

    @app.post("/api/accounts/extract-link")
    def api_account_extract_link():
        """单账号提链。Body {account_id|id, link_type?, cdk?}。"""
        data = request.get_json(silent=True) or {}
        acc_id = data.get("account_id") or data.get("id")
        try:
            acc = db.get_account(int(acc_id))
        except Exception:  # noqa: BLE001
            acc = None
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        if not _is_extract_eligible(acc):
            return jsonify({"ok": False, "error": "仅支持 free(可Plus试用) 账号提链；请先查询套餐确认资格"}), 400
        token = (acc.get("access_token") or "").strip()
        if not token:
            return jsonify({"ok": False, "error": "该账号没有 access_token"}), 400
        try:
            queued = extract_link_service.enqueue_account_extract(
                account_id=int(acc.get("id")),
                email=acc.get("email") or "",
                access_token=token,
                trigger="manual",
                link_type=data.get("link_type"),
                cdk=data.get("cdk"),
                **_extract_proxy_args(data),
            )
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400
        if queued.get("busy"):
            return jsonify({"ok": False, **queued}), 409
        if not queued.get("accepted"):
            return jsonify({"ok": False, **queued}), 503
        return jsonify({"ok": True, "started": True, **{k: v for k, v in queued.items() if k != "future"}}), 202

    @app.post("/api/accounts/extract-link-bulk")
    def api_accounts_extract_link_bulk():
        """批量提链。Body {account_ids:[...], link_type?, cdk?}。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多提链 500 个账号"}), 400

        started = []
        busy = []
        failed = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except Exception:  # noqa: BLE001
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            email = acc.get("email")
            if not _is_extract_eligible(acc):
                skipped.append({"id": acc_id, "email": email, "reason": "不是 free(可Plus试用)"})
                continue
            token = (acc.get("access_token") or "").strip()
            if not token:
                skipped.append({"id": acc_id, "email": email, "reason": "缺少 access_token"})
                continue
            try:
                queued = extract_link_service.enqueue_account_extract(
                    account_id=acc_id,
                    email=email or "",
                    access_token=token,
                    trigger="manual_bulk",
                    link_type=data.get("link_type"),
                    cdk=data.get("cdk"),
                    **_extract_proxy_args(data),
                )
            except Exception as exc:  # noqa: BLE001
                failed.append({"id": acc_id, "email": email, "error": f"{type(exc).__name__}: {exc}"})
                continue
            item = {"id": acc_id, "email": email, **{k: v for k, v in queued.items() if k != "future"}}
            if queued.get("accepted"):
                started.append(item)
            elif queued.get("busy"):
                busy.append(item)
            else:
                failed.append(item)
        return jsonify({
            "ok": True,
            "started": started,
            "started_count": len(started),
            "busy": busy,
            "busy_count": len(busy),
            "failed": failed,
            "failed_count": len(failed),
            "skipped": skipped,
            "skipped_count": len(skipped),
        }), 202

    @app.post("/api/accounts/codex-agent")
    def api_account_codex_agent():
        """单账号生成 Codex Agent Token。Body {account_id|id, verify_task?}。"""
        data = request.get_json(silent=True) or {}
        acc_id = data.get("account_id") or data.get("id")
        try:
            acc = db.get_account(int(acc_id))
        except Exception:  # noqa: BLE001
            acc = None
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        token = (acc.get("access_token") or "").strip()
        if not token:
            return jsonify({"ok": False, "error": "该账号没有 access_token"}), 400
        try:
            queued = codex_agent_service.enqueue_account_codex_agent(
                account_id=int(acc.get("id")),
                email=acc.get("email") or "",
                access_token=token,
                trigger="manual",
                verify_task=bool(data.get("verify_task", True)),
            )
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400
        if queued.get("busy"):
            return jsonify({"ok": False, **queued}), 409
        if not queued.get("accepted"):
            return jsonify({"ok": False, **queued}), 503
        return jsonify({"ok": True, "started": True, **{k: v for k, v in queued.items() if k != "future"}}), 202

    @app.post("/api/accounts/codex-agent-bulk")
    def api_accounts_codex_agent_bulk():
        """批量生成 Codex Agent Token。Body {account_ids:[...], verify_task?}。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多提交 500 个账号"}), 400

        started = []
        busy = []
        failed = []
        skipped = []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except Exception:  # noqa: BLE001
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            email = acc.get("email")
            token = (acc.get("access_token") or "").strip()
            if not token:
                skipped.append({"id": acc_id, "email": email, "reason": "缺少 access_token"})
                continue
            try:
                queued = codex_agent_service.enqueue_account_codex_agent(
                    account_id=acc_id,
                    email=email or "",
                    access_token=token,
                    trigger="manual_bulk",
                    verify_task=bool(data.get("verify_task", True)),
                )
            except Exception as exc:  # noqa: BLE001
                failed.append({"id": acc_id, "email": email, "error": f"{type(exc).__name__}: {exc}"})
                continue
            item = {"id": acc_id, "email": email, **{k: v for k, v in queued.items() if k != "future"}}
            if queued.get("accepted"):
                started.append(item)
            elif queued.get("busy"):
                busy.append(item)
            else:
                failed.append(item)
        return jsonify({
            "ok": True,
            "started": started,
            "started_count": len(started),
            "busy": busy,
            "busy_count": len(busy),
            "failed": failed,
            "failed_count": len(failed),
            "skipped": skipped,
            "skipped_count": len(skipped),
        }), 202

    def _codex_agent_auth_for_account(acc: dict) -> tuple[str, str]:
        """从 SQLite 返回账号已生成的 Codex Agent auth.json 文本与下载文件名。"""
        import json as _json

        email = str(acc.get("email") or "").strip()
        safe_email = "".join(ch if ch.isalnum() or ch in ("@", ".", "-", "_") else "_" for ch in (email or f"account-{acc.get('id')}"))
        filename = f"codex-agent-{safe_email}.json"
        token_text = str(acc.get("codex_agent_token") or "").strip()
        if token_text:
            try:
                payload = _json.loads(token_text)
                token_text = _json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            except Exception:  # noqa: BLE001
                token_text = token_text + ("\n" if not token_text.endswith("\n") else "")
            return token_text, filename

        stored = db.get_codex_agent_credential(int(acc.get("id") or 0))
        if stored:
            return stored

        raise RuntimeError("该账号还没有生成 Codex Agent Token")

    def _join_sub2_url(base: str, path: str) -> str:
        base = str(base or "").strip().rstrip("/")
        path = str(path or "").strip()
        if not base or not path:
            return ""
        parsed = urlparse(path)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return path
        return f"{base}/{path.lstrip('/')}"

    def _sub2_codex_session_import_url() -> str:
        from config import sub2api as sub2api_cfg
        api_base = str(getattr(sub2api_cfg, "SUB2API_API_BASE", "") or "").strip()
        if api_base:
            return _join_sub2_url(api_base, "/api/v1/admin/accounts/import/codex-session")
        # 兼容旧配置：之前 SUB2API_API_URL 是完整上传接口 URL。
        return str(getattr(sub2api_cfg, "SUB2API_API_URL", "") or "").strip()

    def _upload_account_codex_agent_to_sub2(acc: dict) -> dict:
        """把账号已生成的 Codex Agent auth.json 上传到 sub2api。"""
        import json as _json

        from config import sub2api as sub2api_cfg
        from core.codex_agent import upload_sub2api_account

        text, _filename = _codex_agent_auth_for_account(acc)
        try:
            auth_json = _json.loads(text)
        except Exception as exc:
            raise RuntimeError(f"Agent Token JSON 无效: {exc}") from exc

        api_url = _sub2_codex_session_import_url()
        api_token = str(getattr(sub2api_cfg, "SUB2API_API_KEY", "") or getattr(sub2api_cfg, "SUB2API_API_TOKEN", "") or "").strip()
        auth_header = str(getattr(sub2api_cfg, "SUB2API_API_AUTH_HEADER", "x-api-key") or "x-api-key").strip()
        auth_prefix = str(getattr(sub2api_cfg, "SUB2API_API_AUTH_PREFIX", "") or "").strip()
        payload_mode = "codex_session_import"
        proxy_key = str(getattr(sub2api_cfg, "SUB2API_PROXY_KEY", "") or "").strip() or None
        timeout = float(getattr(sub2api_cfg, "SUB2API_API_TIMEOUT", 20) or 20)

        result = upload_sub2api_account(
            auth_json,
            api_url,
            api_token=api_token,
            auth_header=auth_header,
            auth_prefix=auth_prefix,
            payload_mode=payload_mode,
            proxy_key=proxy_key,
            timeout=timeout,
        )
        try:
            db.update_account_codex_agent(int(acc.get("id")), {
                "ok": True,
                "status": "success",
                "message": "Agent Token 已上传 sub2api",
                "sub2api_url": result.get("url"),
                "sub2api_mode": result.get("payload_mode"),
                "sub2api_total": result.get("total"),
            })
        except Exception:
            logger.exception("Không thể cập nhật trạng thái tải lên sub2api của tài khoản: account_id=%s", acc.get("id"))
        return result

    @app.post("/api/accounts/<int:acc_id>/codex-agent/upload-sub2")
    def api_account_codex_agent_upload_sub2(acc_id: int):
        """单账号把已生成的 Codex Agent Token 上传到 sub2api。"""
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        try:
            result = _upload_account_codex_agent_to_sub2(acc)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400
        return jsonify({"ok": True, "account_id": acc_id, "email": acc.get("email"), "result": result})

    @app.post("/api/accounts/codex-agent/upload-sub2-bulk")
    def api_accounts_codex_agent_upload_sub2_bulk():
        """批量把已生成的 Codex Agent Token 上传到 sub2api。Body {account_ids:[...]}。"""
        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多提交 500 个账号"}), 400

        uploaded, failed, skipped = [], [], []
        seen = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except Exception:  # noqa: BLE001
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen:
                continue
            seen.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            email = acc.get("email")
            if (acc.get("codex_agent_status") or "") != "success" and not (acc.get("codex_agent_token") or acc.get("codex_agent_auth_path")):
                skipped.append({"id": acc_id, "email": email, "reason": "未生成 Agent Token"})
                continue
            try:
                result = _upload_account_codex_agent_to_sub2(acc)
                uploaded.append({"id": acc_id, "email": email, "url": result.get("url"), "status_code": result.get("status_code")})
            except Exception as exc:  # noqa: BLE001
                failed.append({"id": acc_id, "email": email, "error": f"{type(exc).__name__}: {exc}"})
        return jsonify({
            "ok": True,
            "uploaded": uploaded,
            "uploaded_count": len(uploaded),
            "failed": failed,
            "failed_count": len(failed),
            "skipped": skipped,
            "skipped_count": len(skipped),
        })

    @app.get("/api/accounts/<int:acc_id>/codex-agent/download")
    def api_account_codex_agent_download(acc_id: int):
        """下载单个账号的 Codex Agent auth.json。"""
        acc = db.get_account(acc_id)
        if not acc:
            return jsonify({"ok": False, "error": "账号不存在"}), 404
        try:
            content, filename = _codex_agent_auth_for_account(acc)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 404
        data = content.encode("utf-8")
        return Response(
            data,
            mimetype="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(len(data)),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/api/accounts/codex-agent/download-bulk")
    def api_accounts_codex_agent_download_bulk():
        """下载选中账号已生成的 Codex Agent Token，打包 ZIP。"""
        import io
        import json as _json
        import zipfile
        from datetime import datetime as _dt

        data = request.get_json(silent=True) or {}
        if not data and request.form:
            ids_text = (request.form.get("account_ids") or request.form.get("ids") or "").strip()
            try:
                ids = _json.loads(ids_text) if ids_text else []
            except Exception:  # noqa: BLE001
                ids = [x.strip() for x in ids_text.split(",") if x.strip()]
        else:
            ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 1000:
            return jsonify({"ok": False, "error": "单次最多下载 1000 个账号"}), 400

        added = []
        errors = []
        used_names = set()
        seen = set()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for raw in ids:
                try:
                    acc_id = int(raw)
                except Exception:  # noqa: BLE001
                    errors.append({"id": raw, "error": "ID 非法"})
                    continue
                if acc_id in seen:
                    continue
                seen.add(acc_id)
                acc = db.get_account(acc_id)
                if not acc:
                    errors.append({"id": acc_id, "error": "账号不存在"})
                    continue
                try:
                    content, filename = _codex_agent_auth_for_account(acc)
                    arcname = filename
                    if arcname in used_names:
                        stem, dot, ext = arcname.rpartition(".")
                        arcname = f"{stem or arcname}-{len(used_names)+1}{dot}{ext}" if dot else f"{arcname}-{len(used_names)+1}"
                    used_names.add(arcname)
                    zf.writestr(arcname, content)
                    added.append({"id": acc_id, "email": acc.get("email"), "filename": arcname})
                except Exception as exc:  # noqa: BLE001
                    errors.append({"id": acc_id, "email": acc.get("email"), "error": f"{type(exc).__name__}: {exc}"})
            manifest = {
                "exported_at": _dt.now(tz=timezone.utc).astimezone().replace(tzinfo=None).isoformat(timespec="seconds"),
                "source": "accounts-codex-agent",
                "count": len(added),
                "files": added,
                "errors": errors,
            }
            zf.writestr("manifest.json", _json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

        if not added:
            return jsonify({"ok": False, "error": "没有可下载的 Codex Agent Token", "errors": errors}), 404
        now = _dt.now(tz=timezone.utc).astimezone().replace(tzinfo=None)
        dl_name = f"accounts-codex-agent-{now.strftime('%Y%m%d-%H%M%S')}.zip"
        buf.seek(0)
        zip_bytes = buf.getvalue()
        return Response(
            zip_bytes,
            mimetype="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{dl_name}"',
                "Content-Length": str(len(zip_bytes)),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/api/accounts/download-cpa-bulk")
    def api_accounts_download_cpa_bulk():
        """
        从账号列表选中的账号直接到 CPA auth-files 下载 Codex CPA JSON，并打包为 ZIP。
        Body: {"account_ids": [1,2,...]} 或 {"ids": [...]}
        """
        import io
        import json as _json
        import zipfile
        from datetime import datetime as _dt

        from core.codex_oauth import (
            download_cpa_codex_auth_text,
            list_cpa_codex_auth_files,
        )

        data = request.get_json(silent=True) or {}
        if not data and request.form:
            ids_text = (request.form.get("account_ids") or request.form.get("ids") or "").strip()
            try:
                ids = _json.loads(ids_text) if ids_text else []
            except Exception:  # noqa: BLE001
                ids = [x.strip() for x in ids_text.split(",") if x.strip()]
        else:
            ids = data.get("account_ids") or data.get("ids") or []
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        if len(ids) > 1000:
            return jsonify({"ok": False, "error": "单次最多下载 1000 个账号"}), 400

        try:
            cpa_files = list_cpa_codex_auth_files()
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"读取 CPA auth-files 失败: {type(exc).__name__}: {exc}"}), 502

        def _match_cpa_file(email: str, local_filename: str = "") -> dict | None:
            """在已缓存的 CPA 文件列表中匹配，避免每个账号都重新请求 auth-files。"""
            email_l = str(email or "").strip().lower()
            local_name_l = str(local_filename or "").strip().lower()
            local_stem_l = local_name_l.removesuffix(".json")

            def score(item: dict) -> int:
                name_l = str(item.get("name") or "").lower()
                item_email_l = str(item.get("email") or "").lower()
                s = 0
                if local_name_l and name_l == local_name_l:
                    s = max(s, 100)
                if local_stem_l and name_l.startswith(local_stem_l):
                    s = max(s, 80)
                if email_l and item_email_l == email_l:
                    s = max(s, 70)
                if email_l and email_l in name_l:
                    s = max(s, 60)
                if local_stem_l.endswith("-cpa-callback"):
                    base = local_stem_l[:-len("-cpa-callback")]
                    if base and name_l.startswith(base + "-"):
                        s = max(s, 75)
                return s

            ranked = sorted(((score(item), item) for item in cpa_files), key=lambda x: x[0], reverse=True)
            return ranked[0][1] if ranked and ranked[0][0] > 0 else None

        # 建立 email -> 本地 codex 文件名索引；有本地文件名时传给 CPA 匹配逻辑可提升命中率。
        local_by_email: dict[str, str] = {}
        try:
            for item in db.list_codex_accounts():
                email_key = str(item.get("email") or "").strip().lower()
                fname = str(item.get("filename") or "").strip()
                if email_key and fname and email_key not in local_by_email:
                    local_by_email[email_key] = fname
        except Exception:  # noqa: BLE001
            local_by_email = {}

        errors = []
        added = []
        used_names = set()
        seen_ids = set()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for raw_id in ids:
                try:
                    acc_id = int(raw_id)
                except (TypeError, ValueError):
                    errors.append({"id": raw_id, "error": "ID 非法"})
                    continue
                if acc_id in seen_ids:
                    continue
                seen_ids.add(acc_id)

                acc = db.get_account(acc_id)
                if not acc:
                    errors.append({"id": acc_id, "error": "账号不存在"})
                    continue
                email = str(acc.get("email") or "").strip()
                if not email:
                    errors.append({"id": acc_id, "error": "账号缺少 email"})
                    continue

                local_filename = local_by_email.get(email.lower(), "")
                try:
                    meta = _match_cpa_file(email=email, local_filename=local_filename)
                    cpa_name_hint = str((meta or {}).get("name") or "").strip()
                    if not cpa_name_hint:
                        raise RuntimeError(f"[Codex][CPA] 未在 CPA auth-files 中找到匹配的 Codex 凭证: {email}")
                    cpa_text, cpa_name, meta = download_cpa_codex_auth_text(
                        cpa_name=cpa_name_hint,
                    )
                    arcname = cpa_name
                    if arcname in used_names:
                        stem, dot, ext = arcname.rpartition(".")
                        arcname = f"{stem or arcname}-{len(used_names)+1}{dot}{ext}" if dot else f"{arcname}-{len(used_names)+1}"
                    used_names.add(arcname)
                    zf.writestr(arcname, cpa_text)
                    added.append({
                        "id": acc_id,
                        "email": email,
                        "local_filename": local_filename,
                        "cpa_filename": cpa_name,
                        "cpa_meta": meta,
                    })
                    if local_filename:
                        try:
                            db.mark_codex_exported(local_filename)
                        except Exception:  # noqa: BLE001, S110
                            pass
                except Exception as exc:  # noqa: BLE001
                    errors.append({"id": acc_id, "email": email, "error": f"{type(exc).__name__}: {exc}"})

            manifest = {
                "exported_at": _dt.now(tz=timezone.utc).astimezone().replace(tzinfo=None).isoformat(timespec="seconds"),
                "source": "accounts-cpa",
                "count": len(added),
                "files": added,
                "errors": errors,
            }
            zf.writestr("manifest.json", _json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

        if not added:
            return jsonify({"ok": False, "error": "没有成功从 CPA 下载任何凭证", "errors": errors}), 502
        now = _dt.now(tz=timezone.utc).astimezone().replace(tzinfo=None)
        dl_name = f"accounts-cpa-bulk-{now.strftime('%Y%m%d-%H%M%S')}.zip"
        buf.seek(0)
        zip_bytes = buf.getvalue()
        if isinstance(data, dict) and data.get("prepare"):
            download_id = _put_prepared_download(zip_bytes, dl_name, "application/zip")
            return jsonify({
                "ok": True,
                "prepared": True,
                "download_id": download_id,
                "download_url": f"/api/downloads/{download_id}",
                "filename": dl_name,
                "added_count": len(added),
                "error_count": len(errors),
            })
        return Response(
            zip_bytes,
            mimetype="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{dl_name}"',
                "Content-Length": str(len(zip_bytes)),
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "X-Content-Type-Options": "nosniff",
                "X-Download-Options": "noopen",
            },
        )

    # ----------------------------------------------------------
    # 邮箱池
    # ----------------------------------------------------------
    @app.get("/api/outlook")
    def api_outlook():
        status = request.args.get("status") or None
        limit = request.args.get("limit", default=500, type=int)
        source = _pool_source_arg()
        q = str(request.args.get("q", default="") or "").strip()
        paged = str(request.args.get("paged", default="") or "").lower() in {"1", "true", "yes"}
        page_arg = request.args.get("page", default=None, type=int)
        page_size_arg = request.args.get("page_size", default=None, type=int)
        # Gmail API URL remains a legacy JSON-backed pool; the all-source view
        # merges it with the SQLite-backed pools until that store is migrated.
        if source in ("all", "gmail_api_url", "automated_email_api", "otpmail", "bamboommo"):
            fetch_limit = 1_000_000 if (paged or q) else limit
            if source == "all":
                rows = []
                rows += _with_pool_source(db.list_outlook_pool(status=status, limit=fetch_limit), "outlook")
                rows += _with_pool_source(db.list_generic_api_email_pool(status=status, limit=fetch_limit), "generic_api")
                rows += _with_pool_source(db.list_imap_email_pool(status=status, limit=fetch_limit), "imap")
                rows += _with_pool_source(db.list_gmail_api_url_email_pool(status=status, limit=fetch_limit), "gmail_api_url")
                from core.automated_email_api_client import (
                    list_accounts as list_automated_email_accounts,
                )
                rows += list_automated_email_accounts(status=status, limit=fetch_limit)
                from core.otpgmail_client import list_accounts as list_otpmail_accounts

                rows += list_otpmail_accounts(status=status, limit=fetch_limit)
                from core.bamboommo_client import (
                    list_accounts as list_bamboommo_accounts,
                )

                rows += list_bamboommo_accounts(status=status, limit=fetch_limit)
                rows += _with_pool_source(db.list_domain_email_pool(status=status, limit=fetch_limit), "cloudflare_domain")
                rows = sorted(rows, key=lambda x: str(x.get("created_at") or x.get("imported_at") or x.get("used_at") or ""), reverse=True)
            elif source == "gmail_api_url":
                rows = _with_pool_source(db.list_gmail_api_url_email_pool(status=status, limit=fetch_limit), "gmail_api_url")
            elif source == "automated_email_api":
                from core.automated_email_api_client import (
                    list_accounts as list_automated_email_accounts,
                )
                rows = list_automated_email_accounts(status=status, limit=fetch_limit)
            else:
                if source == "bamboommo":
                    from core.bamboommo_client import (
                        list_accounts as list_bamboommo_accounts,
                    )

                    rows = list_bamboommo_accounts(status=status, limit=fetch_limit)
                else:
                    from core.otpgmail_client import (
                        list_accounts as list_otpmail_accounts,
                    )

                    rows = list_otpmail_accounts(status=status, limit=fetch_limit)
            if q:
                rows = [r for r in rows if _matches_query(r, q)]
            if paged or page_arg is not None or page_size_arg is not None:
                return jsonify(_paginate_items(rows, page=page_arg or 1, page_size=page_size_arg or limit or 50))
            return jsonify(rows[:max(1, int(limit or 1))])
        if paged or page_arg is not None or page_size_arg is not None:
            page = max(1, int(page_arg or 1))
            page_size = max(1, min(500, int(page_size_arg or limit or 50)))
            offset = (page - 1) * page_size
            result = db.list_email_pool_page(
                source=source, status=status, q=q, limit=page_size, offset=offset
            )
            result.update({"ok": True, "page": page, "page_size": page_size})
            return jsonify(result)
        # 兼容旧接口仍返回数组，但查询本身也只从 SQLite 读取 limit 条。
        result = db.list_email_pool_page(
            source=source, status=status, q=q, limit=max(1, int(limit or 1)), offset=0
        )
        return jsonify(result["items"])

    @app.post("/api/outlook/import")
    def api_outlook_import():
        """
        粘贴文本导入邮箱素材。
        Outlook：email----password----clientId----refreshToken
        通用 API：email----code_url
        Gmail API URL：email----code_url
        分隔符兼容 ---- 与 ====。
        """
        data = request.get_json(silent=True) or {}
        source = (data.get("source") or data.get("type") or "").strip()
        if source not in ("outlook", "generic_api", "imap", "gmail_api_url", "credentials"):
            return jsonify({"ok": False, "error": "导入时请选择具体类型：Outlook、通用 API、通用 IMAP、Gmail API URL 或 Codex 凭据"}), 400
        text = data.get("text") or ""
        as_registered = bool(data.get("as_registered", False))
        imap_server = str(data.get("imap_server") or "").strip()
        try:
            imap_port = int(data.get("imap_port") or 993)
        except (TypeError, ValueError):
            imap_port = 0
        imap_ssl_raw = data.get("imap_ssl", True)
        imap_ssl = imap_ssl_raw if isinstance(imap_ssl_raw, bool) else str(imap_ssl_raw).strip().lower() not in {"0", "false", "no", "off"}
        if source == "imap" and (not imap_server or not (1 <= imap_port <= 65535)):
            return jsonify({"ok": False, "error": "通用 IMAP 导入必须填写有效的服务器和端口"}), 400
        if source == "credentials":
            from core.codex_account_import import parse_credential_lines

            records = parse_credential_lines(text)
        else:
            records = []
            for line in text.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if source == "imap":
                    if "----" in line:
                        parts = line.split("----", 1)
                    elif "====" in line:
                        parts = line.split("====", 1)
                    elif ":" in line:
                        parts = line.split(":", 1)
                    else:
                        continue
                else:
                    parts = line.split("----") if "----" in line else line.split("====")
                parts = [p.strip() for p in parts]
                if source in ("generic_api", "gmail_api_url"):
                    if len(parts) < 2:
                        continue
                    records.append({
                        "email": parts[0],
                        "code_url": parts[1],
                    })
                    continue
                if source == "imap":
                    if len(parts) < 2 or not parts[0] or not parts[1]:
                        continue
                    records.append({
                        "email": parts[0], "imap_password": parts[1],
                        "imap_server": imap_server, "imap_port": imap_port,
                        "imap_ssl": imap_ssl, "imap_username": "",
                    })
                    continue
                if len(parts) < 4:
                    continue
                records.append({
                    "email": parts[0],
                    "password": parts[1],
                    "client_id": parts[2],
                    "refresh_token": parts[3],
                    "access_token": parts[4] if len(parts) > 4 else "",
                    "totp_secret": parts[5] if len(parts) > 5 else "",
                })
        if not records:
            if source == "credentials":
                need = "USER | PASS | 2FA"
                delimiter = "| 分隔"
            else:
                need = ("2 段：邮箱----取码地址" if source in ("generic_api", "gmail_api_url") else
                        "邮箱----IMAP密码 或 邮箱:IMAP密码" if source == "imap" else
                        "4 段：email----password----clientId----refreshToken")
                delimiter = "---- 或 ==== 分隔"
            return jsonify({"ok": False, "error": f"未解析到有效邮箱行（需 {need}，{delimiter}）"}), 400
        updated = 0
        if source == "credentials":
            inserted, updated, skipped = db.import_codex_credential_accounts(records)
            as_registered = True
        elif as_registered:
            inserted, skipped = db.import_registered_email_accounts(records, source=source)
        elif source == "generic_api":
            inserted, skipped = db.import_generic_api_emails(records)
        elif source == "imap":
            inserted, skipped = db.import_imap_emails(records)
        elif source == "gmail_api_url":
            inserted, skipped = db.import_gmail_api_url_emails(records)
        else:
            inserted, skipped = db.import_outlook_accounts(records)
        return jsonify({
            "ok": True,
            "inserted": inserted,
            "skipped": skipped,
            "updated": updated,
            "parsed": len(records),
            "as_registered": as_registered,
        })

    @app.post("/api/outlook/status")
    def api_outlook_status():
        """手动改邮箱状态：body {email, status, note?, source?}。status ∈ available/used/failed/disabled。"""
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip()
        status = (data.get("status") or "").strip()
        if not email or status not in ("available", "used", "failed", "disabled"):
            return jsonify({"ok": False, "error": "email 或 status 非法"}), 400
        source = (data.get("source") or _pool_source_arg()).strip()
        if source == "all":
            source = "outlook"
        if source == "generic_api":
            db.release_generic_api_email(email, status=status, note=data.get("note"))
        elif source == "imap":
            db.release_imap_email(email, status=status, note=data.get("note"))
        elif source == "gmail_api_url":
            db.release_gmail_api_url_email(email, status=status, note=data.get("note"))
        elif source == "automated_email_api":
            from core.automated_email_api_client import release_account
            release_account(email, status=status, note=data.get("note"))
        elif source == "otpmail":
            from core.otpgmail_client import release_account
            release_account(email, status=status, note=data.get("note"))
        elif source == "bamboommo":
            from core.bamboommo_client import release_account
            release_account(email, status=status, note=data.get("note"))
        elif source == "cloudflare_domain":
            db.release_domain_email(email, status=status, note=data.get("note"))
        else:
            db.release_outlook(email, status=status, note=data.get("note"))
        return jsonify({"ok": True})

    @app.post("/api/outlook/gmail-aliases/reset")
    def api_gmail_api_url_aliases_reset():
        """Reset unused aliases for one Gmail API URL source."""
        data = request.get_json(silent=True) or {}
        email = str(data.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        try:
            result = db.reset_gmail_api_url_aliases(email)
        except GmailApiUrlBatchConflict as exc:
            return jsonify({"ok": False, "error": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        return jsonify({"ok": True, **result})

    @app.post("/api/outlook/status-bulk")
    def api_outlook_status_bulk():
        """批量修改邮箱状态。Body {items:[{email,source}], status, note?}。"""
        data = request.get_json(silent=True) or {}
        items = data.get("items") or data.get("emails") or []
        status = (data.get("status") or "").strip()
        note = data.get("note")
        default_source = (data.get("source") or _pool_source_arg()).strip()
        if status not in ("available", "used", "failed", "disabled"):
            return jsonify({"ok": False, "error": "status 非法"}), 400
        if not isinstance(items, list) or not items:
            return jsonify({"ok": False, "error": "items/emails 必须是非空数组"}), 400
        if len(items) > 5000:
            return jsonify({"ok": False, "error": "单次最多操作 5000 个邮箱"}), 400

        updated = []
        skipped = []
        seen = set()
        for raw_item in items:
            if isinstance(raw_item, dict):
                email = (str(raw_item.get("email") or "")).strip()
                item_source = (raw_item.get("source") or default_source or "outlook").strip()
            else:
                email = (str(raw_item or "")).strip()
                item_source = default_source
            if item_source == "all":
                item_source = "outlook"
            key = f"{item_source}:{email.lower()}"
            if not email:
                skipped.append({"email": raw_item, "reason": "邮箱为空"})
                continue
            if key in seen:
                continue
            seen.add(key)
            try:
                if item_source == "generic_api":
                    db.release_generic_api_email(email, status=status, note=note)
                elif item_source == "imap":
                    db.release_imap_email(email, status=status, note=note)
                elif item_source == "gmail_api_url":
                    db.release_gmail_api_url_email(email, status=status, note=note)
                elif item_source == "automated_email_api":
                    from core.automated_email_api_client import release_account
                    release_account(email, status=status, note=note)
                elif item_source == "otpmail":
                    from core.otpgmail_client import release_account
                    release_account(email, status=status, note=note)
                elif item_source == "bamboommo":
                    from core.bamboommo_client import release_account
                    release_account(email, status=status, note=note)
                elif item_source == "cloudflare_domain":
                    db.release_domain_email(email, status=status, note=note)
                else:
                    db.release_outlook(email, status=status, note=note)
                updated.append({"email": email, "source": item_source, "status": status})
            except Exception as exc:  # noqa: BLE001
                skipped.append({"email": email, "source": item_source, "reason": f"{type(exc).__name__}: {exc}"})
        return jsonify({
            "ok": True,
            "updated": updated,
            "updated_count": len(updated),
            "skipped": skipped,
        })

    @app.post("/api/outlook/delete")
    def api_outlook_delete():
        """从邮箱池彻底删除一个邮箱：body {email}。"""
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        source = (data.get("source") or _pool_source_arg()).strip()
        if source == "gmail_api_url":
            deleted = db.delete_gmail_api_url_email(email)
        elif source == "automated_email_api":
            from core.automated_email_api_client import delete_account

            deleted = delete_account(email)
        elif source == "otpmail":
            from core.otpgmail_client import delete_account

            deleted = delete_account(email)
        elif source == "bamboommo":
            from core.bamboommo_client import delete_account

            deleted = delete_account(email)
        else:
            deleted = db.delete_email_pool(email, source=source)
        return jsonify({"ok": True, "deleted": deleted})

    @app.post("/api/outlook/delete-bulk")
    def api_outlook_delete_bulk():
        """从邮箱池批量彻底删除邮箱：body {emails: [...]}。"""
        data = request.get_json(silent=True) or {}
        source = _pool_source_arg()
        emails = data.get("items") or data.get("emails") or []
        if not isinstance(emails, list) or not emails:
            return jsonify({"ok": False, "error": "emails/items 必须是非空数组"}), 400
        if len(emails) > 5000:
            return jsonify({"ok": False, "error": "单次最多删除 5000 个邮箱"}), 400

        deleted: list[str] = []
        skipped: list[dict] = []
        seen: set[str] = set()
        for raw_item in emails:
            if isinstance(raw_item, dict):
                email = (str(raw_item.get("email") or "")).strip()
                item_source = (raw_item.get("source") or source or "outlook").strip()
            else:
                email = (str(raw_item or "")).strip()
                item_source = source
            key = f"{item_source}:{email.lower()}"
            if not email:
                skipped.append({"email": raw_item, "reason": "邮箱为空"})
                continue
            if key in seen:
                continue
            seen.add(key)
            if item_source == "gmail_api_url":
                deleted_ok = db.delete_gmail_api_url_email(email)
            elif item_source == "automated_email_api":
                from core.automated_email_api_client import delete_account

                deleted_ok = delete_account(email)
            elif item_source == "otpmail":
                from core.otpgmail_client import delete_account

                deleted_ok = delete_account(email)
            elif item_source == "bamboommo":
                from core.bamboommo_client import delete_account

                deleted_ok = delete_account(email)
            else:
                deleted_ok = db.delete_email_pool(email, source=item_source)
            if deleted_ok:
                deleted.append({"email": email, "source": item_source})
            else:
                skipped.append({"email": email, "reason": "邮箱不存在"})

        return jsonify({
            "ok": True,
            "deleted": deleted,
            "deleted_count": len(deleted),
            "skipped": skipped,
        })

    # ----------------------------------------------------------
    # 域名邮箱池（Cloudflare 域名邮箱模式）
    # ----------------------------------------------------------
    @app.get("/api/domain-pool")
    def api_domain_pool():
        status = request.args.get("status") or None
        limit = request.args.get("limit", default=500, type=int)
        return jsonify(db.list_domain_email_pool(status=status, limit=limit))

    @app.post("/api/domain-pool/status")
    def api_domain_pool_status():
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip()
        status = (data.get("status") or "").strip()
        if not email or status not in ("available", "used", "failed"):
            return jsonify({"ok": False, "error": "email 或 status 非法"}), 400
        db.release_domain_email(email, status=status, note=data.get("note"))
        return jsonify({"ok": True})

    @app.post("/api/domain-pool/delete")
    def api_domain_pool_delete():
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        deleted = db.delete_domain_email(email)
        return jsonify({"ok": True, "deleted": deleted})

    # ----------------------------------------------------------
    # Codex 授权账号（CPA 兼容凭证）
    # ----------------------------------------------------------
    @app.get("/api/codex")
    def api_codex_list():
        q = str(request.args.get("q", default="") or "").strip()
        archived = str(request.args.get("archived", default="0") or "0").lower()
        date_from = str(request.args.get("date_from", default="") or "").strip() or None
        date_to = str(request.args.get("date_to", default="") or "").strip() or None
        limit = request.args.get("limit", default=500, type=int)
        paged = str(request.args.get("paged", default="") or "").lower() in {"1", "true", "yes"}
        page_arg = request.args.get("page", default=None, type=int)
        page_size_arg = request.args.get("page_size", default=None, type=int)
        if paged or page_arg is not None or page_size_arg is not None:
            page = max(1, int(page_arg or 1))
            page_size = max(1, min(500, int(page_size_arg or limit or 50)))
            result = db.list_codex_accounts_page(
                archived=archived,
                date_from=date_from,
                date_to=date_to,
                q=q,
                limit=page_size,
                offset=(page - 1) * page_size,
            )
            result.update({"ok": True, "page": page, "page_size": page_size})
            result["accounts"] = result.pop("items")
            result["summary"] = db.codex_accounts_summary()
            return jsonify(result)
        result = db.list_codex_accounts_page(
            archived=archived,
            date_from=date_from,
            date_to=date_to,
            q=q,
            limit=max(1, int(limit or 1)),
            offset=0,
        )
        return jsonify({
            "summary": db.codex_accounts_summary(),
            "accounts": result["items"],
        })

    @app.post("/api/codex/archive")
    def api_codex_archive():
        """归档/取消归档一条 Codex 授权凭证。Body {filename, archived}。"""
        data = request.get_json(silent=True) or {}
        filename = str(data.get("filename") or "").strip()
        archived = bool(data.get("archived", True))
        if not filename:
            return jsonify({"ok": False, "error": "filename 必填"}), 400
        try:
            rec = db.archive_codex(filename=filename, archived=archived)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        if rec is None:
            return jsonify({"ok": False, "error": f"凭证不存在: {filename}"}), 404
        return jsonify({"ok": True, "filename": filename, "archived": archived, "record": rec})

    @app.post("/api/codex/archive-bulk")
    def api_codex_archive_bulk():
        """批量归档/取消归档 Codex 授权凭证。Body {filenames:[...], archived}。"""
        data = request.get_json(silent=True) or {}
        filenames = data.get("filenames") or []
        archived = bool(data.get("archived", True))
        if not isinstance(filenames, list) or not filenames:
            return jsonify({"ok": False, "error": "filenames 必须是非空数组"}), 400
        if len(filenames) > 1000:
            return jsonify({"ok": False, "error": "单次最多 1000 个"}), 400
        updated = []
        skipped = []
        seen = set()
        for fname in filenames:
            if not isinstance(fname, str) or not fname:
                skipped.append({"filename": str(fname), "reason": "非法文件名"})
                continue
            if fname in seen:
                continue
            seen.add(fname)
            try:
                rec = db.archive_codex(filename=fname, archived=archived)
            except ValueError as exc:
                skipped.append({"filename": fname, "reason": str(exc)})
                continue
            if rec is None:
                skipped.append({"filename": fname, "reason": "凭证不存在"})
            else:
                updated.append({"filename": fname, "archived": archived})
        return jsonify({"ok": True, "updated": updated, "updated_count": len(updated), "archived": archived, "skipped": skipped})

    @app.get("/api/codex/download/<path:filename>")
    def api_codex_download(filename: str):
        """
        下载一个 CPA 兼容的 codex-*.json 文件，下载即标记为已导出（计数+1）。
        前端通过浏览器原生下载触发（a 标签 / window.location）。
        """
        try:
            content, fname = db.read_codex_credential(filename)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        db.mark_codex_exported(fname)
        return Response(
            content,
            mimetype="application/json",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    @app.get("/api/codex/download-from-cpa/<path:filename>")
    def api_codex_download_from_cpa(filename: str):
        """按本地 codex 文件/回执匹配 CPA auth-files，并从 CPA 下载实际 Codex JSON。"""
        try:
            content, fname = db.read_codex_credential(filename)
            import json as _json
            try:
                local = _json.loads(content)
            except Exception:  # noqa: BLE001
                local = {}
            email = str(local.get("email") or "").strip()
            from core.codex_oauth import download_cpa_codex_auth_text
            cpa_text, cpa_name, _meta = download_cpa_codex_auth_text(email=email, local_filename=fname)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 502
        db.mark_codex_exported(fname)
        return Response(
            cpa_text,
            mimetype="application/json",
            headers={"Content-Disposition": f'attachment; filename="{cpa_name}"'},
        )

    @app.post("/api/codex/download-bulk-from-cpa")
    def api_codex_download_bulk_from_cpa():
        """
        批量从 CPA 下载选中的 Codex 凭证，打包成 zip；zip 内每个文件都是 CPA 原始 JSON。
        Body: {"filenames": ["codex-xxx-cpa-callback.json", ...]}
        """
        import io
        import json as _json
        import zipfile
        from datetime import datetime as _dt

        from core.codex_oauth import download_cpa_codex_auth_text

        data = request.get_json(silent=True) or {}
        filenames = data.get("filenames") or []
        if not isinstance(filenames, list) or not filenames:
            return jsonify({"ok": False, "error": "filenames 必须是非空数组"}), 400
        if len(filenames) > 1000:
            return jsonify({"ok": False, "error": "单次最多 1000 个"}), 400

        errors = []
        added = []
        used_names = set()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fname in filenames:
                if not isinstance(fname, str):
                    errors.append({"filename": str(fname), "error": "非字符串"})
                    continue
                try:
                    content, real_fname = db.read_codex_credential(fname)
                    try:
                        local = _json.loads(content)
                    except Exception:  # noqa: BLE001
                        local = {}
                    email = str(local.get("email") or "").strip()
                    cpa_text, cpa_name, _meta = download_cpa_codex_auth_text(email=email, local_filename=real_fname)
                    arcname = cpa_name
                    if arcname in used_names:
                        stem, dot, ext = arcname.rpartition(".")
                        arcname = f"{stem or arcname}-{len(used_names)+1}{dot}{ext}" if dot else f"{arcname}-{len(used_names)+1}"
                    used_names.add(arcname)
                    zf.writestr(arcname, cpa_text)
                    added.append({"local_filename": real_fname, "cpa_filename": cpa_name})
                    db.mark_codex_exported(real_fname)
                except Exception as exc:  # noqa: BLE001
                    errors.append({"filename": fname, "error": f"{type(exc).__name__}: {exc}"})
            manifest = {
                "exported_at": _dt.now(tz=timezone.utc).astimezone().replace(tzinfo=None).isoformat(timespec="seconds"),
                "source": "cpa",
                "count": len(added),
                "files": added,
                "errors": errors,
            }
            zf.writestr("manifest.json", _json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

        if not added:
            return jsonify({"ok": False, "error": "没有成功从 CPA 下载任何凭证", "errors": errors}), 502
        now = _dt.now(tz=timezone.utc).astimezone().replace(tzinfo=None)
        dl_name = f"codex-cpa-bulk-{now.strftime('%Y%m%d-%H%M%S')}.zip"
        buf.seek(0)
        return Response(
            buf.getvalue(),
            mimetype="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{dl_name}"'},
        )

    @app.post("/api/codex/download-bulk")
    def api_codex_download_bulk():
        """
        批量下载选中的本地 Codex 凭证。

        Body: {"filenames": ["codex-xxx.json", ...]}
        响应：一个 ZIP，恰好包含聚合 JSON 和账号 ``邮箱 | 密码 | 2FA`` TXT。
        可读取的本地 JSON 保持原有导出范围；缺少完整账号资料时仅跳过 TXT
        对应行并在聚合 JSON 中记录，已写入 JSON 的凭证会标记为已导出并归档。
        """
        import io
        import json as _json
        import zipfile
        from datetime import datetime as _dt

        data = request.get_json(silent=True) or {}
        filenames = data.get("filenames") or []
        if not isinstance(filenames, list) or not filenames:
            return jsonify({"ok": False, "error": "filenames 必须是非空数组"}), 400
        if len(filenames) > 1000:
            return jsonify({"ok": False, "error": "单次最多 1000 个"}), 400

        bundle = []
        account_lines = []
        errors = []
        account_line_errors = []
        seen_filenames = set()
        duplicate_count = 0
        for fname in filenames:
            if not isinstance(fname, str):
                errors.append({"filename": str(fname), "error": "非字符串"})
                continue
            if fname in seen_filenames:
                duplicate_count += 1
                continue
            seen_filenames.add(fname)
            try:
                content, real_fname = db.read_codex_credential(fname)
                parsed = _json.loads(content)
                if not isinstance(parsed, dict):
                    raise TypeError("Codex 凭证内容不是对象")
                bundle.append({"filename": real_fname, "data": parsed})
                try:
                    email = str(parsed.get("email") or "").strip()
                    account = db.get_account_by_email(email) if email else None
                    if not account:
                        raise ValueError("未找到对应账号，无法导出用户名 | 密码 | 2FA")
                    account_line = db.account_line(account, "modern")
                    parts = [part.strip() for part in account_line.split("|", 2)]
                    if len(parts) != 3 or not all(parts):
                        raise ValueError("对应账号缺少用户名、密码或 2FA，无法导出")
                    account_lines.append(account_line)
                except Exception as exc:  # noqa: BLE001
                    account_line_errors.append({
                        "filename": real_fname,
                        "email": str(parsed.get("email") or "").strip(),
                        "error": f"{type(exc).__name__}: {exc}",
                    })
            except Exception as exc:  # noqa: BLE001
                errors.append({"filename": fname, "error": f"{type(exc).__name__}: {exc}"})

        if not bundle:
            return jsonify({"ok": False, "error": "没有可读取的本地 Codex 凭证", "errors": errors}), 404

        now = _dt.now(tz=timezone.utc).astimezone().replace(tzinfo=None)
        result = {
            "exported_at": now.isoformat(timespec="seconds"),
            "count": len(bundle),
            "credentials": bundle,
        }
        if errors:
            result["errors"] = errors
        if account_line_errors:
            result["account_line_errors"] = account_line_errors

        timestamp = now.strftime("%Y%m%d-%H%M%S")
        json_name = f"codex-bulk-{timestamp}.json"
        accounts_name = f"accounts-{timestamp}.txt"
        buf = io.BytesIO()
        try:
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(json_name, _json.dumps(result, ensure_ascii=False, indent=2) + "\n")
                account_text = "\n".join(account_lines)
                zf.writestr(accounts_name, account_text + ("\n" if account_text else ""))
        except Exception as exc:
            logger.exception("[Codex] Không thể tạo tệp ZIP xuất cục bộ")
            return jsonify({"ok": False, "error": f"构建导出 ZIP 失败: {type(exc).__name__}: {exc}"}), 500

        try:
            db.mark_codex_exported_and_archived(
                [item["filename"] for item in bundle],
                expected_payloads={item["filename"]: item["data"] for item in bundle},
            )
        except ValueError as exc:
            logger.warning("[Codex] Xung đột trạng thái xuất cục bộ: %s", exc)
            return jsonify({"ok": False, "error": str(exc)}), 409
        except Exception as exc:
            logger.exception("[Codex] Không thể cập nhật trạng thái lưu trữ bản xuất cục bộ")
            return jsonify({"ok": False, "error": f"更新导出归档状态失败: {type(exc).__name__}: {exc}"}), 500

        dl_name = f"codex-local-bulk-{timestamp}.zip"
        zip_bytes = buf.getvalue()
        return Response(
            zip_bytes,
            mimetype="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{dl_name}"',
                "Content-Length": str(len(zip_bytes)),
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "X-Content-Type-Options": "nosniff",
                "X-Download-Options": "noopen",
                "X-Codex-Exported-Count": str(len(bundle)),
                "X-Codex-Skipped-Count": str(len(errors) + duplicate_count),
                "X-Codex-Account-Line-Skipped-Count": str(len(account_line_errors)),
            },
        )

    @app.post("/api/codex/download-bulk-sub2api")
    def api_codex_download_bulk_sub2api():
        """
        把选中的本地 Codex 凭证转成 sub2api DataPayload（“导入数据”弹窗格式）并打包 ZIP。
        Body: {"filenames": ["codex-xxx.json", ...]}
        ZIP 内：sub2api-data.json（{type,version,exported_at,proxies,accounts}，
        直接导入 Sub2API 的 导入数据 弹窗）+ manifest.json。
        """
        import io
        import json as _json
        import zipfile
        from datetime import datetime as _dt

        from core.codex_oauth import to_sub2api_data_account

        data = request.get_json(silent=True) or {}
        filenames = data.get("filenames") or []
        if not isinstance(filenames, list) or not filenames:
            return jsonify({"ok": False, "error": "filenames 必须是非空数组"}), 400
        if len(filenames) > 1000:
            return jsonify({"ok": False, "error": "单次最多 1000 个"}), 400

        converted = []
        added = []
        errors = []
        duplicate_count = 0
        seen_filenames = set()
        for fname in filenames:
            if not isinstance(fname, str):
                errors.append({"filename": str(fname), "error": "非字符串"})
                continue
            if fname in seen_filenames:
                duplicate_count += 1
                continue
            seen_filenames.add(fname)
            try:
                content, real_fname = db.read_codex_credential(fname)
                parsed = _json.loads(content)
                if not isinstance(parsed, dict):
                    raise TypeError("Codex 凭证内容不是对象")
                converted.append(to_sub2api_data_account(parsed))
                added.append({"filename": real_fname})
                db.mark_codex_exported(real_fname)
            except Exception as exc:  # noqa: BLE001
                errors.append({"filename": fname, "error": f"{type(exc).__name__}: {exc}"})

        if not converted:
            return jsonify({"ok": False, "error": "没有可转换的 Codex 凭证", "errors": errors}), 404
        now = _dt.now(tz=timezone.utc)
        payload = {
            "type": "sub2api-data",
            "version": 1,
            "exported_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "proxies": [],
            "accounts": converted,
        }
        manifest = {
            "exported_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "sub2api",
            "count": len(converted),
            "files": added,
            "errors": errors,
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "sub2api-data.json",
                _json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            )
            zf.writestr("manifest.json", _json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        dl_name = f"codex-sub2api-bulk-{now.strftime('%Y%m%d-%H%M%S')}.zip"
        zip_bytes = buf.getvalue()
        return Response(
            zip_bytes,
            mimetype="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{dl_name}"',
                "Content-Length": str(len(zip_bytes)),
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
                "X-Content-Type-Options": "nosniff",
                "X-Download-Options": "noopen",
                "X-Codex-Exported-Count": str(len(converted)),
                "X-Codex-Skipped-Count": str(len(errors) + duplicate_count),
            },
        )

    @app.post("/api/codex/reset-export")
    def api_codex_reset_export():
        """清掉某个 codex 凭证的导出状态（重新标为未导出）。body {filename}。"""
        data = request.get_json(silent=True) or {}
        fname = (data.get("filename") or "").strip()
        if not fname:
            return jsonify({"ok": False, "error": "filename 为空"}), 400
        try:
            db.reset_codex_exported(fname)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True})

    @app.post("/api/codex/delete")
    def api_codex_delete():
        """删除一个 codex 凭证文件。body {filename}。"""
        data = request.get_json(silent=True) or {}
        fname = (data.get("filename") or "").strip()
        if not fname:
            return jsonify({"ok": False, "error": "filename 为空"}), 400
        try:
            deleted = db.delete_codex_credential(fname)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": str(exc)}), 400
        if not deleted:
            return jsonify({"ok": False, "error": "凭证文件不存在"}), 404
        return jsonify({"ok": True, "deleted": fname})

    @app.post("/api/codex/delete-bulk")
    def api_codex_delete_bulk():
        """批量删除 codex 凭证文件。body {filenames:[...]}。"""
        data = request.get_json(silent=True) or {}
        filenames = data.get("filenames") or []
        if not isinstance(filenames, list) or not filenames:
            return jsonify({"ok": False, "error": "filenames 必须是非空数组"}), 400
        if len(filenames) > 1000:
            return jsonify({"ok": False, "error": "单次最多删除 1000 个"}), 400
        deleted = []
        skipped = []
        seen = set()
        for fname in filenames:
            fname = str(fname or "").strip()
            if not fname or fname in seen:
                continue
            seen.add(fname)
            try:
                ok = db.delete_codex_credential(fname)
                if ok:
                    deleted.append(fname)
                else:
                    skipped.append({"filename": fname, "reason": "文件不存在"})
            except Exception as exc:  # noqa: BLE001
                skipped.append({"filename": fname, "reason": f"{type(exc).__name__}: {exc}"})
        return jsonify({"ok": True, "deleted": deleted, "deleted_count": len(deleted), "skipped": skipped})

    def _reserve_codex_retry(email: str) -> bool:
        """进程内防重复占位；成功返回 True。"""
        return codex_retry_service.reserve(email)

    def _release_codex_retry(email: str) -> None:
        codex_retry_service.release(email)

    def _run_codex_retry_worker(
        email: str,
        *,
        batch_label: str | None = None,
        clear_log: bool = True,
        proxy_lane_id: int | None = None,
    ) -> None:
        """执行一个账号的 Codex 补跑。调用前必须已经 reserve。"""
        codex_retry_service.run_worker(
            email,
            batch_label=batch_label,
            clear_log=clear_log,
            proxy_lane_id=proxy_lane_id,
        )


    @app.post("/api/codex/stop")
    def api_codex_stop():
        """停止单个 Codex 补跑。Body {email}。"""
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        acc = db.get_account_by_email(email)
        if acc is None:
            return jsonify({"ok": False, "error": f"账号不存在: {email}"}), 404
        result = codex_retry_service.request_stop(email)
        status = int(result.pop("status", 200) or 200)
        return jsonify(result), status

    @app.post("/api/codex/stop-bulk")
    def api_codex_stop_bulk():
        """批量停止 Codex 补跑。Body {emails:[...]} 或 {account_ids:[...]}。"""
        data = request.get_json(silent=True) or {}
        emails = data.get("emails") or []
        ids = data.get("account_ids") or data.get("ids") or []
        targets = []
        if isinstance(emails, list) and emails:
            targets = [str(x or "").strip() for x in emails]
        elif isinstance(ids, list) and ids:
            for raw in ids:
                try:
                    acc = db.get_account(int(raw))
                except Exception:  # noqa: BLE001
                    acc = None
                if acc and acc.get("email"):
                    targets.append(str(acc.get("email") or "").strip())
        else:
            return jsonify({"ok": False, "error": "emails 或 account_ids 必须是非空数组"}), 400
        if len(targets) > 500:
            return jsonify({"ok": False, "error": "单次最多停止 500 个"}), 400
        stopped = []
        skipped = []
        seen = set()
        for email in targets:
            key = email.lower()
            if not email or key in seen:
                continue
            seen.add(key)
            acc = db.get_account_by_email(email)
            if acc is None:
                skipped.append({"email": email, "reason": "账号不存在"})
                continue
            if (acc.get("codex_status") or "") != "retrying" and not codex_retry_service.is_retrying(email):
                skipped.append({"email": email, "reason": "未处于补跑中"})
                continue
            r = codex_retry_service.request_stop(email)
            if r.get("ok"):
                stopped.append({"email": email, "injected": r.get("injected"), "running": r.get("running")})
            else:
                skipped.append({"email": email, "reason": r.get("error") or "停止失败"})
        return jsonify({"ok": True, "stopped": stopped, "stopped_count": len(stopped), "skipped": skipped})

    @app.post("/api/codex/reset-retrying")
    def api_codex_reset_retrying():
        """手动重置某账号的 Codex 补跑中状态。Body {email, status?}。"""
        from datetime import datetime as _dt

        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip()
        raw_status = (data.get("status") or "failed").strip().lower()
        if raw_status in ("", "none", "null", "clear"):
            raw_status = "empty"
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        if raw_status not in ("failed", "skipped", "empty"):
            return jsonify({"ok": False, "error": "status 仅支持 failed/skipped/empty"}), 400

        acc = db.get_account_by_email(email)
        if acc is None:
            return jsonify({"ok": False, "error": f"账号不存在: {email}"}), 404

        new_status = "" if raw_status == "empty" else raw_status
        err = None if raw_status == "empty" else "用户手动重置补跑中状态"
        ok = db.update_account_codex_status(email, new_status, err)
        if not ok:
            return jsonify({"ok": False, "error": f"账号不存在: {email}"}), 404

        _release_codex_retry(email)

        try:
            log_path = codex_retry_service.log_path(email)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as f:
                ts = _dt.now(tz=timezone.utc).astimezone().replace(tzinfo=None).strftime("%H:%M:%S")
                shown = new_status or "空"
                f.write(f"{ts} [WARNING] [Codex 补跑] 用户手动重置补跑中状态，当前状态={shown}\n")
        except Exception:
            logger.exception("Không thể ghi nhật ký đặt lại trạng thái chạy bù Codex")

        return jsonify({"ok": True, "message": "已重置补跑中状态", "status": new_status})

    @app.post("/api/codex/retry")
    def api_codex_retry():
        """手动补跑某账号的 Codex 授权。Body {email}。"""
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        acc = db.get_account_by_email(email)
        if acc is None:
            return jsonify({"ok": False, "error": f"账号不存在: {email}"}), 404
        if (acc.get("live_check_status") or "") == "deactivated":
            return jsonify({"ok": False, "error": f"{account_unusable_message('account_deactivated')}, không thể chạy bù Codex"}), 409
        if not _reserve_codex_retry(email):
            return jsonify({"ok": False, "error": "该账号正在补跑中，请稍候"}), 409

        db.update_account_codex_status(email, "retrying", None)
        threading.Thread(
            target=_run_codex_retry_worker,
            kwargs={"email": email, "clear_log": True, "proxy_lane_id": 0},
            name=f"codex-retry-{email}",
            daemon=True,
        ).start()
        return jsonify({"ok": True, "message": "已在后台开始补跑，~1-2 分钟后刷新查看"})

    @app.post("/api/codex/retry-bulk")
    def api_codex_retry_bulk():
        """批量补跑 Codex。Body {account_ids:[...], workers: 1-16}。"""
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from datetime import datetime as _dt

        data = request.get_json(silent=True) or {}
        ids = data.get("account_ids") or data.get("ids") or []
        workers = data.get("workers", 1)
        if not isinstance(ids, list) or not ids:
            return jsonify({"ok": False, "error": "account_ids 必须是非空数组"}), 400
        try:
            workers = max(1, min(16, int(workers)))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "workers 必须是数字"}), 400
        if len(ids) > 500:
            return jsonify({"ok": False, "error": "单次最多选择 500 个账号"}), 400

        selected = []
        skipped = []
        seen_ids = set()
        for raw in ids:
            try:
                acc_id = int(raw)
            except (TypeError, ValueError):
                skipped.append({"id": raw, "reason": "ID 非法"})
                continue
            if acc_id in seen_ids:
                continue
            seen_ids.add(acc_id)
            acc = db.get_account(acc_id)
            if not acc:
                skipped.append({"id": acc_id, "reason": "账号不存在"})
                continue
            email = (acc.get("email") or "").strip()
            if not email:
                skipped.append({"id": acc_id, "reason": "邮箱为空"})
                continue
            if (acc.get("live_check_status") or "") == "deactivated":
                skipped.append({"id": acc_id, "email": email, "reason": account_unusable_message("account_deactivated")})
                continue
            if not _reserve_codex_retry(email):
                skipped.append({"id": acc_id, "email": email, "reason": "正在补跑中"})
                continue
            selected.append({"id": acc_id, "email": email})

        if not selected:
            return jsonify({"ok": False, "error": "没有可补跑的账号", "skipped": skipped}), 409

        try:
            from core.rotating_proxy_runtime import (
                CODEX_RETRY_PROXY_SCOPE,
                prepare_rotating_proxy_lanes,
            )

            prepare_rotating_proxy_lanes(
                min(workers, len(selected)),
                scope=CODEX_RETRY_PROXY_SCOPE,
            )
        except Exception as exc:  # noqa: BLE001 - convert provider failures to an HTTP response.
            for item in selected:
                _release_codex_retry(item["email"])
            return jsonify({"ok": False, "error": f"Proxy.vn keyxoay 准备失败: {exc}", "skipped": skipped}), 503

        batch_id = _dt.now(tz=timezone.utc).astimezone().replace(tzinfo=None).strftime("%Y%m%d-%H%M%S")
        for item in selected:
            email = item["email"]
            db.update_account_codex_status(email, "retrying", None)
            log_path = codex_retry_service.log_path(email)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(
                f"{_dt.now(tz=timezone.utc).astimezone().replace(tzinfo=None).strftime('%H:%M:%S')} [INFO] [Codex 批量补跑] 已加入批量任务 batch={batch_id} workers={workers}，等待线程执行\n",
                encoding="utf-8",
            )

        def _bulk_runner(items: list[dict], max_workers: int, batch: str):
            logger.info(f"[Chạy bù Codex hàng loạt] Bắt đầu batch={batch} count={len(items)} workers={max_workers}")
            with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=f"codex-bulk-{batch}") as ex:
                futures = [
                    ex.submit(
                        _run_codex_retry_worker,
                        it["email"],
                        batch_label=f"{batch} #{idx}/{len(items)}",
                        clear_log=False,
                        proxy_lane_id=(idx - 1) % max_workers,
                    )
                    for idx, it in enumerate(items, 1)
                ]
                for fut in as_completed(futures):
                    try:
                        fut.result()
                    except Exception:
                        logger.exception(f"[Chạy bù Codex hàng loạt] Tác vụ con gặp lỗi batch={batch}")
            logger.info(f"[Chạy bù Codex hàng loạt] Hoàn tất batch={batch}")

        threading.Thread(
            target=_bulk_runner,
            args=(selected, workers, batch_id),
            name=f"codex-bulk-dispatch-{batch_id}",
            daemon=True,
        ).start()
        return jsonify({
            "ok": True,
            "message": f"已开始批量补跑 {len(selected)} 个账号，并发 {workers}",
            "started": selected,
            "started_count": len(selected),
            "skipped": skipped,
            "batch_id": batch_id,
        })

    @app.get("/api/codex/retry-log")
    def api_codex_retry_log():
        """读取某邮箱最近一次补跑的日志。?email=xxx"""
        email = (request.args.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        p = codex_retry_service.log_path(email)
        if not p.exists():
            return jsonify({"ok": True, "log": "", "running": False})
        max_bytes = 50_000
        size = p.stat().st_size
        with p.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            content = f.read().decode("utf-8", errors="replace")
        return jsonify({
            "ok": True,
            "log": content,
            "running": codex_retry_service.is_retrying(email),
        })

    @app.get("/api/accounts/live-check-log")
    def api_account_live_check_log():
        """读取某邮箱最近一次查活日志。?email=xxx"""
        from core import account_liveness
        email = (request.args.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        p = account_liveness.log_path(email)
        data = _read_log_tail(p, max_bytes=80_000, running_fn=lambda: live_check_service.is_checking(email))
        return jsonify(data)

    @app.get("/api/accounts/totp-setup-log")
    def api_account_totp_setup_log():
        """读取某邮箱最近一次 reactive 2FA 任务日志。?email=xxx"""
        email = (request.args.get("email") or "").strip()
        if not email:
            return jsonify({"ok": False, "error": "email 为空"}), 400
        job = db.get_latest_twofa_job_for_email(email)
        if not job:
            return jsonify({"ok": True, "log": "", "running": False})
        status = str(job.get("status") or "").strip().lower()
        return jsonify({
            "ok": True,
            "log": svc.read_job_log(int(job["id"])),
            "running": status in {"pending", "running", "stopping"},
            "job_id": int(job["id"]),
            "status": status,
        })

    # ----------------------------------------------------------
    # 注册任务
    # ----------------------------------------------------------
    @app.get("/api/jobs")
    def api_jobs():
        limit = request.args.get("limit", default=100, type=int)
        paged = str(request.args.get("paged", default="") or "").lower() in {"1", "true", "yes"}
        page_arg = request.args.get("page", default=None, type=int)
        page_size_arg = request.args.get("page_size", default=None, type=int)
        from config import email as _email_cfg
        manual_otp_required = not bool(getattr(_email_cfg, "USE_EMAIL_SERVICE", True))
        if paged or page_arg is not None or page_size_arg is not None:
            page = max(1, int(page_arg or 1))
            page_size = max(1, min(500, int(page_size_arg or limit or 50)))
            result = db.list_jobs_page(
                limit=page_size,
                offset=(page - 1) * page_size,
            )
            result.update({"ok": True, "page": page, "page_size": page_size})
            page_rows = result.get("items") or []
            for row in page_rows:
                row["manual_otp_required"] = manual_otp_required
                row.update(svc.get_retry_info(row))
            result["items"] = [_compact_job_for_list(r) for r in page_rows]
            result["status_counts"] = db.job_status_counts()
            result["compact"] = True
            return jsonify(result)
        rows = db.list_jobs(limit=limit)
        for row in rows:
            row["manual_otp_required"] = manual_otp_required
            row.update(svc.get_retry_info(row))
        return jsonify(rows)

    @app.get("/api/jobs/failure-stats")
    def api_jobs_failure_stats():
        """注册失败分类统计：类别计数 + 失败总数，用于快速定位批量失败原因。"""
        from core.registration_failure_stats import failure_class_counts

        return jsonify(
            {
                "ok": True,
                "classes": failure_class_counts(),
                "total_failed": db.count_failed_jobs(),
            }
        )

    @app.post("/api/jobs")
    def api_jobs_create():
        """启动批量注册：body {count, workers, email_source?, gmail_cdks?, paymesh_cdks?}。"""
        from webui.registration_jobs_api import create_registration_jobs

        payload, status_code = create_registration_jobs(
            request.get_json(silent=True) or {},
            service=svc,
            database=db,
        )
        return jsonify(payload), status_code

    @app.get("/api/manual-otp/waiting")
    def api_manual_otp_waiting():
        """列出当前正在等待手动验证码的邮箱。"""
        from core.manual_otp import list_waiting
        return jsonify({"ok": True, "waiting": list_waiting()})

    @app.post("/api/manual-otp")
    def api_manual_otp_submit():
        """提交手动邮箱验证码。Body: {email, code} 或 {job_id, code}。"""
        from core.manual_otp import submit_manual_otp
        data = request.get_json(silent=True) or {}
        code = (data.get("code") or data.get("otp") or "").strip()
        email = (data.get("email") or "").strip()
        job_id = data.get("job_id")
        if not email and job_id is not None:
            job = db.get_job(int(job_id))
            email = (job or {}).get("email") or ""
        if not email:
            return jsonify({"ok": False, "error": "email/job_id 缺失"}), 400
        try:
            result = submit_manual_otp(email, code)
            return jsonify(result)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400

    @app.post("/api/jobs/cancel-pending")
    def api_jobs_cancel_pending():
        """取消所有还在排队（status=pending）的任务。已在 running 的不动。"""
        cancelled = svc.cancel_pending_jobs()
        return jsonify({"ok": True, "cancelled": cancelled})

    @app.post("/api/jobs/<int:job_id>/stop")
    def api_job_stop(job_id: int):
        """手动停止单个注册任务。pending 取消；running 发送停止信号。"""
        result = svc.request_stop_job(job_id)
        if not result.get("ok"):
            return jsonify({"ok": False, "error": result.get("error") or "停止失败"}), int(result.get("status") or 400)
        return jsonify(result)

    @app.post("/api/jobs/<int:job_id>/retry")
    def api_job_retry(job_id: int):
        """重试失败/停止/取消任务；服务端自动判断完整注册或 Codex 补跑。"""
        data = request.get_json(silent=True) or {}
        try:
            workers = max(1, min(16, int(data.get("workers", svc.get_executor_workers()))))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Số luồng không hợp lệ"}), 400
        result = svc.retry_job(job_id, workers=workers)
        if not result.get("ok"):
            return jsonify(result), int(result.get("status") or 400)
        return jsonify(result)

    @app.post("/api/jobs/retry-bulk")
    def api_jobs_retry_bulk():
        """批量重试任务；不支持项逐条跳过并返回原因。"""
        data = request.get_json(silent=True) or {}
        job_ids = data.get("job_ids") or data.get("ids") or []
        if not isinstance(job_ids, list) or not job_ids:
            return jsonify({"ok": False, "error": "job_ids 必须是非空数组"}), 400
        if len(job_ids) > 500:
            return jsonify({"ok": False, "error": "单次最多重试 500 个任务"}), 400
        try:
            workers = max(1, min(16, int(data.get("workers", svc.get_executor_workers()))))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "workers 非法"}), 400

        started: list[dict] = []
        reused: list[dict] = []
        skipped: list[dict] = []
        seen: set[int] = set()
        for raw_id in job_ids:
            try:
                one_id = int(raw_id)
            except (TypeError, ValueError):
                skipped.append({"id": raw_id, "reason": "ID 非法"})
                continue
            if one_id in seen:
                continue
            seen.add(one_id)
            result = svc.retry_job(one_id, workers=workers)
            if not result.get("ok"):
                skipped.append({"id": one_id, "reason": result.get("error") or "不能重试"})
            elif result.get("reused"):
                reused.append(result)
            else:
                started.append(result)
        return jsonify({
            "ok": True,
            "started": started,
            "started_count": len(started),
            "reused": reused,
            "reused_count": len(reused),
            "skipped": skipped,
            "skipped_count": len(skipped),
            "workers": workers,
        })

    @app.post("/api/jobs/<int:job_id>/delete")
    def api_job_delete(job_id: int):
        """删除一个任务记录。运行中的任务不允许删除；排队任务删除后执行前会自动跳过。"""
        job = db.get_job(job_id)
        if not job:
            return jsonify({"ok": False, "error": "任务不存在"}), 404
        if job.get("status") in ("running", "stopping"):
            return jsonify({"ok": False, "error": "运行中的任务不能删除，请等待完成后再删"}), 409
        deleted = db.delete_job(job_id, delete_log=True, allow_running=False)
        if not deleted:
            return jsonify({"ok": False, "error": "任务不存在或已开始运行"}), 409
        return jsonify({"ok": True, "deleted": deleted})

    @app.post("/api/jobs/delete-bulk")
    def api_jobs_delete_bulk():
        """批量删除任务记录。running 任务跳过，其它任务删除记录和日志。"""
        data = request.get_json(silent=True) or {}
        job_ids = data.get("job_ids") or data.get("ids") or []
        if not isinstance(job_ids, list) or not job_ids:
            return jsonify({"ok": False, "error": "job_ids 必须是非空数组"}), 400
        if len(job_ids) > 1000:
            return jsonify({"ok": False, "error": "单次最多删除 1000 个任务"}), 400

        deleted: list[int] = []
        skipped: list[dict] = []
        seen: set[int] = set()
        for raw_id in job_ids:
            try:
                job_id = int(raw_id)
            except (TypeError, ValueError):
                skipped.append({"id": raw_id, "reason": "ID 非法"})
                continue
            if job_id in seen:
                continue
            seen.add(job_id)

            job = db.get_job(job_id)
            if not job:
                skipped.append({"id": job_id, "reason": "任务不存在"})
                continue
            if job.get("status") in ("running", "stopping"):
                skipped.append({"id": job_id, "reason": "运行中，不能删除"})
                continue
            if db.delete_job(job_id, delete_log=True, allow_running=False):
                deleted.append(job_id)
            else:
                skipped.append({"id": job_id, "reason": "任务不存在或已开始运行"})

        return jsonify({"ok": True, "deleted": deleted, "deleted_count": len(deleted), "skipped": skipped})

    @app.get("/api/jobs/<int:job_id>/log")
    def api_job_log(job_id: int):
        job = db.get_job(job_id)
        if not job:
            return jsonify({"ok": False, "error": "任务不存在"}), 404
        return jsonify({
            "ok": True,
            "job": job,
            "log": svc.read_job_log(job_id),
        })

    # ----------------------------------------------------------
    # RoxyBrowser 辅助接口
    # ----------------------------------------------------------
    @app.get("/api/roxy/workspaces")
    def api_roxy_workspaces():
        try:
            from core.roxybrowser_client import RoxyBrowserClient
            result = RoxyBrowserClient().list_workspaces()
            return jsonify(result)
        except Exception as exc:
            logger.exception("Không thể lấy nhóm/không gian làm việc Roxy")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500

    # ----------------------------------------------------------
    # 配置读写
    # ----------------------------------------------------------
    @app.get("/api/config")
    def api_config_get():
        return jsonify(config_editor.get_config())

    @app.post("/api/cloudmail/gen-token")
    def api_cloudmail_gen_token():
        """手动生成 CloudMail Authorization Token，并保存本次 CloudMail 配置。"""
        data = request.get_json(silent=True) or {}
        try:
            from config.env_loader import write_env_values
            from core.cloudmail_client import gen_token

            api_base = (data.get("api_base") or "").strip()
            admin_email = (data.get("email") or data.get("admin_email") or "").strip()
            password = (data.get("password") or "").strip()
            path = (data.get("path") or "/api/public/genToken").strip() or "/api/public/genToken"
            token = gen_token(
                email=admin_email,
                password=password,
                path=path,
                base_url=api_base,
            )
            updates = {"CLOUDMAIL_AUTH_TOKEN": token}
            # 生成 Token 时用户通常尚未点“保存配置”；这里同步保存本次填写的字段，
            # 避免 loadConfig() 后 API 地址/账号/密码被旧 .env 值覆盖。
            if api_base:
                updates["CLOUDMAIL_API_BASE"] = api_base
            if admin_email:
                updates["CLOUDMAIL_ADMIN_EMAIL"] = admin_email
            if password:
                updates["CLOUDMAIL_PASSWORD"] = password
            if path:
                updates["CLOUDMAIL_TOKEN_PATH"] = path
            written = write_env_values(updates)
            try:
                import config as _config_pkg
                _config_pkg.reload_all()
            except Exception:
                logger.exception("Không thể nạp lại cấu hình sau khi lưu CloudMail Token")
            return jsonify({
                "ok": True,
                "token": token,
                "written": written,
                "message": "CloudMail Token 已生成，且当前 CloudMail 配置已保存",
            })
        except Exception as exc:
            logger.exception("Không thể tạo CloudMail Token")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400

    @app.post("/api/cloudmail/domains")
    def api_cloudmail_domains():
        """从 CloudMail 平台获取域名列表，并写入 SQLite 作为本地缓存。"""
        data = request.get_json(silent=True) or {}
        try:
            from config.env_loader import write_env_values
            from core.cloudmail_client import fetch_domains

            updates = {}
            api_base = (data.get("api_base") or "").strip()
            admin_email = (data.get("email") or data.get("admin_email") or "").strip()
            password = (data.get("password") or "").strip()
            token = (data.get("token") or "").strip()
            if api_base:
                updates["CLOUDMAIL_API_BASE"] = api_base
            if admin_email:
                updates["CLOUDMAIL_ADMIN_EMAIL"] = admin_email
            if password:
                updates["CLOUDMAIL_PASSWORD"] = password
            if token:
                updates["CLOUDMAIL_AUTH_TOKEN"] = token
            if updates:
                write_env_values(updates)
                import config as _config_pkg
                _config_pkg.reload_all()

            domains = fetch_domains(force=True)
            written = write_env_values({"CLOUDMAIL_DOMAINS": "\n".join(domains)})
            try:
                import config as _config_pkg
                _config_pkg.reload_all()
            except Exception:
                logger.exception("Không thể nạp lại cấu hình sau khi lưu tên miền CloudMail")
            return jsonify({
                "ok": True,
                "domains": domains,
                "count": len(domains),
                "written": written,
                "message": f"已获取 {len(domains)} 个 CloudMail 可用域名并保存",
            })
        except Exception as exc:
            logger.exception("Không thể lấy tên miền CloudMail")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400

    @app.post("/api/viotp/openai-service")
    def api_viotp_openai_service():
        data = request.get_json(silent=True) or {}
        token = str(data.get("token") or "").strip()
        country = str(data.get("country") or "vn").strip().lower() or "vn"
        try:
            from config import codex as codex_config
            from core import sms_provider, viotp_sms_client

            token = token or str(codex_config.VIOTP_API_TOKEN or "").strip()
            http = sms_provider._http()
            try:
                service = viotp_sms_client.select_openai_service(
                    http,
                    api_base=codex_config.VIOTP_API_BASE,
                    token=token,
                    country=country,
                )
            finally:
                http.close()
            return jsonify({
                "ok": True,
                "service": {
                    "id": int(service["id"]),
                    "name": str(service.get("name") or ""),
                    "price": service.get("price"),
                },
            })
        except Exception as exc:
            logger.exception("Không thể lấy dịch vụ OpenAI trên ViOTP")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 400

    @app.post("/api/config")
    def api_config_set():
        data = request.get_json(silent=True) or {}
        updates = data.get("updates") if isinstance(data.get("updates"), dict) else data
        if not isinstance(updates, dict) or not updates:
            return jsonify({"ok": False, "error": "无更新内容"}), 400
        try:
            result = config_editor.update_config(updates)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except Exception as exc:
            logger.exception("Không thể lưu cấu hình")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500

        # 写盘成功后立即热加载所有 config 子模块，让运行时代码看到新值。
        reload_ok = True
        reload_err = ""
        try:
            import config as _config_pkg
            _config_pkg.reload_all()
        except Exception as exc:
            reload_ok = False
            reload_err = f"{type(exc).__name__}: {exc}"
            logger.exception("Không thể nạp lại cấu hình trong khi chạy")

        return jsonify({
            "ok": True,
            "updated": result["updated"],
            "ignored": result["ignored"],
            "reloaded": reload_ok,
            "note": (
                "✅ 已保存并热加载，新值立即生效"
                if reload_ok
                else f"⚠️ 已写入文件但热加载失败（{reload_err}），需重启 Web 服务才能生效"
            ),
        })

    from webui.codex_sub2_api import register_codex_sub2_routes
    from webui.email_change_api import register_email_change_routes
    from webui.nordvpn_rotation_api import register_nordvpn_rotation_routes
    from webui.nordvpn_status_api import register_nordvpn_status_routes
    from webui.rotating_proxy_api import register_rotating_proxy_routes
    from webui.roxy_profiles_api import register_roxy_profile_routes

    register_codex_sub2_routes(app)
    register_email_change_routes(app)
    register_nordvpn_rotation_routes(app)
    register_nordvpn_status_routes(app)
    register_roxy_profile_routes(app)
    register_rotating_proxy_routes(app)

    return app

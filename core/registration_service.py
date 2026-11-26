"""
注册任务服务层：
    - 线程池并发执行 run_registration
    - 每个任务在 data/registration_jobs.json 里有一条记录
    - 每个任务的日志写到 data/logs/<job_uuid>.log，便于 Web UI 实时尾巴

使用：
    submit_registration(email_source="outlook", count=5)
    → 创建 5 个任务，丢入线程池，立即返回 [job_dict, ...]
"""
import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core import codex_retry_service, db
from core.browser_failure_policy import is_account_unusable_failure
from core.browser_registry import (
    is_live_browser_driver,
    resolve_twofa_retry_driver,
)
from core.openai_auth import account_unusable_message
from core.registration_maintenance_barrier import RegistrationMaintenanceBarrier

logger = logging.getLogger(__name__)


def _local_now() -> datetime:
    """Return local wall time without changing the persisted naive timestamp format."""
    return datetime.now(timezone.utc).astimezone().replace(tzinfo=None)

# 全局线程池，最大并发数（WebUI 每次提交时可按最新 workers 重建）
_DEFAULT_MAX_WORKERS = 4
_MIN_MAX_WORKERS = 1
_MAX_MAX_WORKERS = 16
_executor: ThreadPoolExecutor | None = None
_executor_workers = _DEFAULT_MAX_WORKERS
_executor_generation = 0
_retired_executors: list[ThreadPoolExecutor] = []
_executor_lock = threading.RLock()
# 2FA 补做专用池：与注册 lane 互不排队（见 get_twofa_executor）。
_twofa_executor: ThreadPoolExecutor | None = None
_TWOFA_GENERATION_UNSET = object()

_STOP_EVENTS: dict[int, threading.Event] = {}
_ACTIVE_JOBS: set[int] = set()
_STOP_LOCK = threading.Lock()
_THREAD_CTX = threading.local()
_JOB_EMAIL_INPUTS: dict[int, dict[str, Any]] = {}
_JOB_EMAIL_INPUTS_LOCK = threading.Lock()

_MAINTENANCE_BARRIER = RegistrationMaintenanceBarrier()
_rotation_pending = False
_ROTATION_LOCK = threading.Lock()
_PROVIDER_BATCH_STOP_SOURCES = frozenset({"gmail_api_url", "otpmail", "bamboommo"})
_PROVIDER_BATCH_STOP_MARKERS = (
    "checkout_blocked",
    "checkout blocked",
    "out_of_stock",
    "out of stock",
    "sold out",
    "insufficient stock",
    "stock unavailable",
    # 邮箱来源池耗尽：继续跑只会让剩余任务逐个失败，直接停批。
    "no gmail api url source available",
    "gmail api source pool exhausted",
    "所有邮箱来源均领取失败",
    "insufficient_balance",
    "insufficient balance",
    "insufficient_funds",
    "insufficient funds",
    "not_enough_balance",
    "not enough balance",
    "not_enough_money",
    "not enough money",
    "余额不足",
    "库存不足",
    "库存已售罄",
)


class StopRequested(RuntimeError):
    """用户手动停止注册任务。"""


def _set_job_email_inputs(
    job_id: int,
    gmail_cdks: list[str] | None,
    *,
    paymesh_cdks: list[str] | None = None,
    gmail_routed_domains: list[str] | None = None,
    gmail_batch_id: str | None = None,
    email_source: str | None = None,
    paymesh_inventory_id: str | None = None,
    paymesh_routed_domains: list[str] | None = None,
    gmail_api_url_batch_id: str | None = None,
    gmail_api_url_aliases_per_source: int = 12,
) -> None:
    from core.email_provider import normalize_email_source

    inputs = {
        "email_source": str(email_source).strip() if email_source else None,
        "gmail_cdks": list(gmail_cdks or []),
        "gmail_routed_domains": list(gmail_routed_domains or []),
        "gmail_batch_id": str(gmail_batch_id or "").strip() or None,
        "gmail_api_url_batch_id": str(gmail_api_url_batch_id or "").strip() or None,
        "paymesh_cdks": list(paymesh_cdks or []),
        "paymesh_inventory_id": str(paymesh_inventory_id or "").strip() or None,
        "paymesh_routed_domains": list(paymesh_routed_domains or []),
    }
    if normalize_email_source(email_source or "") == "gmail_api_url":
        inputs["gmail_api_url_aliases_per_source"] = max(
            1, min(12, int(gmail_api_url_aliases_per_source or 12))
        )
    with _JOB_EMAIL_INPUTS_LOCK:
        _JOB_EMAIL_INPUTS[int(job_id)] = inputs


def _get_job_email_inputs(job_id: int | None) -> dict[str, Any]:
    empty = {
        "email_source": None,
        "gmail_cdks": [],
        "gmail_routed_domains": [],
        "gmail_batch_id": None,
        "gmail_api_url_batch_id": None,
        "paymesh_cdks": [],
        "paymesh_routed_domains": [],
    }
    if job_id is None:
        return empty
    with _JOB_EMAIL_INPUTS_LOCK:
        context = _JOB_EMAIL_INPUTS.get(int(job_id))
        if context is not None:
            result = {
                "email_source": context.get("email_source"),
                "gmail_cdks": list(context.get("gmail_cdks") or []),
                "gmail_routed_domains": list(context.get("gmail_routed_domains") or []),
                "gmail_batch_id": context.get("gmail_batch_id"),
                "gmail_api_url_batch_id": context.get("gmail_api_url_batch_id"),
                "paymesh_cdks": list(context.get("paymesh_cdks") or []),
                "paymesh_routed_domains": list(context.get("paymesh_routed_domains") or []),
            }
            if context.get("paymesh_inventory_id"):
                result["paymesh_inventory_id"] = context["paymesh_inventory_id"]
            if "gmail_api_url_aliases_per_source" in context:
                result["gmail_api_url_aliases_per_source"] = int(
                    context.get("gmail_api_url_aliases_per_source") or 12
                )
            return result
    job = db.get_job(int(job_id))
    persisted = job.get("provider_context") if job else {}
    if not isinstance(persisted, dict):
        persisted = {}
    result = {
        "email_source": job.get("email_source") if job else None,
        "gmail_cdks": [],
        "gmail_routed_domains": list(persisted.get("gmail_routed_domains") or []),
        "gmail_batch_id": str(persisted.get("gmail_batch_id") or "").strip() or None,
        "gmail_api_url_batch_id": str(persisted.get("gmail_api_url_batch_id") or "").strip() or None,
        "paymesh_cdks": [],
        "paymesh_routed_domains": list(persisted.get("paymesh_routed_domains") or []),
    }
    paymesh_inventory_id = str(persisted.get("paymesh_inventory_id") or "").strip()
    if paymesh_inventory_id:
        result["paymesh_inventory_id"] = paymesh_inventory_id
    from core.email_provider import normalize_email_source

    if (
        normalize_email_source(result["email_source"] or "") == "gmail_api_url"
        or "gmail_api_url_aliases_per_source" in persisted
    ):
        result["gmail_api_url_aliases_per_source"] = int(
            persisted.get("gmail_api_url_aliases_per_source") or 12
        )
    return result


def _persist_otpmail_job_context(
    job_id: int,
    email: str,
    provider_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist the alias-to-parent-order identity before registration starts."""
    from core.email_provider import normalize_email_source

    context = dict(provider_context or {})
    job = db.get_job(int(job_id)) or {}
    source = normalize_email_source(str(job.get("email_source") or ""))
    if source != "otpmail":
        return context

    expected_order_id = str(context.get("otpmail_order_id") or "").strip() or None
    from core.otpgmail_client import (
        get_account_context,
        get_account_context_metadata,
    )

    try:
        metadata = (
            get_account_context_metadata(email, order_id=expected_order_id)
            if expected_order_id
            else get_account_context_metadata(email)
        )
    except AttributeError:
        # Keep the registration lock path compatible with lightweight provider
        # contexts used by legacy callers/tests; the real client always returns
        # the complete metadata shape below.
        account = (
            get_account_context(email, order_id=expected_order_id)
            if expected_order_id
            else get_account_context(email)
        )
        metadata = {
            "source": "otpmail",
            "email": email,
            "query_email": str(getattr(account, "query_email", "") or email).strip().lower(),
            "order_id": str(getattr(account, "order_id", "") or "").strip(),
            "service_code": str(getattr(account, "service_code", "") or "").strip(),
            "aliases": list(getattr(account, "aliases", ()) or (email,)),
        }
    if not isinstance(metadata, dict) or not str(metadata.get("order_id") or "").strip():
        raise RuntimeError(f"OTPGmail không tìm thấy mapping order cho alias của job #{job_id}")

    order_id = str(metadata["order_id"]).strip()
    query_email = str(metadata.get("query_email") or "").strip().lower()
    aliases = [
        str(alias or "").strip().lower()
        for alias in metadata.get("aliases", [])
        if str(alias or "").strip()
    ]
    if not aliases:
        aliases = [email.strip().lower()]
    if email.strip().lower() not in aliases:
        raise RuntimeError(f"OTPGmail alias không thuộc order đã cấp cho job #{job_id}")
    context.update(
        {
            "otpmail_order_id": order_id,
            "otpmail_query_email": query_email,
            "otpmail_aliases": aliases,
            "otpmail_service_code": str(metadata.get("service_code") or "").strip(),
        }
    )
    db.update_job(int(job_id), email=email, provider_context=context)
    return context


def _clear_job_email_inputs(job_id: int) -> None:
    with _JOB_EMAIL_INPUTS_LOCK:
        _JOB_EMAIL_INPUTS.pop(int(job_id), None)


def _activate_job(job_id: int) -> bool:
    """Mark job as active, but check barrier first. Returns False if blocked."""
    allowed = _MAINTENANCE_BARRIER.wait_before_start(
        int(job_id),
        lambda: is_stop_requested(int(job_id)),
    )
    if not allowed:
        return False
    _THREAD_CTX.job_id = int(job_id)
    with _STOP_LOCK:
        _STOP_EVENTS.setdefault(int(job_id), threading.Event())
        _ACTIVE_JOBS.add(int(job_id))
    return True


def _deactivate_job(job_id: int) -> None:
    _MAINTENANCE_BARRIER.notify_job_finished(int(job_id))
    with _STOP_LOCK:
        _STOP_EVENTS.pop(int(job_id), None)
        _ACTIVE_JOBS.discard(int(job_id))
    _clear_job_email_inputs(job_id)
    try:
        delattr(_THREAD_CTX, "job_id")
    except AttributeError:
        logger.debug("[Service] job thread context was already cleared")
    # Deferred NordVPN rotation: close the gate immediately when a
    # rotation is pending so replacement workers cannot start.
    # deferred_rotation drains remaining workers, rotates, and reopens.
    global _rotation_pending
    if _rotation_pending:
        if not _ROTATION_LOCK.acquire(blocking=False):
            return
        try:
            _append_job_log(job_id, "NordVPN auto-rotation started", level="INFO", marker="auto-rotation")
            try:
                from core.nordvpn_cli import execute_rotation
                rotated = _MAINTENANCE_BARRIER.deferred_rotation(
                    rotation_callback=execute_rotation,
                    reason="NordVPN IP rotation (auto)",
                )
            except Exception:
                rotated = False
                _append_job_log(
                    job_id,
                    "NordVPN auto-rotation raised an exception; pending retry",
                    marker="auto-rotation",
                )
                logger.exception("[Service] deferred NordVPN rotation không thành công")
            if rotated:
                _rotation_pending = False
                from core.nordvpn_cli import rotation_status_detail

                rotation_detail = rotation_status_detail().get("detail")
                _append_job_log(
                    job_id,
                    "NordVPN auto-rotation success"
                    + (f": {rotation_detail}" if rotation_detail else ""),
                    level="INFO",
                    marker="auto-rotation",
                )
            else:
                from core.nordvpn_cli import rotation_status_detail

                rotation_error = (
                    rotation_status_detail().get("error")
                    or "rotation callback returned false without a diagnostic reason"
                )
                _append_job_log(
                    job_id,
                    f"NordVPN auto-rotation failed: {rotation_error}; start gate remains closed",
                    marker="auto-rotation",
                )
        finally:
            _ROTATION_LOCK.release()


def is_job_active(job_id: int) -> bool:
    """Return whether this process still owns a live registration worker."""
    with _STOP_LOCK:
        return int(job_id) in _ACTIVE_JOBS


def is_stop_requested(job_id: int | None = None) -> bool:
    if job_id is None:
        job_id = getattr(_THREAD_CTX, "job_id", None)
    if not job_id:
        return False
    with _STOP_LOCK:
        ev = _STOP_EVENTS.get(int(job_id))
        if ev and ev.is_set():
            return True
    job = db.get_job(int(job_id))
    return bool(job and job.get("status") in ("stopping", "stopped", "cancelled"))


def check_stop_requested() -> None:
    job_id = getattr(_THREAD_CTX, "job_id", None)
    if is_stop_requested(job_id):
        raise StopRequested(f"任务 #{job_id} 已被用户手动停止")


def _append_job_log(
    job_id: int,
    message: str,
    *,
    level: str = "WARNING",
    marker: str = "service",
) -> None:
    try:
        job = db.get_job(job_id)
        log_file = job.get("log_file") if job else None
        if not log_file:
            return
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        ts = _local_now().strftime("%H:%M:%S")
        normalized_level = str(level or "INFO").strip().upper()
        normalized_marker = str(marker or "service").strip() or "service"
        with Path(log_file).open("a", encoding="utf-8") as f:
            f.write(f"{ts} [{normalized_level}] [{normalized_marker}] {message}\n")
    except Exception as exc:
        logger.debug("[Service] append job log failed: %s", exc, exc_info=True)


def _random_display_name() -> str:
    """生成符合 OpenAI 限制的英文字母显示名。"""
    from core.name_samples import random_display_name

    return random_display_name()


def _ensure_gmail_api_url_canonical_batch(
    job_id: int | None,
    current_batch_id: str | None,
    aliases_per_source: int = 12,
) -> str:
    """Give a Gmail API URL job one lazy canonical batch before claiming."""
    normalized = str(current_batch_id or "").strip()
    if normalized:
        return normalized

    from core.app_state_db import APP_STATE_DB_PATH
    from core.gmail_api_url_batch_store import GmailApiUrlBatchStore

    limit = max(1, min(12, int(aliases_per_source or 12)))
    batch_id = GmailApiUrlBatchStore(APP_STATE_DB_PATH).create_empty_batch(
        target_count=1,
        aliases_per_source=limit,
        desired_sources=1,
    )
    if not batch_id:
        raise RuntimeError("Gmail API URL batch creation returned an empty batch ID")
    if job_id is not None:
        job = db.get_job(int(job_id))
        if job is not None:
            provider_context = job.get("provider_context")
            if not isinstance(provider_context, dict):
                provider_context = {}
            provider_context = dict(provider_context)
            provider_context["gmail_api_url_batch_id"] = batch_id
            db.update_job(int(job_id), provider_context=provider_context)
        with _JOB_EMAIL_INPUTS_LOCK:
            current = _JOB_EMAIL_INPUTS.get(int(job_id))
            if current is not None:
                current["gmail_api_url_batch_id"] = batch_id
    return batch_id


def _assign_fresh_gmail_api_url_registration_batch(
    job: dict,
    *,
    force: bool = False,
) -> dict:
    """Give a Gmail registration retry its own lazy source budget when needed."""
    from core.app_state_db import APP_STATE_DB_PATH
    from core.gmail_api_url_batch_store import GmailApiUrlBatchStore

    source_context = job.get("provider_context")
    if not isinstance(source_context, dict):
        source_context = {}
    context = dict(source_context)
    store = GmailApiUrlBatchStore(APP_STATE_DB_PATH)
    current_batch_id = str(context.get("gmail_api_url_batch_id") or "").strip()
    if (
        not force
        and current_batch_id
        and not store.batch_status(current_batch_id)["exhausted_batch"]
    ):
        return job
    aliases_per_source = max(
        1,
        min(12, int(context.get("gmail_api_url_aliases_per_source") or 12)),
    )
    batch_id = store.create_empty_batch(
        target_count=1,
        aliases_per_source=aliases_per_source,
        desired_sources=1,
    )
    context.update(
        {
            "gmail_api_url_batch_id": batch_id,
            "gmail_api_url_target_count": 1,
            "gmail_api_url_source_count": 1,
            "gmail_api_url_lane_count": 1,
            "gmail_api_url_lane_id": 0,
        }
    )
    db.update_job(int(job["id"]), provider_context=context)
    updated = dict(job)
    updated["provider_context"] = context
    return updated


def _reattach_gmail_api_url_retry_alias(source: dict, job: dict) -> dict:
    """Gán alias cho retry theo vòng đời OTP của job gốc.

    - Job gốc đã nhận OTP từ code_url (context flag) → alias đã bị tiêu và
      gắn vào chuỗi job: retry dùng lại đúng alias đó (reactivate).
    - Job gốc chết trước khi nhận OTP → retry giữ nguyên batch gốc để runtime
      cấp một alias mới cho cùng record email; không mượn alias của job khác,
      không thuê email mới.
    - OpenAI đã từ chối/burn mailbox sau khi nhận OTP (unsupported/banned/…
      hoặc session terminal-timeout — account đã tạo phía server, đăng ký lại
      alias đó chắc chắn gặp "Failed to create account") hoặc code_url đã bị
      quarantine → retry nhận batch/alias mới, tuyệt không re-register alias
      đã dùng.
    """
    alias = str(source.get("email") or "").strip()
    source_context = source.get("provider_context")
    source_context = source_context if isinstance(source_context, dict) else {}
    otp_received = bool(source_context.get("gmail_api_url_otp_received"))
    error_text = str(source.get("error_message") or "")
    poisoned = _should_disable_failed_registration_email(error_text)
    # user_already_exists = alias này đã có account server-side (WARNING_BANNER
    # lần trước đã finalize chậm): đăng ký lại chắc chắn gặp lại lỗi — luôn
    # chuyển alias mới, nhưng root email vẫn tốt nên không disable root.
    alias_already_registered = (
        "user_already_exists" in error_text
        or "already exists for this email" in error_text
    )

    if not alias:
        return _assign_fresh_gmail_api_url_registration_batch(job)

    if otp_received and (poisoned or alias_already_registered):
        # OpenAI tự từ chối mailbox này sau khi đã nhận OTP → email khác.
        return _assign_fresh_gmail_api_url_registration_batch(job, force=True)

    if otp_received:
        from core.gmail_api_url_batch_coordinator import (
            reactivate_registration_assignment,
        )

        account = reactivate_registration_assignment(
            int(source["id"]),
            int(job["id"]),
            alias=alias,
        )
        if account is not None:
            db.update_job(int(job["id"]), email=account.email)
            updated = dict(job)
            updated["email"] = account.email
            return updated
        # Reactivate thất bại (alias đã tiêu hết…): giữ batch gốc, runtime
        # sẽ cấp alias kế tiếp của cùng record nếu còn slot.

    code_url = ""
    try:
        from core.app_state_db import APP_STATE_DB_PATH
        from core.gmail_api_url_batch_store import GmailApiUrlBatchStore

        found = GmailApiUrlBatchStore(APP_STATE_DB_PATH).find_item_by_alias(alias)
        if found:
            code_url = str(found[1] or "")
    except Exception:
        logger.debug("[Service] Không xác định được code_url của alias retry", exc_info=True)
    if code_url:
        from core.gmail_api_url_client import _runtime_store_path

        if db.is_gmail_api_url_code_url_failed(
            code_url,
            sqlite_path=_runtime_store_path(),
        ):
            return _assign_fresh_gmail_api_url_registration_batch(job, force=True)

    return job


def _prepare_registration_args(job_id: int | None = None) -> tuple[str, str, str]:
    """复用 CLI 的默认规则，为旧 Web 任务入口补齐注册参数。"""
    # 用模块属性读，支持 WebUI 热加载
    from config import email as _e
    from config import register as _r
    from core.email_provider import acquire_email, normalize_email_source
    from core.profile_utils import generate_random_birthday

    email = str(getattr(_r, "REGISTER_EMAIL", "") or "").strip()
    persisted_job = db.get_job(int(job_id)) if job_id is not None else None
    persisted_source = normalize_email_source(
        str((persisted_job or {}).get("email_source") or "")
    )
    persisted_email = str((persisted_job or {}).get("email") or "").strip()
    if persisted_source in {"otpmail", "gmail_api_url"} and persisted_email:
        # A retry/restart must reuse its assigned alias; calling pick_account()
        # here would silently move the job to the next alias/order, and for
        # Gmail API URL it would provision or even purchase a new source.
        email = persisted_email
    name = str(getattr(_r, "REGISTER_NAME", "") or "").strip()
    # WebUI/配置里有时会把空值存成 "-"，这不是合法 OpenAI 显示名，按空处理并自动生成
    if name in {"-", "—", "无", "空", "none", "None", "null", "NULL"}:
        name = ""

    if not name:
        # 手动模式也自动生成显示名，减少配置负担
        name = _random_display_name()

    birthday = generate_random_birthday()

    # 邮箱领取会把池状态置为 used，因此放在所有其他准备逻辑之后。
    if not email:
        if _e.USE_EMAIL_SERVICE:
            email_inputs = _get_job_email_inputs(job_id)
            acquire_kwargs = {"job_id": job_id}
            source = normalize_email_source(email_inputs["email_source"] or "") or None
            if source == "gmail_123452026":
                if email_inputs["gmail_batch_id"]:
                    acquire_kwargs["gmail_batch_id"] = email_inputs["gmail_batch_id"]
                else:
                    acquire_kwargs["gmail_cdks"] = email_inputs["gmail_cdks"]
                if email_inputs["gmail_routed_domains"]:
                    acquire_kwargs["gmail_routed_domains"] = email_inputs["gmail_routed_domains"]
            elif source == "gmail_api_url":
                # Multi-alias batch: mọi alias share code_url của email gốc.
                acquire_kwargs["gmail_api_url_batch_id"] = _ensure_gmail_api_url_canonical_batch(
                    job_id,
                    email_inputs.get("gmail_api_url_batch_id"),
                    int(email_inputs.get("gmail_api_url_aliases_per_source") or 12),
                )
                acquire_kwargs["gmail_api_url_aliases_per_source"] = int(
                    email_inputs.get("gmail_api_url_aliases_per_source") or 12
                )
            elif source == "paymesh":
                if email_inputs.get("paymesh_inventory_id"):
                    acquire_kwargs["paymesh_inventory_id"] = email_inputs["paymesh_inventory_id"]
                else:
                    acquire_kwargs["paymesh_cdks"] = email_inputs["paymesh_cdks"]
                if email_inputs["paymesh_routed_domains"]:
                    acquire_kwargs["paymesh_routed_domains"] = email_inputs["paymesh_routed_domains"]
            else:
                if email_inputs["gmail_batch_id"]:
                    acquire_kwargs["gmail_batch_id"] = email_inputs["gmail_batch_id"]
                    if email_inputs["gmail_routed_domains"]:
                        acquire_kwargs["gmail_routed_domains"] = email_inputs["gmail_routed_domains"]
                else:
                    acquire_kwargs["gmail_cdks"] = email_inputs["gmail_cdks"]
                if email_inputs.get("paymesh_inventory_id"):
                    acquire_kwargs["paymesh_inventory_id"] = email_inputs["paymesh_inventory_id"]
                else:
                    acquire_kwargs["paymesh_cdks"] = email_inputs["paymesh_cdks"]
            if source is not None:
                acquire_kwargs["email_source"] = source
            try:
                email = acquire_email(**acquire_kwargs)
            except Exception as exc:
                try:
                    _stop_registration_batch_on_provider_failure(job_id, exc)
                except Exception:
                    logger.exception(
                        "[Job %s] Failed to stop registration batch after provider failure",
                        job_id,
                    )
                raise
        else:
            raise RuntimeError(
                "手动模式未配置邮箱。请在 WebUI 配置页设置 REGISTER_EMAIL，"
                "或开启 USE_EMAIL_SERVICE 并从邮箱池领取。"
            )

    return email, name, birthday


def _is_terminal_provider_batch_error(error: object, *, email_source: str | None) -> bool:
    """Identify provider failures that make every job in this registration batch unusable."""
    from core.email_provider import normalize_email_source

    if normalize_email_source(str(email_source or "")) not in _PROVIDER_BATCH_STOP_SOURCES:
        return False
    messages: list[str] = []
    current: object | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        messages.append(str(current or "").casefold())
        # Typed provider errors carry machine-readable codes outside the
        # message text (BambooMMO resourceKey, OTPGmail error_code).
        messages.append(str(getattr(current, "error_code", "") or "").casefold())
        messages.append(str(getattr(current, "resource_key", "") or "").casefold())
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    message = " ".join(messages)
    return any(marker in message for marker in _PROVIDER_BATCH_STOP_MARKERS)


def _stop_registration_batch_on_provider_failure(
    job_id: int | None,
    error: object,
) -> dict[str, int | str | None]:
    """Stop the submitted registration batch after a terminal provider failure."""
    if job_id is None:
        return {"matched": 0, "cancelled": 0, "stopping": 0}
    current = db.get_job(int(job_id)) or {}
    if not _is_terminal_provider_batch_error(
        error,
        email_source=str(current.get("email_source") or ""),
    ):
        return {"matched": 0, "cancelled": 0, "stopping": 0}

    current_context = current.get("provider_context")
    current_context = current_context if isinstance(current_context, dict) else {}
    batch_id = str(current_context.get("registration_batch_id") or "").strip()
    lane_batch_id = str(current_context.get("gmail_api_url_batch_id") or "").strip()
    if not batch_id and not lane_batch_id:
        return {"matched": 0, "cancelled": 0, "stopping": 0}

    reason = f"邮箱供应商不可用，已停止本批任务: {str(error or '')[:240]}"
    cancelled = 0
    stopping = 0
    stopped = 0
    matched = 0
    now_iso = _local_now().isoformat(timespec="seconds")
    for job in db.list_jobs(limit=10_000):
        context = job.get("provider_context") if isinstance(job, dict) else {}
        context = context if isinstance(context, dict) else {}
        same_batch = batch_id and str(context.get("registration_batch_id") or "").strip() == batch_id
        same_lane = not batch_id and lane_batch_id and str(
            context.get("gmail_api_url_batch_id") or ""
        ).strip() == lane_batch_id
        if not (same_batch or same_lane):
            continue
        matched += 1
        target_id = int(job.get("id"))
        # The worker that observed the terminal provider response will finish
        # through its normal exception path and retain the provider reason.
        if target_id == int(job_id):
            continue
        # 2FA/Codex 补做任务不领取新邮箱（读的是账号已有 alias 的 OTP）：
        # 供应耗尽不会让它们失效，取消只会把已创建账号永远卡在 2FA pending。
        if str(job.get("retry_action") or "").strip().lower() in {"2fa", "codex"}:
            continue
        status = str(job.get("status") or "").strip().lower()
        if status == "pending":
            db.update_job(
                target_id,
                status="cancelled",
                error=reason,
                completed_at=now_iso,
            )
            cancelled += 1
        elif status == "running":
            with _STOP_LOCK:
                event = _STOP_EVENTS.get(target_id)
                active = target_id in _ACTIVE_JOBS
                if event is not None and active:
                    event.set()
            if event is not None and active:
                db.update_job(target_id, status="stopping", error=reason)
                stopping += 1
            else:
                with _STOP_LOCK:
                    _STOP_EVENTS.pop(target_id, None)
                    _ACTIVE_JOBS.discard(target_id)
                db.update_job(
                    target_id,
                    status="stopped",
                    error=reason,
                    completed_at=now_iso,
                )
                stopped += 1
    logger.error(
        "[Provider] Terminal provider failure stopped registration batch=%s lane=%s; "
        "matched=%s cancelled=%s stopping=%s stopped=%s reason=%s",
        batch_id or "-",
        lane_batch_id or "-",
        matched,
        cancelled,
        stopping,
        stopped,
        str(error or "")[:240],
    )
    return {
        "batch_id": batch_id or None,
        "lane_batch_id": lane_batch_id or None,
        "matched": matched,
        "cancelled": cancelled,
        "stopping": stopping,
        "stopped": stopped,
    }


def _release_unconsumed_job_email(
    email: str | None,
    reason: str,
    *,
    discard_on_failure: bool = False,
) -> bool:
    """任务结束时回收邮箱；真正注册失败时废弃 Gmail API alias。"""
    if not email:
        return False
    try:
        from core.email_provider import release_email_if_unconsumed

        return bool(release_email_if_unconsumed(
            email,
            note=f"任务未消耗，已自动回收: {reason[:180]}",
            discard_on_failure=discard_on_failure,
        ))
    except Exception:
        logger.exception("[Service] Không thu hồi được địa chỉ email chưa sử dụng: %s", email)
        return False


def quarantine_provider_lane(
    *,
    job_id: int | None,
    source: str,
    code_url: str,
    provider_batch_id: str | None = None,
    provider_lane_id: int | None = None,
    reason: str,
) -> dict[str, int | str | None]:
    """Retire a failed provider URL and stop jobs that could consume a replacement."""
    current = db.get_job(int(job_id)) if job_id is not None else None
    current = current or {}
    context = current.get("provider_context") if isinstance(current, dict) else {}
    if not isinstance(context, dict):
        context = {}

    from core.email_provider import normalize_email_source

    normalized_source = normalize_email_source(source or "")
    batch_id = str(
        provider_batch_id or context.get("gmail_api_url_batch_id") or ""
    ).strip()
    lane_value = provider_lane_id
    if lane_value is None:
        lane_value = context.get("proxy_lane_id")
    try:
        lane_id = int(lane_value) if lane_value is not None else None
    except (TypeError, ValueError):
        lane_id = None

    normalized_code_url = str(code_url or "").strip()
    provider_items = 0
    runtime_store = None
    affected_job_ids: set[str] = set()
    if normalized_source == "gmail_api_url" and normalized_code_url:
        from core.gmail_api_url_batch_store import GmailApiUrlBatchStore
        from core.gmail_api_url_client import _runtime_store_path

        runtime_store = GmailApiUrlBatchStore(_runtime_store_path())
        affected_job_ids.update(runtime_store.list_job_ids_for_code_url(normalized_code_url))
        affected_batches = set(runtime_store.list_batch_ids_for_code_urls({normalized_code_url}))
        source_slots = {
            batch: runtime_store.source_slots_for_code_url(
                batch,
                normalized_code_url,
                aliases_per_source=int(
                    (
                        runtime_store.batch_provision_plan(batch) or {}
                    ).get("aliases_per_source")
                    or 12
                ),
            )
            for batch in affected_batches
        }
        for job in db.list_jobs(limit=10_000):
            job_context = job.get("provider_context") if isinstance(job, dict) else {}
            if not isinstance(job_context, dict):
                continue
            job_batch = str(job_context.get("gmail_api_url_batch_id") or "").strip()
            if job_batch not in affected_batches:
                continue
            try:
                slot = int(job_context.get("gmail_api_url_source_slot"))
            except (TypeError, ValueError):
                if len(source_slots.get(job_batch, set())) == 1:
                    affected_job_ids.add(str(job.get("id") or ""))
                continue
            if slot in source_slots.get(job_batch, set()):
                affected_job_ids.add(str(job.get("id") or ""))
    if (
        normalized_source == "gmail_api_url"
        and normalized_code_url
    ):
        from core.gmail_api_url_client import _runtime_store_path, quarantine_code_url

        provider_items = int(
            quarantine_code_url(normalized_code_url, reason=str(reason or ""))
            or 0
        )
    else:
        logger.warning(
            "[Service] Không thể quarantine email lane: source=%s batch=%s lane=%s job=%s",
            normalized_source,
            batch_id or "-",
            lane_id if lane_id is not None else "-",
            job_id,
        )

    failed_sources = 0
    if normalized_source == "gmail_api_url" and normalized_code_url:
        runtime_path = _runtime_store_path()
        scope_kwargs = {}
        if runtime_path != getattr(db, "_DEFAULT_SQLITE_PATH", runtime_path):
            scope_kwargs["sqlite_path"] = runtime_path
        failed_sources = db.fail_gmail_api_url_sources_for_code_url(
            normalized_code_url,
            note=str(reason or ""),
            **scope_kwargs,
        )

    reason_text = f"邮箱来源已因 code_url 故障停止，取消同源任务: {str(reason or '')[:220]}"
    cancelled = 0
    stopping = 0
    stopped = 0
    now_iso = _local_now().isoformat(timespec="seconds")
    # Keep cancellation order deterministic for logs and persistence callbacks.
    for raw_job_id in sorted(
        affected_job_ids,
        key=lambda value: (0, int(value))
        if str(value).isdigit()
        else (1, str(value)),
    ):
        try:
            target_id = int(raw_job_id)
        except (TypeError, ValueError):
            continue
        if job_id is not None and target_id == int(job_id):
            continue
        target_job = db.get_job(target_id) or {}
        status = str(target_job.get("status") or "").strip().lower()
        if status == "pending":
            target_context = target_job.get("provider_context")
            target_context = target_context if isinstance(target_context, dict) else {}
            target_batch_id = str(target_context.get("gmail_api_url_batch_id") or "").strip()
            if target_batch_id:
                try:
                    runtime_store.cancel_waiter(
                        target_batch_id,
                        str(target_id),
                        reason_text,
                    )
                except Exception:
                    # A worker may fail before persisting its waiter.  The job
                    # state still must be cancelled so it cannot acquire mail.
                    logger.debug(
                        "[Service] Gmail waiter already absent for cancelled job #%s",
                        target_id,
                        exc_info=True,
                    )
            db.update_job(
                target_id,
                status="cancelled",
                error=reason_text,
                completed_at=now_iso,
            )
            cancelled += 1
        elif status == "running":
            with _STOP_LOCK:
                event = _STOP_EVENTS.get(target_id)
                active = target_id in _ACTIVE_JOBS
                if event is not None and active:
                    event.set()
            if event is not None and active:
                db.update_job(target_id, status="stopping", error=reason_text)
                stopping += 1
            else:
                db.update_job(
                    target_id,
                    status="stopped",
                    error=reason_text,
                    completed_at=now_iso,
                )
                stopped += 1

    logger.warning(
        "[Service] Quarantined provider source: source=%s batch=%s lane=%s provider_items=%s "
        "failed_sources=%s affected_jobs=%s cancelled=%s stopping=%s stopped=%s reason=%s",
        normalized_source,
        batch_id or "-",
        lane_id if lane_id is not None else "-",
        provider_items,
        failed_sources,
        len(affected_job_ids),
        cancelled,
        stopping,
        stopped,
        str(reason or "")[:180],
    )
    return {
        "source": normalized_source,
        "batch_id": batch_id or None,
        "lane_id": lane_id,
        "provider_items": provider_items,
        "failed_sources": failed_sources,
        "cancelled": cancelled,
        "stopping": stopping,
        "stopped": stopped,
        "affected_jobs": len(affected_job_ids),
    }


def _consume_recoverable_twofa_assignment(email: str | None, reason: str) -> bool:
    """消费已创建账号的邮箱 alias，同时释放其 provider lane。"""
    if not email:
        return False
    try:
        from core.email_provider import mark_email_consumed, resolve_email_source

        source = resolve_email_source(email)
        if source not in {"gmail_api_url", "automated_email_api", "otpmail", "bamboommo"}:
            return False
        changed = bool(mark_email_consumed(email))
        if changed:
            logger.info(
                "[Service] Đã đánh dấu phân bổ email của tài khoản có thể khôi phục bằng 2FA là đã dùng trong bản ghi assignment: source=%s email=%s reason=%s",
                source,
                email,
                reason[:180],
            )
        else:
            logger.warning(
                "[Service] Đánh dấu đã dùng cho phân bổ email của tài khoản có thể khôi phục bằng 2FA trong bản ghi assignment không làm đổi trạng thái: source=%s email=%s",
                source,
                email,
            )
        return changed
    except Exception:
        logger.exception("[Service] Đánh dấu đã dùng cho phân bổ email của tài khoản có thể khôi phục bằng 2FA trong bản ghi assignment không thành công: %s", email)
        return False




def _is_final_session_access_token_timeout(error: object) -> bool:
    """
    识别注册最后一步已经返回 /api/auth/session 200 但没有 accessToken 的失败。
    这种邮箱后续继续注册通常会卡在同一状态，按要求直接停用邮箱池条目。
    """
    text = str(error or "")
    if not text:
        return False
    return (
        "等待 /api/auth/session accessToken 超时" in text
        and "WARNING_BANNER" in text
        and "'_http_status': 200" in text
    )


def _should_disable_failed_registration_email(error: object) -> bool:
    """需要直接停用邮箱的注册失败类型。"""
    text = str(error or "")
    if not text:
        return False
    unsupported_email = "about-you 提交失败" in text and any(marker in text.lower() for marker in (
        "this email is not supported",
        "email is not supported",
        "email address is not supported",
        "email domain is not supported",
        "unsupported email",
        "email not supported",
        "email is unsupported",
        "email isn't supported",
    ))
    return (
        unsupported_email
        or is_account_unusable_failure(text)
        or _is_final_session_access_token_timeout(text)
        or "邮箱提交后进入登录密码页" in text
        or "auth.openai.com/log-in/password" in text
        or "/log-in/password" in text
    )


def _disable_job_email(email: str | None, reason: str) -> bool:
    """把本次任务邮箱停用，避免后续再次领取。"""
    if not email:
        return False
    try:
        from core.email_provider import release_email

        source = release_email(email, status="disabled", note=f"自动停用: {reason[:180]}")
        logger.warning("[Service] Đã tự động vô hiệu hóa địa chỉ email: source=%s email=%s reason=%s", source, email, reason[:220])
        return True
    except Exception:
        logger.exception("[Service] Không thể tự động vô hiệu hóa địa chỉ email: %s", email)
        return False


def _normalize_workers(max_workers: int | None) -> int:
    if max_workers is None:
        return _DEFAULT_MAX_WORKERS
    try:
        value = int(max_workers)
    except (TypeError, ValueError):
        value = _DEFAULT_MAX_WORKERS
    return max(_MIN_MAX_WORKERS, min(_MAX_MAX_WORKERS, value))


def effective_registration_workers(max_workers: int | None) -> int:
    """Return the worker count unless the active network rotates system-wide."""
    requested = _normalize_workers(max_workers)

    from config import nordvpn as _nordvpn_cfg

    try:
        rotate_interval = int(
            getattr(_nordvpn_cfg, "NORDVPN_AUTO_ROTATE_INTERVAL", 0) or 0
        )
    except (TypeError, ValueError):
        rotate_interval = 0
    rotation_enabled = (
        bool(getattr(_nordvpn_cfg, "NORDVPN_ENABLED", False))
        and bool(getattr(_nordvpn_cfg, "NORDVPN_AUTO_ROTATE_ENABLED", False))
        and rotate_interval > 0
    )
    from core.nordvpn_wireguard import is_per_profile_proxy_enabled

    if rotation_enabled and is_per_profile_proxy_enabled():
        rotation_enabled = False
    if rotation_enabled:
        if requested != 1:
            logger.info(
                "[Service] NordVPN auto-rotation dùng IP chung toàn hệ thống nên số IP，workers giảm từ %s xuống còn 1",
                requested,
            )
        return 1
    return requested


def get_executor(max_workers: int | None = None) -> ThreadPoolExecutor:
    """返回注册线程池。

    旧逻辑只在首次创建线程池时使用 max_workers，后续 WebUI 改线程数再提交仍会复用
    上一次的池。这里改成：每次传入的 max_workers 和当前池不一致时，立即创建新池供
    新提交任务使用；旧池不接收新任务，但会继续把已经排队/运行的任务跑完。
    """
    global _executor, _executor_workers, _executor_generation
    requested_workers = _normalize_workers(max_workers) if max_workers is not None else _executor_workers
    with _executor_lock:
        if _executor is None or requested_workers != _executor_workers:
            old_executor = _executor
            if old_executor is not None:
                # 不取消旧池里已提交的任务，只是不再往旧池追加新任务。
                old_executor.shutdown(wait=False, cancel_futures=False)
                _retired_executors.append(old_executor)
                logger.info(
                    "[Service] Số workers của nhóm luồng đăng ký đổi từ %s thành %s；nhóm cũ tiếp tục xử lý các tác vụ đã xếp hàng",
                    _executor_workers,
                    requested_workers,
                )
            _executor_workers = requested_workers
            _executor_generation += 1
            _executor = ThreadPoolExecutor(
                max_workers=requested_workers,
                thread_name_prefix=f"reg-worker-{_executor_generation}",
            )
    return _executor


def get_executor_workers() -> int:
    """当前新提交注册任务会使用的线程数。"""
    with _executor_lock:
        return _executor_workers


def get_twofa_executor() -> ThreadPoolExecutor:
    """2FA 补做专用单线程池。

    2FA 补做不领取新邮箱供应；若 submit 进注册线程池，会排在整条注册 lane
    后面（批量 12 任务时账号要挂到批末才补上 2FA），批停止时还可能被一起
    取消。串行单线程即可：2FA 是独立浏览器任务，也不宜与注册并发过多。
    """
    global _twofa_executor
    with _executor_lock:
        if _twofa_executor is None:
            _twofa_executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="twofa-worker",
            )
    return _twofa_executor


def shutdown_executor(wait: bool = True) -> None:
    global _executor, _twofa_executor
    with _executor_lock:
        executors = []
        if _executor is not None:
            executors.append(_executor)
            _executor = None
        if _twofa_executor is not None:
            executors.append(_twofa_executor)
            _twofa_executor = None
        executors.extend(_retired_executors)
        _retired_executors.clear()
    for ex in executors:
        ex.shutdown(wait=wait, cancel_futures=False)


def reconcile_interrupted_registration_jobs() -> dict[str, int]:
    """Close registration state left behind by a previous WebUI process."""
    if _ACTIVE_JOBS:
        return {
            "stopped_jobs": 0,
            "failed_gmail_assignments": 0,
            "completed_gmail_assignments": 0,
        }

    from core.app_state_db import APP_STATE_DB_PATH
    from core.gmail_api_url_batch_store import GmailApiUrlBatchStore

    result = {
        "stopped_jobs": 0,
        "failed_gmail_assignments": 0,
        "completed_gmail_assignments": 0,
    }
    now_iso = _local_now().isoformat(timespec="seconds")
    jobs = db.list_jobs(limit=10_000)
    gmail_store = GmailApiUrlBatchStore(APP_STATE_DB_PATH)
    for job in jobs:
        job_id = int(job["id"])
        status = str(job.get("status") or "")
        canonical_assignment = gmail_store.find_active_assignment_for_job(str(job_id))
        active_assignment = canonical_assignment is not None
        account = _account_for_job(job) if status in {"running", "stopping"} or active_assignment else None
        if status in {"running", "stopping"}:
            db.update_job(
                job_id,
                status="stopped",
                completed_at=now_iso,
                error="WebUI đã khởi động lại trước khi worker hoàn tất",
            )
            result["stopped_jobs"] += 1

        if not active_assignment:
            if (
                status in {"running", "stopping"}
                and account is None
                and str(job.get("email_source") or "").strip().lower()
                in {"gmail_api_url", "outlook", "generic_api", "cloudflare_domain"}
            ):
                _release_unconsumed_job_email(
                    str(job.get("email") or "").strip() or None,
                    "WebUI restarted before registration completed",
                )
            continue
        if account is not None:
            changed = gmail_store.complete(canonical_assignment.assignment_id)
            if changed:
                result["completed_gmail_assignments"] += 1
        elif canonical_assignment is not None:
            changed = gmail_store.discard(
                canonical_assignment.assignment_id,
                reason="WebUI restarted before registration completed",
            )
            if changed:
                result["failed_gmail_assignments"] += 1
    return result


def nordvpn_rotation_status() -> dict:
    """Return the current automatic-rotation and registration-gate state."""
    from core.nordvpn_cli import rotation_status_detail

    barrier = _MAINTENANCE_BARRIER.status()
    detail = rotation_status_detail()
    return {
        "rotation_pending": bool(_rotation_pending),
        "rotation_in_progress": _ROTATION_LOCK.locked(),
        "rotation_error": detail.get("error"),
        "rotation_detail": detail.get("detail"),
        "gate_state": barrier["state"],
        "waiting_jobs": barrier["waiting_count"],
        "active_jobs": barrier["active_count"],
        "last_outcome": barrier["last_outcome"],
    }


def retry_pending_nordvpn_rotation() -> dict:
    """Retry a failed automatic rotation and reopen the registration gate on success."""
    global _rotation_pending
    if not _rotation_pending:
        return {"ok": False, "error": "当前没有待重试的 NordVPN 自动轮换", "status": 409}
    if not _ROTATION_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "NordVPN 自动轮换正在执行，请稍候", "status": 409}
    try:
        barrier_status = _MAINTENANCE_BARRIER.status()
        if barrier_status["active_count"]:
            return {"ok": False, "error": "仍有注册任务运行，暂不能重试 NordVPN 轮换", "status": 409}
        from core.nordvpn_cli import execute_rotation, rotation_status_detail
        if not _MAINTENANCE_BARRIER.retry_rotation(execute_rotation):
            reason = (
                rotation_status_detail().get("error")
                or "rotation callback returned false without a diagnostic reason"
            )
            return {
                "ok": False,
                "error": f"NordVPN 轮换失败：{reason}；注册队列继续保持暂停",
                "status": 503,
            }
        _rotation_pending = False
        return {"ok": True, "message": "NordVPN 轮换成功，注册队列已恢复"}
    except Exception as exc:
        logger.exception("[Service] retry NordVPN rotation không thành công")
        return {
            "ok": False,
            "error": f"NordVPN 轮换重试异常：{type(exc).__name__}: {exc}",
            "status": 500,
        }
    finally:
        _ROTATION_LOCK.release()


# ============================================================
# 单任务执行：日志重定向到任务专属文件
# ============================================================

class _JobLogContext:
    """让本线程的根 logger 多一个 FileHandler，结束后移除。"""

    def __init__(self, log_path: str):
        self.log_path = log_path
        self.handler: logging.FileHandler | None = None

    def __enter__(self):
        Path(self.log_path).parent.mkdir(parents=True, exist_ok=True)
        self.handler = logging.FileHandler(self.log_path, encoding="utf-8")
        self.handler.setLevel(logging.INFO)
        self.handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s",
            datefmt="%H:%M:%S",
        ))
        # 仅给本线程过滤 —— 用 thread name 做区分，避免污染其他任务的日志
        thread_name = threading.current_thread().name
        self.handler.addFilter(lambda r: r.threadName == thread_name)

        # Ensure root logger is configured and at INFO level
        root_logger = logging.getLogger()
        if root_logger.level == logging.NOTSET or root_logger.level > logging.INFO:
            root_logger.setLevel(logging.INFO)

        root_logger.addHandler(self.handler)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.handler is not None:
            self.handler.flush()
            self.handler.close()
            logging.getLogger().removeHandler(self.handler)


def _registration_auto_retry_limit() -> int:
    """Read the live retry limit while keeping a hard operational bound."""
    from config import register as _register_cfg

    try:
        configured = int(getattr(_register_cfg, "REGISTRATION_AUTO_RETRY_ATTEMPTS", 1) or 0)
    except (TypeError, ValueError):
        configured = 1
    return min(3, max(0, configured))


def _queue_transient_registration_retry(job_id: int, error: object) -> dict | None:
    """Queue a fresh registration job only after a terminal failed job is durable."""
    if is_stop_requested(job_id):
        return None
    source = db.get_job(job_id)
    if source is None or source.get("status") != "failed" or _account_for_job(source):
        return None

    from core.registration_retry_policy import should_auto_retry_registration_failure

    if not should_auto_retry_registration_failure(
        error,
        email_source=str(source.get("email_source") or ""),
        retry_attempt=int(source.get("retry_attempt") or 0),
        max_attempts=_registration_auto_retry_limit(),
    ):
        return None

    result = retry_job(job_id)
    if result.get("ok"):
        next_job = (result.get("job") or {}).get("id")
        logger.warning(
            "[Job %s] Đăng ký gặp lỗi tạm thời，đã tạo tác vụ mới #%s: %s",
            job_id,
            next_job,
            str(error)[:180],
        )
    else:
        logger.warning(
            "[Job %s] Đăng ký gặp lỗi tạm thời，nhưng chưa tạo lượt thử lại tự động: %s",
            job_id,
            str(result.get("error") or "unknown")[:180],
        )
    return result


def _registration_cleanup_allows_retry(job_id: int, cleanup_succeeded: bool) -> bool:
    """Confirm a URL-backed Gmail assignment is terminal before retrying."""
    if cleanup_succeeded:
        return True
    source = db.get_job(job_id) or {}
    email_source = str(source.get("email_source") or "").strip().lower()
    if email_source == "gmail_api_url":
        try:
            from core.gmail_api_url_client import has_active_batch_assignment

            return not has_active_batch_assignment(job_id)
        except Exception:
            logger.exception("[Job %s] Không thể xác nhận Gmail API URL assignment đã ở trạng thái kết thúc hay chưa", job_id)
            return False
    if email_source in {"otpmail", "bamboommo"}:
        # OTPGmail cancellation is handled by release_email_if_unconsumed;
        # once that local cleanup returns, a fresh order is safe to request.
        return cleanup_succeeded
    return False


def _email_provider_registration_lock(email: str, *, otpmail_order_id: str | None = None):
    """Serialize registrations sharing one provider mailbox or OTP order."""
    from core.email_provider import _active_job_email_source

    active_source = _active_job_email_source(email)
    if active_source == "otpmail":
        from core.otpgmail_client import get_account_context as get_otpmail_context
        from core.otpgmail_client import registration_order_lock

        context = (
            get_otpmail_context(email, order_id=otpmail_order_id)
            if otpmail_order_id
            else get_otpmail_context(email)
        )
        if context is not None:
            return registration_order_lock(email, order_id=otpmail_order_id)

    from core.automated_email_api_client import (
        get_account_context,
        registration_mailbox_lock,
    )

    if get_account_context(email) is not None:
        return registration_mailbox_lock(email)
    from core.otpgmail_client import get_account_context as get_otpmail_context
    from core.otpgmail_client import registration_order_lock

    if get_otpmail_context(email) is not None:
        return registration_order_lock(email, order_id=otpmail_order_id)
    from core.bamboommo_client import get_account_context as get_bamboommo_context
    from core.bamboommo_client import registration_rental_lock

    if get_bamboommo_context(email) is not None:
        return registration_rental_lock(email)
    return None


def _automated_email_api_registration_lock(email: str):
    """Backward-compatible helper for callers that only expect Automated Email API."""
    from core.automated_email_api_client import get_account_context

    if get_account_context(email) is None:
        return None
    from core.automated_email_api_client import registration_mailbox_lock

    return registration_mailbox_lock(email)


def _queue_twofa_auto_requeue(job_id: int) -> dict | None:
    """账号已保存但 2FA 未完成时，自动入队一次有界的 2FA 补做任务。

    retry_job 会按 get_retry_info 路由到 action="2fa"（job_type=twofa_retry），
    走 TWOFA_RETRY 代理 scope（新 IP、新浏览器），且 create_retry_job 自带
    同链路去重；2FA 补做任务自身失败不会再触发本函数（一次注册结果只补一次）。
    操作员已请求停止时不入队——不能把用户刚取消的工作复活成浏览器任务。
    """
    if is_stop_requested(job_id):
        return None
    result = retry_job(job_id)
    if result.get("ok") and result.get("created"):
        logger.warning(
            "[Job %s] 2FA chưa hoàn tất nhưng đã lưu tài khoản，đã tự động xếp hàng tác vụ hoàn tất #%s",
            job_id,
            (result.get("job") or {}).get("id"),
        )
    elif not result.get("ok"):
        logger.warning(
            "[Job %s] 2FA Chưa xếp hàng tác vụ hoàn tất tự động: %s",
            job_id,
            str(result.get("error") or "unknown")[:180],
        )
    return result


def _registration_force_refresh_proxy(job: dict) -> bool:
    """重试任务必须换新出口 IP：失败往往因为当前 IP 已被网关标记，
    复用缓存 IP 只会把同样的失败原样再跑一遍。普通任务按全局配置。"""
    if int(job.get("retry_attempt") or 0) > 0 or job.get("parent_job_id") is not None:
        return True
    from config import proxy as _proxy_cfg

    return bool(getattr(_proxy_cfg, "ROTATING_PROXY_ONE_ACCOUNT_PER_IP", False))


# Lỗi hạ tầng xảy ra TRƯỚC khi registration bắt đầu (chưa mở browser, chưa
# đọc OTP): alias chưa tiêu hao, phải recycle thay vì đốt.
_PROXY_INFRA_ERROR_MARKERS = (
    "RotatingProxyError",
    "Roxy 创建环境连续失败",
    "RoxyBrowserClientError",
    # Mọi lỗi Roxy API tầng create/open (vd "Roxy API 返回失败 POST
    # /browser/create: timeout of 15000ms exceeded") — chưa đụng registration.
    "Roxy API 返回失败",
    "Roxy API 请求失败",
)


def _is_proxy_infra_failure(error_text: object) -> bool:
    text = str(error_text or "")
    return any(marker in text for marker in _PROXY_INFRA_ERROR_MARKERS)


def _run_one_job(job_id: int, log_file: str) -> None:
    """单任务入口（线程池里跑这个）。"""
    log_logger = logging.getLogger(__name__)
    if not _activate_job(job_id):
        log_logger.info(f"[Job {job_id}] Bị chặn do bảo trì，bỏ qua thực thi")
        _notify_sub2api_automation_job(job_id)
        return


    # 取消检查：用户可能在任务排队期间点了"取消排队"，把 status 改成了 cancelled。
    # 因为 Future 已经 submit 进线程池无法撤回，只能在真正执行前自检一下，跳过 cancelled 的。
    current = db.get_job(job_id)
    if not current:
        log_logger.info(f"[Job {job_id}] Bản ghi tác vụ đã bị xóa，bỏ qua thực thi")
        _deactivate_job(job_id)
        _notify_sub2api_automation_job(job_id)
        return
    if current.get("status") == "cancelled":
        log_logger.info(f"[Job {job_id}] Người dùng đã hủy，bỏ qua thực thi")
        _deactivate_job(job_id)
        _notify_sub2api_automation_job(job_id)
        return
    if current.get("job_type") == "local_test":
        db.update_job(
            job_id,
            status="cancelled",
            error="本地测试功能已移除",
            completed_at=_local_now().isoformat(timespec="seconds"),
        )
        log_logger.info(f"[Job {job_id}] Đã hủy tác vụ kiểm thử cục bộ không còn được hỗ trợ")
        _deactivate_job(job_id)
        _notify_sub2api_automation_job(job_id)
        return

    db.update_job(job_id, status="running", started_at=_local_now().isoformat(timespec="seconds"))

    email: str | None = None
    mailbox_lock = None
    mailbox_lock_acquired = False
    try:
        with _JobLogContext(log_file):
            from main import run_registration
            log_logger.info(f"[Job {job_id}] Bắt đầu tác vụ đăng ký")
            email, name, birthday = _prepare_registration_args(job_id=job_id)
            provider_context = dict(current.get("provider_context") or {})
            from core.email_provider import normalize_email_source

            normalized_job_source = normalize_email_source(
                str(current.get("email_source") or "")
            )
            provider_context = _persist_otpmail_job_context(
                job_id,
                email,
                provider_context,
            )
            db.update_job(job_id, email=email, provider_context=provider_context)
            mailbox_lock = _email_provider_registration_lock(
                email,
                otpmail_order_id=provider_context.get("otpmail_order_id"),
            )
            if mailbox_lock is not None:
                mailbox_lock.acquire()
                mailbox_lock_acquired = True
            check_stop_requested()
            proxy_lane_id = provider_context.get("proxy_lane_id")
            result = run_registration(
                email=email,
                name=name,
                birthday=birthday,
                proxy_lane_id=proxy_lane_id,
                lease_owner_id=f"registration-job:{job_id}",
                force_refresh_proxy=_registration_force_refresh_proxy(current),
            )
            if is_stop_requested(job_id):
                result_dict = result if isinstance(result, dict) else {}
                recoverable_twofa = bool(
                    result_dict.get("account_id")
                    and str(result_dict.get("twofa_status") or "").lower() in {"pending", "failed"}
                )
                if recoverable_twofa:
                    _consume_recoverable_twofa_assignment(
                        email,
                        str(result_dict.get("error") or "用户手动停止"),
                    )
                else:
                    _release_unconsumed_job_email(email, "用户手动停止")
                db.update_job(
                    job_id,
                    status="stopped",
                    email=(
                        email
                        if normalized_job_source == "otpmail"
                        else result_dict.get("email") or email
                    ),
                    account_id=result_dict.get("account_id") if recoverable_twofa else None,
                    error="用户手动停止",
                    completed_at=_local_now().isoformat(timespec="seconds"),
                )
                log_logger.warning(f"[Job {job_id}] Đã dừng theo yêu cầu của người dùng")
                return
            if isinstance(result, dict) and result.get("success"):
                try:
                    from core.email_provider import (
                        mark_email_consumed,
                        resolve_email_source,
                    )

                    if resolve_email_source(email or "") in {"gmail_api_url", "automated_email_api", "otpmail", "bamboommo"}:
                        mark_email_consumed(email or "")
                except Exception:
                    logger.exception("[Job %s] consume Gmail API alias after success failed", job_id)
                db.update_job(
                    job_id,
                    status="success",
                    email=(
                        email
                        if normalized_job_source == "otpmail"
                        else result.get("email")
                    ),
                    account_id=result.get("account_id"),
                    network_identity=result.get("network_identity"),
                    completed_at=_local_now().isoformat(timespec="seconds"),
                )
                log_logger.info(f"[Job {job_id}] Thành công: {result.get('email')}")
                # NordVPN auto IP rotation counter
                try:
                    from core.nordvpn_cli import notify_registration_success
                    if notify_registration_success():
                        global _rotation_pending
                        _rotation_pending = True
                        log_logger.info(
                            "[Job %d] Đã đánh dấu rotation pending；sẽ chặn tác vụ mới sau khi tác vụ hiện tại kết thúc qua gate",
                            job_id,
                        )
                except Exception:
                    log_logger.debug(
                        "[Job %d] NordVPN Đã bỏ qua kiểm tra luân chuyển",
                        job_id, exc_info=True,
                    )
            else:
                # 注意：失败也可能伴随 account_id（如 Codex 失败但账号已注册成功）
                err = (result or {}).get("error") if isinstance(result, dict) else "unknown"
                result_email = (result or {}).get("email") if isinstance(result, dict) else None
                db.update_job(
                    job_id,
                    status="failed",
                    email=(
                        email
                        if normalized_job_source == "otpmail"
                        else result_email
                    ),
                    account_id=(result or {}).get("account_id") if isinstance(result, dict) else None,
                    network_identity=(result or {}).get("network_identity") if isinstance(result, dict) else None,
                    error=str(err)[:500],
                    completed_at=_local_now().isoformat(timespec="seconds"),
                )
                # OTPGmail drivers may report the parent/query mailbox in
                # their result.  Cleanup must retain the alias assigned to
                # this job so release/consume resolves the persisted order,
                # never a different order inferred from the result mailbox.
                email_to_handle = (
                    email
                    if normalized_job_source == "otpmail"
                    else str(result_email or email or "").strip()
                )
                recoverable_twofa = bool(
                    (result or {}).get("account_id")
                    and str((result or {}).get("twofa_status") or "").lower() in {"pending", "failed"}
                ) if isinstance(result, dict) else False
                alias_discarded = False
                if not recoverable_twofa and _should_disable_failed_registration_email(err):
                    _disable_job_email(email_to_handle, str(err))
                elif not recoverable_twofa:
                    alias_discarded = _release_unconsumed_job_email(
                        email_to_handle,
                        str(err),
                        discard_on_failure=not _is_proxy_infra_failure(err),
                    )
                elif email_to_handle:
                    _consume_recoverable_twofa_assignment(email_to_handle, str(err))
                    log_logger.info(
                        "[Job %s] Đã lưu tài khoản ở trạng thái có thể hoàn tất 2FA sau khi khôi phục，đã ghi nhận sử dụng alias lần này và giải phóng lane: account_id=%s",
                        job_id,
                        (result or {}).get("account_id"),
                    )
                if recoverable_twofa:
                    _queue_twofa_auto_requeue(job_id)
                elif _registration_cleanup_allows_retry(job_id, alias_discarded):
                    _queue_transient_registration_retry(job_id, err)
                log_logger.error(f"[Job {job_id}] Thất bại: {err}")
    except StopRequested as exc:
        linked_account = _account_for_job(db.get_job(job_id) or {})
        recoverable_twofa = bool(
            linked_account
            and str(linked_account.get("twofa_status") or "").lower() in {"pending", "failed"}
        )
        if not recoverable_twofa:
            _release_unconsumed_job_email(email, str(exc))
        elif email:
            _consume_recoverable_twofa_assignment(email, str(exc))
        log_logger.warning(f"[Job {job_id}] Đã dừng: {exc}")
        db.update_job(
            job_id,
            status="stopped",
            email=email,
            account_id=(linked_account or {}).get("id") if recoverable_twofa else None,
            error="用户手动停止",
            completed_at=_local_now().isoformat(timespec="seconds"),
        )
    except Exception as exc:
        err_text = f"{type(exc).__name__}: {exc}"
        linked_account = _account_for_job(db.get_job(job_id) or {})
        recoverable_twofa = bool(
            linked_account
            and str(linked_account.get("twofa_status") or "").lower() in {"pending", "failed"}
        )
        alias_discarded = False
        if not recoverable_twofa and _should_disable_failed_registration_email(err_text):
            _disable_job_email(email, err_text)
        elif not recoverable_twofa:
            alias_discarded = _release_unconsumed_job_email(
                email,
                err_text,
                discard_on_failure=(
                    not is_stop_requested(job_id) and not _is_proxy_infra_failure(err_text)
                ),
            )
        elif email:
            _consume_recoverable_twofa_assignment(email, err_text)
        if is_stop_requested(job_id):
            log_logger.warning(f"[Job {job_id}] Bắt gặp ngoại lệ khi đang dừng，xử lý như yêu cầu dừng: {type(exc).__name__}: {exc}")
            db.update_job(
                job_id,
                status="stopped",
                email=email,
                account_id=(linked_account or {}).get("id") if recoverable_twofa else None,
                error="用户手动停止",
                completed_at=_local_now().isoformat(timespec="seconds"),
            )
            return
        log_logger.exception(f"[Job {job_id}] Ngoại lệ")
        db.update_job(
            job_id,
            status="failed",
            email=email,
            account_id=(linked_account or {}).get("id") if recoverable_twofa else None,
            error=f"{type(exc).__name__}: {exc}"[:500],
            completed_at=_local_now().isoformat(timespec="seconds"),
        )
        if recoverable_twofa:
            _queue_twofa_auto_requeue(job_id)
        elif _registration_cleanup_allows_retry(job_id, alias_discarded):
            _queue_transient_registration_retry(job_id, err_text)
    finally:
        if mailbox_lock_acquired:
            mailbox_lock.release()
        _deactivate_job(job_id)
        _notify_sub2api_automation_job(job_id)


def _plan_gmail_api_url_lanes(
    job_count: int,
    lane_count: int,
    aliases_per_source: int,
) -> tuple[list[list[int]], list[int]]:
    """Group registration positions into source lanes without splitting a source."""
    total = int(job_count)
    lanes = int(lane_count)
    capacity = max(1, min(12, int(aliases_per_source or 12)))
    if total < 1 or lanes < 1:
        raise ValueError("Gmail API URL lane plan requires positive counts")

    source_count = (total + capacity - 1) // capacity
    positions_by_lane = [[] for _ in range(lanes)]
    sources_by_lane = [0 for _ in range(lanes)]
    next_position = 0
    remaining = total
    for source_index in range(source_count):
        lane_id = source_index % lanes
        source_jobs = min(capacity, remaining)
        positions_by_lane[lane_id].extend(
            range(next_position, next_position + source_jobs)
        )
        sources_by_lane[lane_id] += 1
        next_position += source_jobs
        remaining -= source_jobs
    return positions_by_lane, sources_by_lane


def _run_gmail_api_url_lane(lane_jobs: list[tuple[int, str]]) -> None:
    """Run one Gmail source lane in order so aliases never overlap in a lane."""
    for job_id, log_file in lane_jobs:
        _run_one_job(int(job_id), str(log_file))


def _notify_sub2api_automation_job(job_id: int) -> None:
    """Notify sub2api after an automation-owned job reaches a terminal state."""
    try:
        from core.sub2api_automation import notify_job_completion

        notify_job_completion(job_id)
    except Exception:
        logger.exception("[Job %s] sub2api automation callback failed", job_id)


def _run_twofa_retry_job(
    job_id: int,
    log_file: str,
    email: str,
    account_id: int,
    proxy_lane_id: int | None = None,
    expected_generation: object = _TWOFA_GENERATION_UNSET,
    expected_credential_generation: object = _TWOFA_GENERATION_UNSET,
) -> None:
    """重新登录已有账号并补做 2FA，不进入完整注册流程。"""
    if not _activate_job(job_id):
        return
    current = db.get_job(job_id)
    if not current or current.get("status") == "cancelled":
        _deactivate_job(job_id)
        return
    db.update_job(job_id, status="running", started_at=_local_now().isoformat(timespec="seconds"))
    try:
        account = db.get_account(account_id)
        if not account:
            raise RuntimeError("目标账号不存在，无法补做 2FA")
        if str(account.get("email") or "").strip().casefold() != email.strip().casefold():
            raise RuntimeError("目标账号邮箱已变化，无法补做 2FA")
        retry_kwargs = {"proxy_lane_id": proxy_lane_id}
        if expected_generation is not _TWOFA_GENERATION_UNSET:
            retry_kwargs["expected_generation"] = expected_generation
        if expected_credential_generation is not _TWOFA_GENERATION_UNSET:
            retry_kwargs["expected_credential_generation"] = expected_credential_generation
        with _JobLogContext(log_file):
            result = _run_configured_twofa_retry(account, **retry_kwargs)
        now_iso = _local_now().isoformat(timespec="seconds")
        if result.get("partial_success"):
            db.update_job(
                job_id,
                status="partial_success",
                email=email,
                account_id=account_id,
                error=str(result.get("message") or "2FA 已保存，但本地导出或最终确认失败，请人工核对")[:500],
                completed_at=now_iso,
            )
        elif is_stop_requested(job_id):
            db.update_job(
                job_id,
                status="stopped",
                email=email,
                account_id=account_id,
                error="用户手动停止",
                completed_at=now_iso,
            )
        elif result.get("ok"):
            db.update_job(
                job_id,
                status="success",
                email=email,
                account_id=account_id,
                completed_at=now_iso,
            )
        else:
            db.update_job(
                job_id,
                status="failed",
                email=email,
                account_id=account_id,
                error=str(result.get("message") or "2FA 补做失败")[:500],
                completed_at=now_iso,
            )
    except Exception as exc:  # noqa: BLE001 - keep job state terminal without leaking exception details.
        db.update_job(
            job_id,
            status="failed",
            email=email,
            account_id=account_id,
            error=f"2FA retry job failed ({type(exc).__name__}); manual review required",
            completed_at=_local_now().isoformat(timespec="seconds"),
        )
        logger.error("[Job %s] 2FA retry job failed: %s", job_id, type(exc).__name__)
    finally:
        _deactivate_job(job_id)


def _run_codex_retry_job(
    job_id: int,
    log_file: str,
    email: str,
    account_id: int,
    proxy_lane_id: int | None = None,
) -> None:
    """把 Codex 补跑作为标准任务执行，并复用任务状态、日志和停止入口。"""
    if not _activate_job(job_id):
        codex_retry_service.release(email)
        _notify_sub2api_automation_job(job_id)
        return
    current = db.get_job(job_id)
    if not current or current.get("status") == "cancelled":
        codex_retry_service.release(email)
        _deactivate_job(job_id)
        _notify_sub2api_automation_job(job_id)
        return

    provider_context = current.get("provider_context") or {}
    trigger = str(provider_context.get("trigger") or "").strip()
    if trigger == "registration_auto_free":
        from core.registration_auto_codex import (
            account_registration_driver,
            registration_driver_uses_live_browser,
        )

        account = db.get_account(account_id) or {}
        registration_driver = str(
            provider_context.get("registration_driver")
            or account_registration_driver(account)
        ).strip().lower()
        if registration_driver_uses_live_browser(registration_driver):
            reason = (
                f"Tác vụ Codex OAuth registration_auto_free cũ đến từ đăng ký {registration_driver}, "
                "không có browser đăng ký để dùng lại; đã bỏ qua, không mở browser khác; "
                "Đăng ký mới phải được thực thi đồng bộ bởi registration worker"
            )
            db.update_account_codex_status(email, "skipped", reason)
            db.update_job(
                job_id,
                status="cancelled",
                email=email,
                account_id=account_id,
                error=reason,
                completed_at=_local_now().isoformat(timespec="seconds"),
            )
            logger.warning("[Job %s] %s: %s", job_id, reason, email)
            codex_retry_service.release(email)
            _deactivate_job(job_id)
            _notify_sub2api_automation_job(job_id)
            return

    db.update_job(job_id, status="running", started_at=_local_now().isoformat(timespec="seconds"))
    try:
        sub2_callback_context = None
        if provider_context.get("sub2api_automation_kind") == "reauthorization":
            sub2_callback_context = {
                "path": provider_context.get("sub2api_callback_path"),
                "request_id": provider_context.get("sub2api_automation_request_id"),
                "event_id": provider_context.get("sub2api_callback_event_id"),
                "account_id": provider_context.get("sub2api_account_id"),
                "email": provider_context.get("sub2api_automation_email"),
            }
        result = codex_retry_service.run_worker(
            email,
            clear_log=False,
            target_log_path=log_file,
            proxy_lane_id=proxy_lane_id,
            lease_owner_id=f"codex-retry-job:{job_id}",
            sub2_callback_context=sub2_callback_context,
        )
        now_iso = _local_now().isoformat(timespec="seconds")
        if is_stop_requested(job_id) or result.get("status") == "stopped":
            db.update_job(job_id, status="stopped", email=email, account_id=account_id, error=str(result.get("message") or "用户手动停止")[:500], completed_at=now_iso)
        elif result.get("ok"):
            db.update_job(
                job_id,
                status="success",
                email=email,
                account_id=account_id,
                completed_at=now_iso,
            )
        else:
            db.update_job(
                job_id,
                status="failed",
                email=email,
                account_id=account_id,
                error=str(result.get("message") or "Codex 补跑失败")[:500],
                completed_at=now_iso,
            )
    except Exception as exc:
        db.update_job(
            job_id,
            status="failed",
            error=f"{type(exc).__name__}: {exc}"[:500],
            completed_at=_local_now().isoformat(timespec="seconds"),
        )
        codex_retry_service.release(email)
        logger.exception("[Job %s] Codex gặp lỗi khi chạy bổ sung", job_id)
    finally:
        _deactivate_job(job_id)
        _notify_sub2api_automation_job(job_id)


def submit_codex_retry_for_account(
    *,
    account_id: int,
    email: str,
    access_token: str,
    trigger: str = "manual",
    workers: int | None = None,
    registration_driver: str | None = None,
    automation_context: dict | None = None,
) -> dict:
    """Create and queue a standalone Codex retry for an existing account."""
    account_id = int(account_id)
    email = str(email or "").strip()
    if not email or not str(access_token or "").strip():
        return {"accepted": False, "busy": False, "error": "账号缺少 email 或 access_token"}
    account = db.get_account(account_id) or {}
    current_status = str(account.get("codex_status") or "").strip().lower()
    automation_reauthorization = (
        isinstance(automation_context, dict)
        and automation_context.get("sub2api_automation_kind") == "reauthorization"
    )
    if current_status == "success" and not automation_reauthorization:
        return {"accepted": False, "busy": False, "reason": "already_success"}
    if current_status == "deactivated" and not automation_reauthorization:
        return {"accepted": False, "busy": False, "reason": "deactivated"}
    if not codex_retry_service.reserve(email):
        return {"accepted": False, "busy": True, "error": "该账号正在补跑 Codex，请稍候"}

    provider_context = {
        "trigger": str(trigger or "manual"),
        **(
            {"registration_driver": str(registration_driver).strip().lower()}
            if str(registration_driver or "").strip()
            else {}
        ),
    }
    if isinstance(automation_context, dict):
        for key in (
            "sub2api_automation_request_id",
            "sub2api_automation_kind",
            "sub2api_callback_url",
            "sub2api_callback_path",
            "sub2api_callback_event_id",
            "sub2api_account_id",
            "sub2api_automation_email",
        ):
            value = str(automation_context.get(key) or "").strip()
            if value:
                provider_context[key] = value

    job = None
    try:
        job = db.create_job(
            email_source=str(account.get("email_source") or "unknown"),
            job_type="codex_retry",
            email=email,
            account_id=account_id,
            provider_context=provider_context,
        )
        db.update_account_codex_status(email, "retrying", None)
        effective_workers = workers if workers is not None else get_executor_workers()
        proxy_lane_id = (int(job["id"]) - 1) % max(1, int(effective_workers))
        from core.rotating_proxy_runtime import (
            CODEX_RETRY_PROXY_SCOPE,
            prepare_rotating_proxy_lanes,
        )

        prepare_rotating_proxy_lanes(1, scope=CODEX_RETRY_PROXY_SCOPE)
        with _executor_lock:
            executor = get_executor(max_workers=effective_workers)
            executor.submit(
                _run_codex_retry_job,
                job["id"],
                job["log_file"],
                email,
                account_id,
                proxy_lane_id,
            )
    except Exception as exc:
        codex_retry_service.release(email)
        if job is not None:
            db.update_job(
                int(job["id"]),
                status="failed",
                error=f"队列提交失败：{type(exc).__name__}: {exc}"[:500],
                completed_at=_local_now().isoformat(timespec="seconds"),
            )
        db.update_account_codex_status(email, "failed", f"队列提交失败：{type(exc).__name__}: {exc}"[:500])
        logger.exception("[Service] Không gửi được tác vụ Codex chạy bổ sung tự động: %s", email)
        return {"accepted": False, "busy": False, "error": f"队列提交失败：{type(exc).__name__}: {exc}"[:500]}

    return {
        "accepted": True,
        "busy": False,
        "job_id": int(job["id"]),
        "account_id": account_id,
        "email": email,
        "trigger": str(trigger or "manual"),
    }


# ============================================================
# 公共接口
# ============================================================

def submit_registration(
    count: int = 1,
    email_source: str | None = None,
    workers: int | None = None,
    gmail_cdks: list[str] | None = None,
    paymesh_cdks: list[str] | None = None,
    gmail_routed_domains: list[str] | None = None,
    gmail_batch_id: str | None = None,
    paymesh_routed_domains: list[str] | None = None,
    gmail_api_url_aliases_per_email: int | None = None,
    automation_context: dict | None = None,
) -> list[dict]:
    """
    创建 N 个注册任务并提交到线程池。
    Gmail API URL、Automated Email API、OTPGmail 和 BambooMMO 的每个邮箱
    source 最多提供 12 个 alias；Gmail API URL 任务按 source group 分配到
    独立的 canonical lane，其他共享 mailbox/order 的 provider 由注册锁串行化。

    Returns:
        N 个新创建的 job dict
    """
    if email_source is None:
        from config import email as _email_cfg
        email_source = _email_cfg.EMAIL_SOURCE
    from core.email_provider import normalize_email_source

    normalized_source = normalize_email_source(str(email_source or ""))
    if normalized_source in {"gmail_api_url", "automated_email_api", "otpmail", "bamboommo"}:
        email_source = normalized_source
    if gmail_cdks and not gmail_batch_id:
        from core.gmail_123452026_client import create_registration_batch

        gmail_batch_id = create_registration_batch(
            gmail_cdks,
            routed_domains=gmail_routed_domains or [],
        )

    aliases_per_email = max(1, min(12, int(gmail_api_url_aliases_per_email or 12)))
    gmail_api_url_source_count = 0
    if email_source == "gmail_api_url":
        gmail_api_url_source_count = (
            count + aliases_per_email - 1
        ) // aliases_per_email
    paymesh_assignments: list[str] = []
    if paymesh_cdks:
        from config import email as _email_cfg
        from core.paymesh_batch_assignment import create_paymesh_job_assignments

        paymesh_assignments = create_paymesh_job_assignments(
            paymesh_cdks,
            count=count,
            configured_limit=int(
                getattr(_email_cfg, "PAYMESH_ACCOUNTS_PER_CDK", 6) or 6
            ),
        )
    registration_batch_id = uuid.uuid4().hex
    provider_context: dict = {
        "registration_batch_id": registration_batch_id,
    }
    if gmail_batch_id:
        provider_context.update(
            {
                "gmail_batch_id": gmail_batch_id,
                "gmail_routed_domains": list(gmail_routed_domains or []),
            }
        )
    if email_source == "gmail_api_url":
        provider_context["gmail_api_url_aliases_per_source"] = aliases_per_email
        provider_context["gmail_api_url_target_count"] = int(count)
        provider_context["gmail_api_url_source_count"] = int(gmail_api_url_source_count)
    if paymesh_routed_domains:
        provider_context["paymesh_routed_domains"] = list(paymesh_routed_domains)
    if isinstance(automation_context, dict):
        for key in (
            "sub2api_automation_request_id",
            "sub2api_automation_kind",
            "sub2api_callback_url",
        ):
            value = str(automation_context.get(key) or "").strip()
            if value:
                provider_context[key] = value
    if provider_context.get("sub2api_automation_kind") == "registration":
        provider_context["sub2api_automation_requested_count"] = int(count)
    from config import proxy as _proxy_cfg
    rotating_proxy_enabled = bool(
        getattr(_proxy_cfg, "ROTATING_PROXY_ENABLED", False)
    )

    effective_workers = effective_registration_workers(workers)
    # 创建/切换线程池和提交本批任务必须整体串行化：否则另一请求在本批提交中途
    # 切换 workers 并 shutdown 旧池，会导致后续 submit 报 cannot schedule new futures after shutdown。
    with _executor_lock:
        executor = get_executor(max_workers=effective_workers)
        effective_workers = get_executor_workers()
        gmail_api_url_lane_count = min(
            effective_workers,
            gmail_api_url_source_count,
        ) if gmail_api_url_source_count else 0
        if gmail_api_url_lane_count:
            provider_context["gmail_api_url_lane_count"] = int(gmail_api_url_lane_count)
        if rotating_proxy_enabled:
            from core.rotating_proxy_runtime import (
                REGISTRATION_PROXY_SCOPE,
                prepare_rotating_proxy_lanes,
            )

            prepare_rotating_proxy_lanes(
                gmail_api_url_lane_count or min(effective_workers, count),
                scope=REGISTRATION_PROXY_SCOPE,
            )

        gmail_lane_positions: list[list[int]] = []
        gmail_lane_source_counts: list[int] = []
        gmail_lane_batch_ids: list[str] = []
        if gmail_api_url_lane_count:
            from core.app_state_db import APP_STATE_DB_PATH
            from core.gmail_api_url_batch_store import GmailApiUrlBatchStore

            gmail_lane_positions, gmail_lane_source_counts = _plan_gmail_api_url_lanes(
                count,
                gmail_api_url_lane_count,
                aliases_per_email,
            )
            gmail_store = GmailApiUrlBatchStore(APP_STATE_DB_PATH)
            for lane_id, lane_positions in enumerate(gmail_lane_positions):
                lane_batch_id = gmail_store.create_empty_batch(
                    target_count=len(lane_positions),
                    aliases_per_source=aliases_per_email,
                    desired_sources=gmail_lane_source_counts[lane_id],
                )
                gmail_lane_batch_ids.append(lane_batch_id)
                logger.info(
                    "Đã tạo Gmail API URL lane %d batch %s: %d job, %d source, mỗi source ≤%d alias",
                    lane_id,
                    lane_batch_id,
                    len(lane_positions),
                    gmail_lane_source_counts[lane_id],
                    aliases_per_email,
                )

        job_lane_ids = [0] * count
        job_source_slots = [0] * count
        for lane_id, lane_positions in enumerate(gmail_lane_positions):
            for lane_position, position in enumerate(lane_positions):
                job_lane_ids[position] = lane_id
                job_source_slots[position] = lane_position // aliases_per_email
        lane_jobs: list[list[tuple[int, str]]] = [
            [] for _ in range(gmail_api_url_lane_count)
        ]
        jobs = []
        for index in range(count):
            job_provider_context = dict(provider_context)
            if gmail_api_url_lane_count:
                lane_id = job_lane_ids[index]
                job_provider_context["gmail_api_url_lane_id"] = lane_id
                job_provider_context["gmail_api_url_batch_id"] = gmail_lane_batch_ids[lane_id]
                job_provider_context["gmail_api_url_source_slot"] = job_source_slots[index]
                if rotating_proxy_enabled:
                    job_provider_context["proxy_lane_id"] = lane_id
            elif rotating_proxy_enabled:
                job_provider_context["proxy_lane_id"] = index % effective_workers
            paymesh_inventory_id = (
                paymesh_assignments[index] if paymesh_assignments else None
            )
            if paymesh_inventory_id:
                job_provider_context["paymesh_inventory_id"] = paymesh_inventory_id
            job = db.create_job(
                email_source=email_source,
                provider_context=job_provider_context,
            )
            _set_job_email_inputs(
                int(job["id"]),
                gmail_cdks,
                paymesh_cdks=(None if paymesh_inventory_id else paymesh_cdks),
                gmail_routed_domains=gmail_routed_domains,
                gmail_batch_id=gmail_batch_id,
                gmail_api_url_batch_id=(
                    gmail_lane_batch_ids[job_lane_ids[index]]
                    if gmail_api_url_lane_count
                    else None
                ),
                gmail_api_url_aliases_per_source=aliases_per_email,
                email_source=email_source,
                paymesh_inventory_id=paymesh_inventory_id,
                paymesh_routed_domains=paymesh_routed_domains,
            )
            if gmail_api_url_lane_count:
                lane_jobs[job_lane_ids[index]].append(
                    (int(job["id"]), str(job["log_file"]))
                )
            else:
                try:
                    executor.submit(_run_one_job, job["id"], job["log_file"])
                except Exception as exc:
                    _clear_job_email_inputs(int(job["id"]))
                    db.update_job(
                        int(job["id"]),
                        status="failed",
                        error=f"队列提交失败：{type(exc).__name__}: {exc}"[:500],
                        completed_at=_local_now().isoformat(timespec="seconds"),
                    )
                    logger.exception("[Service] Không gửi được tác vụ đăng ký #%s vào nhóm luồng", job["id"])
            jobs.append(db.get_job(int(job["id"])) or job)
        if gmail_api_url_lane_count:
            for lane_id, lane_job_list in enumerate(lane_jobs):
                try:
                    executor.submit(_run_gmail_api_url_lane, lane_job_list)
                except Exception as exc:
                    for job_id, _log_file in lane_job_list:
                        _clear_job_email_inputs(job_id)
                        db.update_job(
                            job_id,
                            status="failed",
                            error=f"队列提交失败：{type(exc).__name__}: {exc}"[:500],
                            completed_at=_local_now().isoformat(timespec="seconds"),
                        )
                    logger.exception(
                        "[Service] Gmail API URL lane %s không được gửi vào nhóm luồng",
                        lane_id,
                    )
    logger.info(f"[Service] Đã gửi {count} tác vụ đăng ký，nguồn={email_source}，workers={effective_workers}")
    return jobs


def _account_for_job(job: dict) -> dict | None:
    account_id = job.get("account_id")
    if account_id is not None:
        try:
            account = db.get_account(int(account_id))
            if account is not None:
                return account
        except (TypeError, ValueError):
            pass
    email = str(job.get("email") or "").strip()
    return db.get_account_by_email(email) if email else None


def _configured_twofa_retry_driver() -> str:
    """Return the browser/provider selected in the live WebUI settings."""
    from config import roxybrowser as _driver_cfg

    return resolve_twofa_retry_driver(_driver_cfg)


def _run_configured_twofa_retry(
    account: dict,
    *,
    proxy_lane_id: int | None = None,
    expected_generation: object = _TWOFA_GENERATION_UNSET,
    expected_credential_generation: object = _TWOFA_GENERATION_UNSET,
) -> dict:
    """Run the shared reactive 2FA flow for a supported browser provider."""
    driver = _configured_twofa_retry_driver()
    if is_live_browser_driver(driver):
        from core.browser_twofa_retry import run_twofa_retry

        retry_kwargs = {}
        if proxy_lane_id is not None:
            retry_kwargs.update(
                proxy_lane_id=proxy_lane_id,
                lease_owner_id=f"twofa-retry-job:{account.get('id')}",
            )
        if expected_generation is not _TWOFA_GENERATION_UNSET:
            retry_kwargs["expected_generation"] = expected_generation
        if expected_credential_generation is not _TWOFA_GENERATION_UNSET:
            retry_kwargs["expected_credential_generation"] = expected_credential_generation
        return run_twofa_retry(account, **retry_kwargs)
    return {
        "ok": False,
        "status": "failed",
        "message": (
            f"当前注册驱动 {driver!r} 暂不支持账号列表 reactive 2FA；"
            "请切换 Settings → 注册驱动 为受支持的浏览器，或使用该驱动对应的登录流程"
        ),
    }


def _account_supports_twofa_retry(account: dict) -> bool:
    """判断账号是否具备当前设置的 provider 所需的登录密码。"""
    if not str(account.get("registration_password") or "").strip():
        return False
    return is_live_browser_driver(_configured_twofa_retry_driver())


def get_retry_info(job: dict) -> dict:
    """返回给 API/UI 的重试能力描述，不依赖前端猜测错误阶段。"""
    status = str(job.get("status") or "")
    info = {
        "retryable": False,
        "retry_action": None,
        "retry_label": None,
        "retry_reason": None,
        "display_status": status,
    }
    if status not in ("failed", "stopped", "cancelled"):
        return info
    successful_retry = db.get_successful_retry_for_job(int(job.get("id") or 0))
    if successful_retry is not None:
        info["retry_reason"] = f"后续重试任务 #{successful_retry.get('id')} 已成功"
        info["successful_retry_job_id"] = successful_retry.get("id")
        return info

    account = _account_for_job(job)
    if account and job.get("account_id") is not None and status in ("failed", "stopped"):
        info["display_status"] = "success" if (account.get("codex_status") or "") == "success" else "partial_success"

    if account:
        twofa_status = str(account.get("twofa_status") or "").strip().lower()
        if twofa_status in {"pending", "failed"}:
            if not _account_supports_twofa_retry(account):
                info["retry_reason"] = "账号缺少当前注册驱动所需的 OpenAI 密码，或该驱动不支持 reactive 2FA，不能自动补做 2FA"
                return info
            info.update({
                "retryable": True,
                "retry_action": "2fa",
                "retry_label": "重新登录并补做 2FA",
                "retry_reason": account.get("twofa_error") or "账号已创建但 2FA 尚未完成",
            })
            return info
        codex_status = str(account.get("codex_status") or "")
        if codex_status == "deactivated":
            info["retry_reason"] = f"{account_unusable_message('account_deactivated')}, không thể chạy bù Codex"
            return info
        if codex_status == "success":
            info["retry_reason"] = "账号和 Codex 授权均已完成"
            return info
        info.update({
            "retryable": True,
            "retry_action": "codex",
            "retry_label": "补跑 Codex",
        })
        return info

    info.update({
        "retryable": True,
        "retry_action": "registration",
        "retry_label": "重试",
    })
    return info


def retry_job(
    job_id: int,
    workers: int | None = None,
    *,
    allow_success_twofa: bool = False,
) -> dict:
    """智能重试终态任务：未生成账号则重新注册，已有账号则仅补跑 Codex。"""
    source = db.get_job(job_id)
    if source is None:
        return {"ok": False, "error": "任务不存在", "status": 404}

    retry_info = get_retry_info(source)
    if allow_success_twofa and source.get("status") == "success":
        account_for_twofa = _account_for_job(source)
        twofa_status = str((account_for_twofa or {}).get("twofa_status") or "").strip().lower()
        if twofa_status in {"disabled", "pending", "failed"}:
            if not account_for_twofa or not _account_supports_twofa_retry(account_for_twofa):
                retry_info = {
                    "retryable": False,
                    "retry_action": "2fa",
                    "retry_reason": "账号缺少当前注册驱动所需的 OpenAI 密码，或该驱动不支持 reactive 2FA，不能自动补做 2FA",
                }
            else:
                retry_info = {
                    "retryable": True,
                    "retry_action": "2fa",
                    "retry_reason": account_for_twofa.get("twofa_error") or "账号尚未完成 2FA",
                }
    if not retry_info["retryable"]:
        reason = retry_info.get("retry_reason") or f"当前状态不支持重试：{source.get('status')}"
        return {"ok": False, "error": reason, "status": 409}

    action = str(retry_info["retry_action"])
    account = _account_for_job(source)
    email = str((account or {}).get("email") or source.get("email") or "").strip()
    account_id = int(account["id"]) if account and account.get("id") is not None else None
    reserved_codex = False
    if action in {"codex", "2fa"} and (not email or account_id is None):
        return {"ok": False, "error": "已注册账号信息不完整，无法执行账号恢复操作", "status": 409}
    if action == "codex":
        if not codex_retry_service.reserve(email):
            return {"ok": False, "error": "该账号正在补跑 Codex，请稍候", "status": 409}
        reserved_codex = True

    try:
        from core.email_provider import normalize_email_source

        normalized_email_source = normalize_email_source(
            str(source.get("email_source") or "")
        )
        retry_email = (
            str(source.get("email") or "").strip() or None
            if action == "registration" and normalized_email_source == "otpmail"
            else email if action in {"codex", "2fa"} else None
        )
        job, created = db.create_retry_job(
            int(job_id),
            job_type=("codex_retry" if action == "codex" else "twofa_retry" if action == "2fa" else "registration"),
            email_source=str(source.get("email_source") or "outlook"),
            email=retry_email,
            account_id=account_id if action in {"codex", "2fa"} else None,
            allow_success_for_twofa=allow_success_twofa and action == "2fa",
        )
    except LookupError as exc:
        if reserved_codex:
            codex_retry_service.release(email)
        return {"ok": False, "error": str(exc), "status": 404}
    except ValueError as exc:
        if reserved_codex:
            codex_retry_service.release(email)
        return {"ok": False, "error": str(exc), "status": 409}

    if not created:
        if reserved_codex:
            codex_retry_service.release(email)
        return {
            "ok": True,
            "created": False,
            "reused": True,
            "message": f"已有重试任务 #{job['id']} 在排队或运行中",
            "source_job_id": int(job_id),
            "retry_action": action,
            "job": job,
        }

    try:
        if action == "codex":
            db.update_account_codex_status(email, "retrying", None)
        elif action == "registration":
            from core.email_provider import normalize_email_source

            if normalize_email_source(str(job.get("email_source") or "")) == "gmail_api_url":
                job = _reattach_gmail_api_url_retry_alias(source, job)
        effective_workers = (
            workers if action in {"codex", "2fa"} else effective_registration_workers(workers)
        )
        proxy_lane_id = (int(job["id"]) - 1) % max(1, int(effective_workers or 1))
        from core.rotating_proxy_runtime import (
            CODEX_RETRY_PROXY_SCOPE,
            REGISTRATION_PROXY_SCOPE,
            TWOFA_RETRY_PROXY_SCOPE,
            prepare_rotating_proxy_lanes,
        )

        retry_scope = {
            "codex": CODEX_RETRY_PROXY_SCOPE,
            "2fa": TWOFA_RETRY_PROXY_SCOPE,
        }.get(action, REGISTRATION_PROXY_SCOPE)
        if action != "2fa":
            prepare_rotating_proxy_lanes(1, scope=retry_scope)
        with _executor_lock:
            executor = get_executor(max_workers=effective_workers)
            if action == "codex":
                executor.submit(
                    _run_codex_retry_job,
                    job["id"],
                    job["log_file"],
                    email,
                    int(account_id),
                    proxy_lane_id,
                )
            elif action == "2fa":
                # 专用池：不等注册 lane 排空（见 get_twofa_executor）。
                get_twofa_executor().submit(
                    _run_twofa_retry_job,
                    job["id"],
                    job["log_file"],
                    email,
                    int(account_id),
                    proxy_lane_id,
                    account.get("twofa_generation"),
                    account.get("credential_generation"),
                )
            else:
                executor.submit(_run_one_job, job["id"], job["log_file"])
    except Exception as exc:
        if reserved_codex:
            codex_retry_service.release(email)
            db.update_account_codex_status(email, "failed", f"队列提交失败：{type(exc).__name__}: {exc}"[:500])
        db.update_job(
            int(job["id"]),
            status="failed",
            error=f"队列提交失败：{type(exc).__name__}: {exc}"[:500],
            completed_at=_local_now().isoformat(timespec="seconds"),
        )
        logger.exception("[Service] Không gửi được tác vụ thử lại #%s vào nhóm luồng", job["id"])
        return {"ok": False, "error": "重试任务创建成功，但提交执行失败", "status": 500, "job": db.get_job(int(job["id"]))}

    return {
        "ok": True,
        "created": True,
        "reused": False,
        "message": f"已创建重试任务 #{job['id']}（{'Codex 补跑' if action == 'codex' else '重新登录并补做 2FA' if action == '2fa' else '完整注册'}）",
        "source_job_id": int(job_id),
        "retry_action": action,
        "job": job,
    }


def retry_account_twofa(account_id: int, workers: int | None = None) -> dict:
    """从账号列表直接触发已有账号的 2FA 补做动作。"""
    try:
        account = db.get_account(int(account_id))
    except (TypeError, ValueError):
        account = None
    if account is None:
        return {"ok": False, "error": "账号不存在", "status": 404}
    status = str(account.get("twofa_status") or ("active" if account.get("totp_secret") else "disabled")).strip().lower()
    if status == "active":
        return {"ok": False, "error": "该账号的 2FA 已启用", "status": 409}
    if not _account_supports_twofa_retry(account):
        return {
            "ok": False,
            "error": (
                "账号缺少当前注册驱动所需的 OpenAI 登录密码，"
                "或当前 Settings 注册驱动不支持 reactive 2FA，不能自动补做 2FA"
            ),
            "status": 409,
        }
    source = db.get_latest_job_for_account(int(account_id)) or db.get_latest_job_for_email(account.get("email"))
    if source is None:
        return {"ok": False, "error": "找不到该账号对应的注册任务，无法执行 2FA 重试", "status": 409}
    return retry_job(int(source["id"]), workers=workers, allow_success_twofa=True)


def retry_accounts_twofa(account_ids: list[object], workers: int | None = None) -> dict:
    """从账号列表批量触发 2FA 补做，并逐项返回跳过原因。"""
    started = []
    reused = []
    skipped = []
    seen: set[int] = set()
    for raw_account_id in account_ids:
        try:
            account_id = int(raw_account_id)
        except (TypeError, ValueError):
            skipped.append({"account_id": raw_account_id, "reason": "账号 ID 非法"})
            continue
        if account_id in seen:
            continue
        seen.add(account_id)
        result = retry_account_twofa(account_id, workers=workers)
        if not result.get("ok"):
            skipped.append({"account_id": account_id, "reason": result.get("error") or "无法补做 2FA"})
            continue
        item = {
            "account_id": account_id,
            "job_id": (result.get("job") or {}).get("id"),
            "message": result.get("message"),
        }
        (reused if result.get("reused") else started).append(item)

    response = {
        "ok": bool(started or reused),
        "started": started,
        "started_count": len(started),
        "reused": reused,
        "reused_count": len(reused),
        "skipped": skipped,
        "skipped_count": len(skipped),
        "workers": workers,
    }
    if not response["ok"]:
        response.update({"error": "没有可补做 2FA 的账号", "status": 409})
    else:
        response["message"] = f"已启动 {len(started)} 个 Reactive 2FA，复用 {len(reused)} 个排队任务"
    return response


def cancel_pending_jobs() -> int:
    """
    把所有 status=pending 的任务批量改成 cancelled，避免它们被执行。
    已经在 running 的任务不动（线程池中无法中途打断）。
    返回成功取消的数量。

    实际"不执行"的保证在 _run_one_job 开头——它真要跑起来时会先看 status 决定是否跳过。
    """
    jobs = db.list_jobs(limit=1000)
    cancelled = 0
    now_iso = _local_now().isoformat(timespec="seconds")
    for job in jobs:
        if job.get("status") == "pending":
            db.update_job(
                int(job["id"]),
                status="cancelled",
                completed_at=now_iso,
                error="用户手动取消",
            )
            cancelled += 1
    logger.info(f"[Service] Đã hủy {cancelled} tác vụ đang xếp hàng")
    return cancelled


def request_stop_job(job_id: int) -> dict:
    """手动停止单个注册任务。pending 直接取消；running 设置停止标记，运行线程会在检查点退出。"""
    job = db.get_job(job_id)
    if not job:
        return {"ok": False, "error": "任务不存在", "status": 404}
    status = job.get("status")
    now_iso = _local_now().isoformat(timespec="seconds")
    if status == "pending":
        db.update_job(job_id, status="cancelled", completed_at=now_iso, error="用户手动停止/取消排队")
        _append_job_log(
            job_id,
            "Người dùng dừng thủ công: tác vụ chưa chạy và đã được hủy khỏi hàng đợi.",
            marker="manual-stop",
        )
        return {"ok": True, "message": "排队任务已取消", "job_id": job_id, "state": "cancelled"}
    if status in ("success", "failed", "cancelled", "stopped"):
        return {"ok": True, "message": f"任务已结束：{status}", "job_id": job_id, "state": status}
    if status in ("running", "stopping"):
        with _STOP_LOCK:
            active = int(job_id) in _ACTIVE_JOBS
            ev = _STOP_EVENTS.get(int(job_id)) if active else None
            if ev is not None:
                ev.set()
        if not active or ev is None:
            # Web 服务重启、线程异常退出、历史残留 stopping，或之前手动停止时只创建了 stop event
            # 但没有真实线程实例：直接落为 stopped，避免永远卡在“停止中”。
            with _STOP_LOCK:
                _STOP_EVENTS.pop(int(job_id), None)
                _ACTIVE_JOBS.discard(int(job_id))
            db.update_job(
                job_id,
                status="stopped",
                completed_at=now_iso,
                error="用户手动停止（任务实例不存在）",
            )
            _release_unconsumed_job_email(
                str(job.get("email") or "").strip() or None,
                "任务实例不存在，确认未继续执行",
            )
            _append_job_log(
                job_id,
                "Người dùng dừng thủ công: không tìm thấy phiên bản tác vụ đang chạy, đã đánh dấu dừng trực tiếp.",
                marker="manual-stop",
            )
            logger.warning("[Service] Người dùng dừng tác vụ #%s：không còn phiên bản tác vụ đang chạy，đã trực tiếp đánh dấu stopped", job_id)
            return {"ok": True, "message": "任务实例不存在，已直接标记为已停止", "job_id": job_id, "state": "stopped"}
        db.update_job(job_id, status="stopping", error="用户手动停止中")
        _append_job_log(
            job_id,
            "Người dùng dừng thủ công: đã gửi tín hiệu dừng; tác vụ sẽ thoát tại điểm kiểm tra của bước hiện tại.",
            marker="manual-stop",
        )
        logger.warning("[Service] Người dùng yêu cầu dừng tác vụ #%s", job_id)
        return {"ok": True, "message": "已发送停止信号", "job_id": job_id, "state": "stopping"}
    return {"ok": False, "error": f"当前状态不支持停止：{status}", "status": 409}


def read_job_log(job_id: int, max_bytes: int = 50_000) -> str:
    """读取任务日志文件最后 max_bytes 字节，给 Web UI 显示。"""
    job = db.get_job(job_id)
    if not job or not job.get("log_file"):
        return ""
    p = Path(job["log_file"])
    if not p.exists():
        return ""
    size = p.stat().st_size
    with p.open("rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
        data = f.read()
    return data.decode("utf-8", errors="replace")

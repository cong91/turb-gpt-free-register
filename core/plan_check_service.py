"""套餐/Plus 资格查询后台队列。"""
from __future__ import annotations

import logging
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from config import proxy as proxy_cfg
from core import db
from core.account_network import required_account_proxy
from core.chatgpt_plan import check_account_plan
from core.rotating_proxy_runtime import (
    PLAN_CHECK_PROXY_SCOPE,
    prepare_rotating_proxy_lanes,
)
from core.time_utils import local_now

logger = logging.getLogger(__name__)


def _run_auto_codex_oauth_for_free_account(
    *,
    account_id: int,
    email: str,
    access_token: str,
    trigger: str,
    result: dict,
    proxy: str | None = None,
) -> dict:
    """Run Codex OAuth directly after a confirmed Free/no-trial plan result."""
    from config import register as register_cfg

    if not bool(getattr(register_cfg, "AUTO_CODEX_FOR_FREE_AFTER_REGISTER", False)):
        return {"accepted": False, "reason": "disabled"}
    if str(trigger or "").strip() != "registration_auto":
        return {"accepted": False, "reason": "trigger"}
    if not bool(result.get("ok")):
        return {"accepted": False, "reason": "plan_check_failed"}
    plan = str(result.get("current_plan_type") or "").strip().lower()
    if plan != "free":
        return {"accepted": False, "reason": "not_free"}
    if result.get("plus_trial_eligible") is not False:
        return {"accepted": False, "reason": "free_plus_or_unknown"}

    from core.registration_auto_codex import (
        account_registration_driver,
        registration_driver_uses_live_browser,
    )

    account = db.get_account(int(account_id)) or {}
    twofa_status = str(account.get("twofa_status") or "").strip().lower()
    if twofa_status == "failed":
        return {
            "accepted": False,
            "reason": "twofa_required",
            "message": "2FA 设置失败，禁止后台启动 Codex OAuth",
        }
    registration_driver = account_registration_driver(account)

    if registration_driver_uses_live_browser(registration_driver):
        return {
            "accepted": False,
            "reason": "live_browser_required",
            "registration_driver": registration_driver,
            "message": (
                "浏览器注册必须在注册 worker 内复用当前 browser 执行 Codex，"
                "禁止套餐 worker 另起 Codex browser"
            ),
        }

    account_status = str(account.get("codex_status") or "").strip().lower()
    if account_status == "success":
        return {"accepted": False, "reason": "already_success"}
    if account_status == "deactivated":
        return {"accepted": False, "reason": "deactivated"}

    from core.codex_oauth import run_codex_oauth

    oauth_result = run_codex_oauth(email, proxy=proxy, force=True)
    oauth_status = str(
        oauth_result.get("status")
        or ("success" if oauth_result.get("ok") else "failed")
    )
    db.update_account_codex_status(
        email,
        "success" if oauth_result.get("ok") else oauth_status,
        oauth_result.get("message"),
    )
    if oauth_result.get("ok"):
        return {
            "accepted": True,
            "status": "success",
            "email": email,
            "oauth": oauth_result,
        }
    return {
        "accepted": False,
        "reason": "oauth_failed",
        "status": oauth_status,
        "email": email,
        "error": oauth_result.get("message") or "Codex OAuth failed",
        "oauth": oauth_result,
    }


def _int_setting(name: str, default: int, lower: int, upper: int) -> int:
    try:
        value = int(getattr(proxy_cfg, name, default) or default)
    except (TypeError, ValueError):
        value = default
    return max(lower, min(upper, value))


def _float_setting(name: str, default: float, lower: float, upper: float) -> float:
    try:
        value = float(getattr(proxy_cfg, name, default) or 0.0)
    except (TypeError, ValueError):
        value = default
    return max(lower, min(upper, value))


_WORKERS = _int_setting("PLAN_CHECK_WORKERS", 3, 1, 16)
_QUEUE_LIMIT = _int_setting("PLAN_CHECK_QUEUE_LIMIT", 500, _WORKERS, 5000)
_EXECUTOR: ThreadPoolExecutor | None = None
_EXECUTOR_LOCK = threading.Lock()
_ACTIVE_TASKS = 0
_QUEUE_SLOTS = threading.BoundedSemaphore(_QUEUE_LIMIT)
_RATE_LOCK = threading.Lock()
_NEXT_REQUEST_AT = 0.0


def _get_executor_locked() -> ThreadPoolExecutor:
    """Create the plan-check executor only while a batch is active."""
    global _EXECUTOR
    if _EXECUTOR is None:
        _EXECUTOR = ThreadPoolExecutor(
            max_workers=_WORKERS,
            thread_name_prefix="plan-check",
        )
    return _EXECUTOR


def _take_idle_executor_locked() -> ThreadPoolExecutor | None:
    """Detach an executor once no submitted task remains."""
    global _EXECUTOR
    if _ACTIVE_TASKS != 0 or _EXECUTOR is None:
        return None
    executor = _EXECUTOR
    _EXECUTOR = None
    return executor


def _on_plan_check_done(_future) -> None:
    """Stop idle plan-check threads after the last submitted task completes."""
    global _ACTIVE_TASKS
    executor_to_shutdown = None
    with _EXECUTOR_LOCK:
        _ACTIVE_TASKS -= 1
        executor_to_shutdown = _take_idle_executor_locked()
    if executor_to_shutdown is not None:
        executor_to_shutdown.shutdown(wait=False, cancel_futures=False)


def _wait_for_rate_slot() -> None:
    """为所有查询线程分配错开的请求启动时间。"""
    global _NEXT_REQUEST_AT
    min_interval = _float_setting("PLAN_CHECK_MIN_INTERVAL", 0.4, 0.0, 30.0)
    jitter = _float_setting("PLAN_CHECK_JITTER", 0.3, 0.0, 30.0)
    with _RATE_LOCK:
        now = time.monotonic()
        scheduled = max(now, _NEXT_REQUEST_AT) + (random.uniform(0.0, jitter) if jitter else 0.0)
        _NEXT_REQUEST_AT = scheduled + min_interval
    wait_seconds = scheduled - now
    if wait_seconds > 0:
        time.sleep(wait_seconds)


def _registration_recheck_delay() -> float:
    return _float_setting("PLAN_CHECK_REGISTRATION_RECHECK_DELAY", 2.0, 0.0, 30.0)


class _StalePlanTokenError(RuntimeError):
    pass


def _require_current_token(
    account_id: int, email: str, access_token: str, token_generation: str | None,
) -> None:
    snapshot = db.get_account_token_snapshot(account_id, expected_email=email)
    if (
        snapshot is None
        or snapshot["token_generation"] != token_generation
        or str(snapshot["access_token"] or "").strip() != access_token
    ):
        raise _StalePlanTokenError("账号 token 已变更或安全操作正在进行，请重新查询")


def _run_plan_check(
    *,
    account_id: int,
    email: str,
    access_token: str,
    trigger: str,
    proxy: str | None,
    timezone_offset_min: str,
    token_generation: str | None,
    proxy_lane_id: int | None = None,
    lease_owner_id: str | None = None,
) -> dict:
    result = None
    try:
        if not db.mark_account_plan_check_running(account_id):
            return {"ok": False, "error": "账号已删除或套餐查询状态已被重置"}
        _require_current_token(account_id, email, access_token, token_generation)

        with required_account_proxy(
            proxy,
            rotating_scope=PLAN_CHECK_PROXY_SCOPE,
            lane_id=proxy_lane_id,
            lease_owner_id=lease_owner_id,
        ) as (active_proxy, network_mode):
            logger.info("[Plan] network=%s lane=%s", network_mode, proxy_lane_id or "thread")
            plan_proxy = "" if network_mode == "nordvpn_system" else active_proxy
            _wait_for_rate_slot()
            plan_kwargs: dict[str, object] = {
                "proxy": plan_proxy,
                "timezone_offset_min": timezone_offset_min,
            }
            try:
                stored_account = db.get_account(account_id)
                stored_cookies = stored_account.get("session_cookies") if isinstance(stored_account, dict) else None
                if isinstance(stored_cookies, list) and stored_cookies:
                    plan_kwargs["session_cookies"] = stored_cookies
            except Exception:  # noqa: BLE001 - saved cookies are optional enrichment.
                logger.debug("Không đọc được session_cookies đã lưu cho account_id=%s", account_id)
            _require_current_token(account_id, email, access_token, token_generation)
            result = check_account_plan(access_token, **plan_kwargs)
            recheck_delay = _registration_recheck_delay()
            transient_failure = not bool(result.get("ok")) and bool(result.get("retryable"))
            free_without_plus_trial = (
                bool(result.get("ok"))
                and str(result.get("current_plan_type") or "").lower() == "free"
                and not bool(result.get("plus_trial_eligible"))
            )
            should_recheck = (
                trigger == "registration_auto"
                and recheck_delay > 0
                and (transient_failure or free_without_plus_trial)
            )
            if should_recheck:
                reason = "查询临时失败" if transient_failure else "暂未发现 Plus 试用资格"
                logger.info("[Plan] Tài khoản mới (%s), kiểm tra lại một lần sau %.1fs: %s", reason, recheck_delay, email)
                time.sleep(recheck_delay)
                _wait_for_rate_slot()
                _require_current_token(account_id, email, access_token, token_generation)
                recheck_result = check_account_plan(
                    access_token,
                    **plan_kwargs,
                    max_attempts=1,
                )
                if recheck_result.get("ok"):
                    result = recheck_result
                else:
                    logger.warning(
                        "[Plan] Không thể kiểm tra lại điều kiện của tài khoản mới, giữ kết quả kiểm tra lần đầu: %s, %s",
                        email,
                        recheck_result.get("error") or "lỗi không xác định",
                    )

            db.update_account_plan_check(
                acc_id=account_id, result=result, expected_email=email,
                expected_token_generation=token_generation,
            )
            from config import register as register_cfg

            if trigger == "manual_pay153_promotion":
                from core.account_pay153_promotion import (
                    run_account_pay153_promotion_probe,
                )

                _require_current_token(account_id, email, access_token, token_generation)
                promotion_result = run_account_pay153_promotion_probe(
                    account_id=account_id,
                    email=email,
                    access_token=access_token,
                    plan_result=result,
                )
                if promotion_result.get("status") == "success" and promotion_result.get("ok"):
                    _wait_for_rate_slot()
                    _require_current_token(account_id, email, access_token, token_generation)
                    promotion_recheck = check_account_plan(
                        access_token,
                        **plan_kwargs,
                        max_attempts=1,
                    )
                    if promotion_recheck.get("ok"):
                        result = promotion_recheck
                        db.update_account_plan_check(
                            acc_id=account_id, result=result, expected_email=email,
                            expected_token_generation=token_generation,
                        )
                    promotion_result = dict(promotion_result)
                    promotion_result["plus_trial_eligible_after"] = result.get("plus_trial_eligible")
                    try:
                        db.update_account_pay153_promotion(account_id, promotion_result)
                    except Exception:
                        logger.exception(
                            "[PAY.153][Promotion] Không thể lưu kết quả kiểm tra lại: account_id=%s",
                            account_id,
                        )

            pay153_trigger = trigger in {"registration_auto", "manual_pay153_retry"}
            if (
                pay153_trigger
                and (
                    trigger == "manual_pay153_retry"
                    or bool(getattr(register_cfg, "AUTO_PAY153_FOR_FREE_TRIAL_AFTER_REGISTER", False))
                )
            ):
                from core.registration_auto_pay153 import run_registration_auto_pay153

                pay153_kwargs = {
                    "account_id": account_id,
                    "email": email,
                    "access_token": access_token,
                    "plan_result": result,
                }
                if trigger == "manual_pay153_retry":
                    pay153_kwargs["allow_recovery"] = True
                _require_current_token(account_id, email, access_token, token_generation)
                run_registration_auto_pay153(
                    **pay153_kwargs,
                )
            _require_current_token(account_id, email, access_token, token_generation)
            auto_codex = _run_auto_codex_oauth_for_free_account(
                account_id=account_id,
                email=email,
                access_token=access_token,
                trigger=trigger,
                result=result,
                proxy=active_proxy,
            )
        if auto_codex.get("accepted"):
            logger.info("[Codex] Đã tự động chạy Codex OAuth cho tài khoản Free không có bản dùng thử Plus: %s", email)
        elif auto_codex.get("reason") == "live_browser_required":
            logger.info(
                "[Codex] Đã bỏ qua OAuth riêng: registration_driver=%s, "
                "Codex phải dùng lại browser hiện tại trong worker đăng ký: %s",
                auto_codex.get("registration_driver") or "browser",
                email,
            )
        elif auto_codex.get("reason") not in {
            "disabled", "trigger", "free_plus_or_unknown", "not_free",
            "already_success", "deactivated", "live_browser_required",
        }:
            logger.warning("[Codex] OAuth tự động cho tài khoản Free thất bại: %s, %s", email, auto_codex)
        if result.get("ok"):
            logger.info(
                "[Plan] Kiểm tra gói trong nền thành công: %s, plan=%s, plus_trial=%s, trigger=%s",
                email,
                result.get("current_plan_type") or "unknown",
                bool(result.get("plus_trial_eligible")),
                trigger,
            )
        else:
            logger.warning(
                "[Plan] Kiểm tra gói trong nền thất bại: %s, trigger=%s, error=%s",
                email,
                trigger,
                result.get("error") or "lỗi không xác định",
            )
        return result
    except _StalePlanTokenError as exc:
        if not isinstance(result, dict):
            result = {"ok": False, "error": str(exc)}
        try:
            db.update_account_plan_check(
                acc_id=account_id, result=result, expected_email=email,
                expected_token_generation=token_generation,
            )
        except Exception:
            logger.exception("[Plan] Không thể lưu trạng thái kiểm tra gói đã dừng: account_id=%s", account_id)
        logger.warning("[Plan] Ngừng sử dụng token đã thay đổi: account_id=%s", account_id)
        return result
    except Exception as exc:
        result = {
            "ok": False,
            "checked_at": local_now().isoformat(timespec="seconds"),
            "error": f"{type(exc).__name__}: {str(exc)[:180]}",
        }
        try:
            db.update_account_plan_check(
                acc_id=account_id, result=result, expected_email=email,
                expected_token_generation=token_generation,
            )
        except Exception:
            logger.exception("[Plan] Không thể lưu trạng thái lỗi kiểm tra gói trong nền: account_id=%s", account_id)
        logger.exception("[Plan] Lỗi kiểm tra gói trong nền: %s", email)
        return result
    finally:
        _QUEUE_SLOTS.release()


def run_sync_plan_check(
    *,
    account_id: int,
    email: str,
    access_token: str,
    trigger: str,
    browser_transport,
    timezone_offset_min: str = "-",
) -> dict:
    """Run the plan check synchronously inside a live authenticated browser.

    Called while the browser session that just changed 2FA/password is still
    open: the request goes through the browser's same-origin transport, so no
    proxy lease is acquired and the background queue is not involved.  A
    failure here must never undo the credential change that already succeeded.
    """
    account_id = int(account_id)
    email = str(email or "").strip()
    access_token = str(access_token or "").strip()
    if not access_token:
        return {"ok": False, "accepted": False, "error": "access token is missing"}
    if browser_transport is None:
        return {"ok": False, "accepted": False, "error": "browser transport is missing"}

    snapshot = db.get_account_token_snapshot(account_id, expected_email=email)
    plan_identity = {"expected_email": email}
    if snapshot is not None and str(snapshot["access_token"] or "").strip() == access_token:
        plan_identity["expected_token_generation"] = snapshot["token_generation"]

    if not db.claim_account_plan_check(acc_id=account_id, trigger=str(trigger or "manual")):
        logger.info("[Plan] Tài khoản đã có lượt kiểm tra gói đang chờ hoặc đang chạy, bỏ qua kiểm tra đồng bộ trên cùng trình duyệt: %s", email)
        return {"ok": False, "accepted": False, "busy": True, "error": "该账号正在查询套餐"}
    try:
        if not db.mark_account_plan_check_running(account_id):
            return {"ok": False, "accepted": False, "error": "账号已删除或套餐查询状态已被重置"}

        _wait_for_rate_slot()
        result = check_account_plan(
            access_token,
            proxy="",
            browser_transport=browser_transport,
            timezone_offset_min=str(timezone_offset_min or "-"),
        )
        token_metadata_saved: list[bool] = []
        saved = db.update_account_plan_check(
            acc_id=account_id, result=result, token_metadata_saved=token_metadata_saved, **plan_identity,
        )
        token_metadata_valid = bool(
            saved and token_metadata_saved and token_metadata_saved[0]
            and "expected_token_generation" in plan_identity
        )
        if token_metadata_valid:
            try:
                _require_current_token(account_id, email, access_token, plan_identity["expected_token_generation"])
            except _StalePlanTokenError:
                token_metadata_valid = False
        if not token_metadata_valid:
            result = {
                key: value for key, value in result.items()
                if key not in {
                    "email", "user_name", "user_id", "account_id", "exp", "claim_plan_type",
                    "token_expired", "token_expires_at", "needs_live_check",
                }
            }
        if result.get("ok"):
            logger.info(
                "[Plan] Kiểm tra gói trên cùng trình duyệt thành công: %s, plan=%s, plus_trial=%s, trigger=%s",
                email,
                result.get("current_plan_type") or "unknown",
                bool(result.get("plus_trial_eligible")),
                trigger,
            )
        else:
            logger.warning(
                "[Plan] Kiểm tra gói trên cùng trình duyệt thất bại: %s, trigger=%s, error=%s",
                email,
                trigger,
                result.get("error") or "lỗi không xác định",
            )
        return {"accepted": True, **result}
    except Exception as exc:  # plan lookup must not undo the credential change.
        result = {
            "ok": False,
            "accepted": False,
            "checked_at": local_now().isoformat(timespec="seconds"),
            "error": f"{type(exc).__name__}: {str(exc)[:180]}",
        }
        try:
            db.update_account_plan_check(
                acc_id=account_id, result=result, token_metadata_saved=None, **plan_identity,
            )
        except Exception:
            logger.exception("[Plan] Không thể lưu trạng thái lỗi kiểm tra gói trên cùng trình duyệt: account_id=%s", account_id)
        logger.exception("[Plan] Lỗi kiểm tra gói trên cùng trình duyệt: %s", email)
        return result


def enqueue_account_plan_check(
    *,
    account_id: int,
    email: str,
    access_token: str,
    trigger: str,
    proxy: str | None = None,
    proxy_lane_id: int | None = None,
    timezone_offset_min: str = "-",
) -> dict:
    """把查询放入统一线程池；重复查询或队列满时不提交。"""
    global _ACTIVE_TASKS
    account_id = int(account_id)
    email = str(email or "").strip()
    access_token = str(access_token or "").strip()
    if not access_token:
        return {"accepted": False, "busy": False, "error": "账号缺少 access_token"}
    snapshot = db.get_account_token_snapshot(account_id, expected_email=email)
    if snapshot is None or str(snapshot["access_token"] or "").strip() != access_token:
        return {"accepted": False, "busy": False, "error": "账号 token 已变更或安全操作正在进行"}
    token_generation = snapshot["token_generation"]
    if not _QUEUE_SLOTS.acquire(blocking=False):
        return {"accepted": False, "busy": False, "queue_full": True, "error": "套餐查询队列已满，请稍后重试"}

    if not db.claim_account_plan_check(acc_id=account_id, trigger=trigger):
        _QUEUE_SLOTS.release()
        return {"accepted": False, "busy": True, "error": "该账号正在查询套餐"}

    task_counted = False
    executor_to_shutdown = None
    try:
        with _EXECUTOR_LOCK:
            if _EXECUTOR is None:
                prepare_rotating_proxy_lanes(1, scope=PLAN_CHECK_PROXY_SCOPE)
            executor = _get_executor_locked()
            _ACTIVE_TASKS += 1
            task_counted = True
            future = executor.submit(
                _run_plan_check,
                account_id=account_id,
                email=email,
                access_token=access_token,
                trigger=str(trigger or "manual"),
                proxy=proxy,
                proxy_lane_id=proxy_lane_id,
                lease_owner_id=f"plan-check:{account_id}",
                timezone_offset_min=str(timezone_offset_min or "-"),
                token_generation=token_generation,
            )
    except Exception as exc:  # noqa: BLE001
        with _EXECUTOR_LOCK:
            if task_counted:
                _ACTIVE_TASKS -= 1
            executor_to_shutdown = _take_idle_executor_locked()
        if executor_to_shutdown is not None:
            executor_to_shutdown.shutdown(wait=False, cancel_futures=False)
        _QUEUE_SLOTS.release()
        result = {
            "ok": False,
            "checked_at": local_now().isoformat(timespec="seconds"),
            "error": f"套餐查询入队失败: {type(exc).__name__}: {str(exc)[:160]}",
        }
        db.update_account_plan_check(
            acc_id=account_id, result=result, expected_email=email,
            expected_token_generation=token_generation,
        )
        return {"accepted": False, "busy": False, "error": result["error"]}

    future.add_done_callback(_on_plan_check_done)

    return {
        "accepted": True,
        "busy": False,
        "account_id": account_id,
        "email": email,
        "status": "queued",
        "trigger": str(trigger or "manual"),
    }


def queue_settings() -> dict:
    return {
        "workers": _WORKERS,
        "queue_limit": _QUEUE_LIMIT,
        "min_interval": _float_setting("PLAN_CHECK_MIN_INTERVAL", 0.4, 0.0, 30.0),
        "jitter": _float_setting("PLAN_CHECK_JITTER", 0.3, 0.0, 30.0),
    }

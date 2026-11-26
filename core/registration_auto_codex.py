"""Synchronous plan check and Codex dispatch for a live registration browser."""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime, timezone

from config import register as _register_cfg
from core import db
from core.browser_registry import (
    is_live_browser_driver,
    normalize_driver,
    resolve_registration_driver,
)
from core.chatgpt_plan import PlanCheckBrowserTransport, check_account_plan
from core.registration_auto_pay153 import run_registration_auto_pay153

logger = logging.getLogger(__name__)


def configured_registration_driver() -> str:
    """Return the normalized registration driver from the live configuration."""
    from config import roxybrowser as _driver_cfg

    return resolve_registration_driver(_driver_cfg)


def registration_driver_uses_live_browser(driver: str | None = None) -> bool:
    """Return whether a registration driver owns a browser Codex must reuse."""
    return is_live_browser_driver(driver or configured_registration_driver())


def account_registration_driver(account: dict | None) -> str:
    """Read the driver persisted with an account, falling back to live config."""
    if isinstance(account, dict):
        direct = str(account.get("registration_driver") or "").strip().lower()
        if direct:
            return normalize_driver(direct)
        extra_json = account.get("extra_json")
        if isinstance(extra_json, str) and extra_json:
            import json

            try:
                extra = json.loads(extra_json)
            except (TypeError, ValueError, json.JSONDecodeError):
                extra = {}
            if isinstance(extra, dict):
                persisted = str(extra.get("registration_driver") or "").strip().lower()
                if persisted:
                    return normalize_driver(persisted)
    return configured_registration_driver()


def _skipped_codex(message: str) -> dict:
    return {"status": "skipped", "ok": True, "message": message}


def _failed_codex(message: str) -> dict:
    return {"status": "failed", "ok": False, "retryable": True, "message": message}


def _registration_plan_recheck_delay() -> float:
    from config import proxy as proxy_cfg

    try:
        value = float(getattr(proxy_cfg, "PLAN_CHECK_REGISTRATION_RECHECK_DELAY", 2.0) or 0.0)
    except (TypeError, ValueError):
        value = 2.0
    return max(0.0, min(30.0, value))


def _check_registration_plan(
    access_token: str,
    *,
    proxy: str | None,
    browser_transport: PlanCheckBrowserTransport | None,
    timezone_offset_min: str,
    strict_proxy: bool = False,
) -> dict:
    try:
        if strict_proxy:
            return check_account_plan(
                access_token,
                proxy=None,
                browser_transport=None,
                require_proxy=True,
                timezone_offset_min=timezone_offset_min,
            )
        request_kwargs = {
            "proxy": proxy,
            "timezone_offset_min": timezone_offset_min,
        }
        if browser_transport is not None:
            request_kwargs["browser_transport"] = browser_transport
        elif not str(proxy or "").strip():
            request_kwargs["require_proxy"] = True
        return check_account_plan(access_token, **request_kwargs)
    except Exception as exc:  # noqa: BLE001 - classify network failures for the retry boundary.
        return {
            "ok": False,
            "checked_at": datetime.now(tz=timezone.utc).isoformat(timespec="seconds"),
            "error": f"{type(exc).__name__}: {str(exc)[:180]}",
            "retryable": True,
        }


def _check_registration_plan_with_retry(
    access_token: str,
    *,
    proxy: str | None,
    browser_transport: PlanCheckBrowserTransport | None,
    timezone_offset_min: str,
    email: str,
    strict_proxy: bool = False,
) -> dict:
    plan_result = _check_registration_plan(
        access_token,
        proxy=proxy,
        browser_transport=browser_transport,
        timezone_offset_min=timezone_offset_min,
        strict_proxy=strict_proxy,
    )
    if plan_result.get("ok") or not plan_result.get("retryable"):
        return plan_result

    delay = _registration_plan_recheck_delay()
    retry_mode = "thử lại bằng phiên trình duyệt hiện tại" if browser_transport is not None else "thử lại qua mạng khác"
    logger.warning(
        "[Plan][Codex] Tra cứu gói tạm thời thất bại，lần 1/2，%.1fs sau sẽ %s：%s: %s",
        delay,
        retry_mode,
        email,
        plan_result.get("error") or "lỗi không xác định",
    )
    if delay > 0:
        time.sleep(delay)
    return _check_registration_plan(
        access_token,
        proxy=proxy,
        browser_transport=browser_transport,
        timezone_offset_min=timezone_offset_min,
        strict_proxy=strict_proxy,
    )


def run_registration_auto_codex(
    *,
    account_id: int,
    email: str,
    access_token: str,
    run_codex: Callable[[], dict],
    proxy: str | None = None,
    browser_transport: PlanCheckBrowserTransport | None = None,
    timezone_offset_min: str = "-",
    twofa_status: str = "active",
) -> dict:
    """Run the serialized post-registration plan/Codex flow.

    This is intentionally synchronous. The registration adapter still owns the
    browser here, so a background plan worker cannot race the adapter's cleanup
    and open a second browser for the same account.
    """
    from config import codex as _codex_cfg

    auto_plan_enabled = bool(
        getattr(_register_cfg, "AUTO_PLAN_CHECK_AFTER_REGISTER", False)
    )
    auto_free_codex_enabled = bool(
        getattr(_register_cfg, "AUTO_CODEX_FOR_FREE_AFTER_REGISTER", False)
    )
    auto_pay153_enabled = bool(
        getattr(_register_cfg, "AUTO_PAY153_FOR_FREE_TRIAL_AFTER_REGISTER", False)
    )
    generic_codex_enabled = bool(getattr(_codex_cfg, "ENABLE_CODEX_AUTO", False))
    if not (auto_plan_enabled or auto_free_codex_enabled or auto_pay153_enabled or generic_codex_enabled):
        return {
            "plan": None,
            "pay153": _skipped_codex("Đã tắt kiểm tra gói, PAY.153 và Codex tự động sau đăng ký"),
            "codex": _skipped_codex("Đã tắt kiểm tra gói và Codex tự động sau đăng ký"),
        }

    twofa_state = str(twofa_status or "").strip().lower()
    twofa_required = auto_plan_enabled or auto_free_codex_enabled or generic_codex_enabled
    if twofa_state != "active" and twofa_required:
        message = f"2FA chưa active (trạng thái hiện tại={twofa_state or 'unknown'}), không được kiểm tra gói hoặc khởi động Codex"
        logger.error("[Plan][Codex] %s: account_id=%s email=%s", message, account_id, email)
        return {
            "plan": None,
            "pay153": _failed_codex(message),
            "codex": _failed_codex(message),
        }

    account_id = int(account_id)
    if not db.claim_account_plan_check(acc_id=account_id, trigger="registration_auto"):
        message = "Tác vụ khác đang kiểm tra gói tài khoản, dừng luồng tuần tự sau đăng ký"
        logger.warning("[Plan][Codex] %s: account_id=%s email=%s", message, account_id, email)
        return {"plan": None, "pay153": _failed_codex(message), "codex": _failed_codex(message)}
    if not db.mark_account_plan_check_running(account_id):
        message = "Không thể chuyển kiểm tra gói tài khoản sang trạng thái thực thi, dừng luồng tuần tự sau đăng ký"
        logger.warning("[Plan][Codex] %s: account_id=%s email=%s", message, account_id, email)
        return {"plan": None, "pay153": _failed_codex(message), "codex": _failed_codex(message)}

    # Package lookup is always isolated from the registration browser route.
    # PAY.153 adds a checkout side effect, but the plan lookup itself follows
    # the same rotating-proxy/proxy-pool contract for every trigger.
    strict_proxy = True
    plan_result = _check_registration_plan_with_retry(
        access_token,
        proxy=None if strict_proxy else proxy,
        browser_transport=None if strict_proxy else browser_transport,
        timezone_offset_min=timezone_offset_min,
        email=email,
        strict_proxy=strict_proxy,
    )
    db.update_account_plan_check(acc_id=account_id, result=plan_result)

    if not bool(plan_result.get("ok")):
        message = f"Kiểm tra gói thất bại, chưa khởi động Codex dùng cùng trình duyệt: {plan_result.get('error') or 'lỗi không xác định'}"
        logger.warning("[Plan][Codex] %s: %s", email, message)
        return {"plan": plan_result, "pay153": _failed_codex(message), "codex": _failed_codex(message)}

    pay153_result = _skipped_codex("PAY.153 注册后自动流程已关闭")
    if auto_pay153_enabled:
        pay153_result = run_registration_auto_pay153(
            account_id=account_id,
            email=email,
            access_token=access_token,
            proxy=proxy,
            browser_transport=browser_transport,
            plan_result=plan_result,
        )

    plan = str(plan_result.get("current_plan_type") or "").strip().lower()
    if auto_free_codex_enabled:
        if plan != "free":
            message = f"Gói hiện tại là {plan or 'unknown'}, bỏ qua Free Codex OAuth tự động"
            logger.info("[Plan][Codex] %s: %s", email, message)
            return {"plan": plan_result, "pay153": pay153_result, "codex": _skipped_codex(message)}
        if plan_result.get("plus_trial_eligible") is not False:
            message = "Tài khoản Free có quyền dùng thử Plus hoặc chưa xác định, bỏ qua Codex OAuth tự động"
            logger.info("[Plan][Codex] %s: %s", email, message)
            return {"plan": plan_result, "pay153": pay153_result, "codex": _skipped_codex(message)}

        logger.info("[Plan][Codex] Đã xác nhận Free và không có bản dùng thử Plus，tái sử dụng trình duyệt đăng ký hiện tại để thực hiện OAuth: %s", email)
        codex_result = run_codex()
        return {"plan": plan_result, "pay153": pay153_result, "codex": codex_result}

    if generic_codex_enabled:
        logger.info("[Plan][Codex] Tra cứu gói hoàn tất，khởi động Codex OAuth dùng chung: %s", email)
        codex_result = run_codex()
        return {"plan": plan_result, "pay153": pay153_result, "codex": codex_result}

    return {
        "plan": plan_result,
        "pay153": pay153_result,
        "codex": _skipped_codex("Đã hoàn tất kiểm tra gói, Codex Free tự động đã tắt"),
    }

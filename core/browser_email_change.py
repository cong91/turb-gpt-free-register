"""Browser lifecycle for credential-driven ChatGPT email changes."""
from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

from core import db, twofa_change_cleanup
from core.browser_chatgpt_session import _read_chatgpt_session_once
from core.browser_profile import configured_browser_profile_provider, open_browser_profile
from core.browser_session_cookies import capture_browser_cookies
from core.email_change import EmailChangeConfirmationError, EmailChangeInput, change_email_in_browser
from core.personal_info_security_cleanup import run_pre_change_security_cleanup
from core.rotating_proxy_runtime import (
    EMAIL_CHANGE_PROXY_SCOPE,
    prepare_rotating_proxy_lanes,
    release_rotating_proxy,
    resolve_rotating_proxy,
)

logger = logging.getLogger(__name__)
_EMAIL_CHANGE_RESTART_ATTEMPTS = 2


def _redacted_error(exc: Exception, item: EmailChangeInput) -> str:
    message = f"{type(exc).__name__}: {str(exc)[:300]}"
    for secret in (item.password, item.totp_secret, item.code_url):
        if secret:
            message = message.replace(secret, "[redacted]")
    return re.sub(r"\b\d{6,8}\b", "[redacted-code]", message)


def run_email_change(
    item: EmailChangeInput,
    *,
    proxy_lane_id: int | None = None,
    login_codex_after_change: bool = False,
) -> dict[str, object]:
    """Run one email change with bounded fresh-profile recovery."""
    last_result: dict[str, object] = {"ok": False}
    for attempt in range(_EMAIL_CHANGE_RESTART_ATTEMPTS):
        profile = None
        rotating_proxy: str | None = None
        try:
            active_proxy = resolve_rotating_proxy(None, scope=EMAIL_CHANGE_PROXY_SCOPE, lane_id=proxy_lane_id)
            rotating_proxy = active_proxy
            if active_proxy is not None and configured_browser_profile_provider() == "skyvern":
                return {
                    "ok": False,
                    "persisted": False,
                    "old_email": item.old_email,
                    "new_email": item.new_email,
                    "retryable": False,
                    "error": "Skyvern không hỗ trợ route proxy hiện tại; chưa bắt đầu đổi email. Hãy chọn route direct rõ ràng hoặc provider hỗ trợ proxy.",
                }
            profile = open_browser_profile(proxy=active_proxy) if active_proxy is not None else open_browser_profile()
            # Phase 1: Login -> remove all passkeys -> logout all devices BEFORE changing email.
            pre_cleanup = run_pre_change_security_cleanup(
                profile.driver,
                email=item.old_email,
                password=item.password,
                totp_secret=item.totp_secret,
            )
            if (
                pre_cleanup.get("status") != "complete"
                or pre_cleanup.get("passkeys_removed") is not True
                or pre_cleanup.get("logout_all_confirmed") is not True
            ):
                diag = str(pre_cleanup.get("diagnostic_code") or pre_cleanup.get("error") or "cleanup_failed")
                result = {
                    "ok": False,
                    "persisted": False,
                    "old_email": item.old_email,
                    "new_email": item.new_email,
                    "browser_provider": profile.provider,
                    "security_cleanup_required": True,
                    "security_cleanup": pre_cleanup,
                    "diagnostic_code": diag,
                    "retryable": pre_cleanup.get("retryable") is True,
                    "error": diag,
                }
                last_result = result
                if login_codex_after_change:
                    from core.personal_info_codex import skipped_personal_info_codex

                    result["codex"] = skipped_personal_info_codex(
                        item.new_email,
                        "Bỏ qua: dọn dẹp bảo mật trước khi đổi email chưa hoàn tất.",
                    )
                if not result.get("retryable") or attempt + 1 >= _EMAIL_CHANGE_RESTART_ATTEMPTS:
                    return result
                continue

            # Phase 2: Fresh login -> change email -> keep session alive to save live token & cookies.
            result = change_email_in_browser(profile.driver, item, keep_session=True)
            result["browser_provider"] = profile.provider
            result["security_cleanup_required"] = True
            result["security_cleanup"] = pre_cleanup
            last_result = result
            if not bool(result.get("ok")):
                result.setdefault("persisted", False)
                if login_codex_after_change:
                    from core.personal_info_codex import skipped_personal_info_codex

                    result["codex"] = skipped_personal_info_codex(
                        item.new_email,
                        "Bỏ qua: thao tác đổi email chưa thành công; trạng thái đổi email được giữ nguyên.",
                    )
                if not result.get("retryable", True) or attempt + 1 >= _EMAIL_CHANGE_RESTART_ATTEMPTS:
                    return result
                continue

            fresh_access_token = ""
            try:
                session = _read_chatgpt_session_once(profile.driver)
                user = session.get("user") if isinstance(session, dict) else None
                session_email = str(user.get("email") or "").strip().casefold() if isinstance(user, dict) else ""
                candidate_token = str(session.get("accessToken") or "").strip() if isinstance(session, dict) else ""
                if candidate_token and session_email == item.new_email.strip().casefold():
                    fresh_access_token = candidate_token
                else:
                    fresh_access_token = twofa_change_cleanup.ensure_browser_identity(
                        profile.driver,
                        email=item.new_email,
                        password=item.password,
                        totp_secret=item.totp_secret,
                    )
            except Exception as exc:  # noqa: BLE001 - email change already succeeded remotely.
                logger.warning("[EmailChange] Không lấy lại được accessToken sau khi đổi email: %s", type(exc).__name__)
            session_cookies = capture_browser_cookies(profile.driver)

            try:
                persisted = db.update_account_email(
                    item.old_email,
                    item.new_email,
                    access_token=fresh_access_token or None,
                    session_cookies=session_cookies or None,
                )
            except Exception as exc:
                persisted = False
                result["warning"] = _redacted_error(exc, item)
            result["persisted"] = persisted
            result["access_token_saved"] = bool(persisted and fresh_access_token)
            result["cookies_saved"] = bool(persisted and session_cookies)
            if persisted:
                try:
                    updated = db.get_account_by_email(item.new_email)
                    if updated and updated.get("id") is not None:
                        result["account_id"] = int(updated["id"])
                except Exception as exc:
                    result["warning"] = _redacted_error(exc, item)
            source_email = item.gmail_source_email or item.new_email
            try:
                if db.get_gmail_api_url_email_by_email(source_email):
                    db.release_gmail_api_url_email(source_email, "used", "account email changed")
            except Exception as exc:
                result["warning"] = result.get("warning") or _redacted_error(exc, item)
            if not persisted:
                result["warning"] = result.get("warning") or "source account was not found in local persistence"
                result["retryable"] = False
                if login_codex_after_change:
                    try:
                        from core.personal_info_codex import skipped_personal_info_codex

                        result["codex"] = skipped_personal_info_codex(
                            item.new_email,
                            "Bỏ qua: đổi email chưa được lưu vào tài khoản cục bộ; trạng thái đổi email được giữ nguyên.",
                        )
                    except Exception:
                        result["codex"] = {
                            "status": "skipped",
                            "ok": False,
                            "reason": "Bỏ qua: đổi email chưa được lưu vào tài khoản cục bộ.",
                            "status_persisted": False,
                        }
            elif login_codex_after_change:
                try:
                    from core.personal_info_codex import run_personal_info_codex_and_record

                    result["codex"] = run_personal_info_codex_and_record(
                        email=item.new_email,
                        profile=profile,
                        active_proxy=active_proxy,
                        password=item.password,
                        totp_secret=item.totp_secret,
                    )
                except Exception:
                    result["retryable"] = False
                    result["codex"] = {
                        "status": "failed",
                        "ok": False,
                        "reason": "Đăng nhập Codex thất bại; thao tác đổi email vẫn thành công.",
                    }
                    try:
                        from core.personal_info_codex import record_personal_info_codex

                        record_personal_info_codex(item.new_email, result["codex"])
                    except Exception:
                        result["codex"]["status_persisted"] = False
            return result
        except EmailChangeConfirmationError as exc:
            return {
                "ok": False,
                "old_email": item.old_email,
                "new_email": item.new_email,
                "persisted": False,
                "retryable": False,
                "remote_state_uncertain": True,
                "error": _redacted_error(exc, item),
            }
        except Exception as exc:
            last_result = {"ok": False, "old_email": item.old_email, "new_email": item.new_email, "error": _redacted_error(exc, item), "retryable": True}
            if attempt + 1 >= _EMAIL_CHANGE_RESTART_ATTEMPTS:
                return last_result
        finally:
            if profile is not None:
                try:
                    profile.close()
                except Exception:
                    logger.debug("Browser driver cleanup failed")
                try:
                    profile.cleanup()
                except Exception:
                    logger.debug("Browser profile cleanup failed")
            if rotating_proxy is not None:
                release_rotating_proxy(
                    scope=EMAIL_CHANGE_PROXY_SCOPE,
                    lane_id=proxy_lane_id,
                    proxy_url=rotating_proxy,
                )
    return last_result


def run_email_change_batch(
    items: list[EmailChangeInput],
    *,
    workers: int = 1,
    login_codex_after_change: bool = False,
) -> list[dict[str, object]]:
    """Run different Gmail APIs concurrently while serializing each shared OTP URL."""
    grouped: dict[str, list[tuple[int, EmailChangeInput]]] = {}
    for index, item in enumerate(items):
        grouped.setdefault(item.code_url, []).append((index, item))

    def run_group(
        group: list[tuple[int, EmailChangeInput]],
        proxy_lane_id: int,
    ) -> list[tuple[int, dict[str, object]]]:
        from config import proxy as proxy_config

        rotating_enabled = bool(getattr(proxy_config, "ROTATING_PROXY_ENABLED", False))
        return [
            (
                index,
                run_email_change(item, proxy_lane_id=proxy_lane_id, login_codex_after_change=login_codex_after_change)
                if rotating_enabled and login_codex_after_change
                else run_email_change(item, proxy_lane_id=proxy_lane_id)
                if rotating_enabled
                else run_email_change(item, login_codex_after_change=login_codex_after_change)
                if login_codex_after_change
                else run_email_change(item),
            )
            for index, item in group
        ]

    max_workers = max(1, min(4, int(workers or 1), len(grouped) or 1))
    if grouped:
        prepare_rotating_proxy_lanes(max_workers, scope=EMAIL_CHANGE_PROXY_SCOPE)
    results: list[dict[str, object] | None] = [None] * len(items)
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="email-change") as executor:
        futures = [
            executor.submit(run_group, group, lane_id % max_workers)
            for lane_id, group in enumerate(grouped.values())
        ]
        for future in as_completed(futures):
            for index, result in future.result():
                results[index] = result
    return [result for result in results if result is not None]

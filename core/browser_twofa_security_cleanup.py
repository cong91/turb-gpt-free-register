"""Orchestrate browser-only security cleanup on the caller's existing session."""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from core import (
    browser_chatgpt_session,
    browser_twofa_security_logout,
    browser_twofa_security_passkeys,
    personal_info_codex,
)
from core.twofa_diagnostics import safe_twofa_diagnostic_code
from core.browser_twofa_security_context import (
    _POLL_DELAY_SECONDS,
    PinnedBrowserContext,
    _checkpoint,
    _CheckpointCallbackFailure,
    _CleanupError,
    _report_progress,
    _summary,
)

_PASSKEYS_URL = "https://chatgpt.com/settings/security?view=passkeys"
_SESSIONS_URL = "https://chatgpt.com/settings/security?view=sessions"
_ALLOWED_RESUME_STAGES = frozenset(
    {"pending", "passkey_submitted", "passkeys_removed", "logout_submitted", "uncertain"}
)
_UNCERTAIN_RESUME_STAGES = frozenset({"passkey_submitted", "logout_submitted", "uncertain"})
_SAFE_ERROR_CODES = frozenset(
    {
        "action_uncertain",
        "browser_session_missing",
        "checkpoint_failed",
        "checkpoint_required",
        "cleanup_failed",
        "confirmation_missing",
        "identity_verification_failed",
        "logout_postcondition_unknown",
        "logout_state_unknown",
        "navigation_failed",
        "passkey_action_limit",
        "passkey_postcondition_unknown",
        "passkey_state_unknown",
        "resume_requires_reconciliation",
        "resume_stage_unknown",
        "step_up_credentials_missing",
        "step_up_failed",
        "step_up_timeout",
        "untrusted_chatgpt_url",
    }
)


def _safe_result(
    status: str,
    *,
    passkeys_removed: bool = False,
    logout_all_confirmed: bool = False,
    removed_count: int = 0,
    error: str | None = None,
    retryable: bool = False,
) -> dict[str, object]:
    count = removed_count if type(removed_count) is int and removed_count >= 0 else 0
    return {
        "status": status if status in {"complete", "failed", "uncertain"} else "failed",
        "passkeys_removed": passkeys_removed is True,
        "logout_all_confirmed": logout_all_confirmed is True,
        "removed_count": count,
        "error": error if isinstance(error, str) and error in _SAFE_ERROR_CODES else None,
        "retryable": retryable is True,
    }


def _is_exact_chatgpt_url(url: object, expected_query: str) -> bool:
    try:
        parsed = urlsplit(str(url or ""))
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.hostname == "chatgpt.com"
        and parsed.port in (None, 443)
        and parsed.username is None
        and parsed.password is None
        and parsed.path == "/settings/security"
        and parse_qsl(parsed.query, keep_blank_values=True) == [("view", expected_query)]
        and not parsed.fragment
    )


def _require_driver(driver: Any) -> None:
    if driver is None or not callable(getattr(driver, "get", None)) or not callable(
        getattr(driver, "execute_script", None)
    ):
        raise _CleanupError("browser_session_missing")


def _navigate(driver: Any, url: str, expected_query: str) -> None:
    try:
        driver.get(url)
        current_url = getattr(driver, "current_url", "")
    except Exception as exc:  # Do not expose provider/browser details.
        raise _CleanupError("navigation_failed") from exc
    if not _is_exact_chatgpt_url(current_url, expected_query):
        raise _CleanupError("untrusted_chatgpt_url")


def _require_context(driver: Any, browser_context: PinnedBrowserContext, *, submitted: bool) -> None:
    if not browser_context.is_current(driver):
        raise _CleanupError("action_uncertain" if submitted else "identity_verification_failed", submitted=submitted)


def _verify_empty_passkeys(driver: Any, browser_context: PinnedBrowserContext) -> None:
    """Reconfirm a resumed checkpoint without submitting any destructive action."""
    for attempt in range(2):
        if attempt:
            time.sleep(_POLL_DELAY_SECONDS)
        _require_context(driver, browser_context, submitted=False)
        try:
            state = browser_twofa_security_passkeys._inspect_passkey_view(driver)
        finally:
            _require_context(driver, browser_context, submitted=False)
        if (
            not isinstance(state, dict)
            or state.get("loaded") is not True
            or state.get("loading")
            or state.get("error")
            or state.get("ambiguous") is not False
            or state.get("empty") is not True
            or not isinstance(state.get("rows"), list)
            or state["rows"] != []
        ):
            raise _CleanupError("passkey_state_unknown")


def _verify_active_identity(driver: Any, expected_email: str) -> None:
    """Read identity only from the existing trusted top-level browser tab."""
    try:
        url = str(driver.current_url or "")
        handle = driver.current_window_handle
        if not browser_chatgpt_session.is_chatgpt_app_page(url):
            raise _CleanupError("identity_verification_failed")
        session = browser_chatgpt_session._read_session_via_page(driver, url, 5000)
        if driver.current_window_handle != handle or driver.current_url != url:
            raise _CleanupError("identity_verification_failed")
        personal_info_codex._matches_identity(session, expected_email)
    except _CleanupError:
        raise
    except Exception as exc:
        raise _CleanupError("identity_verification_failed") from exc


def run_twofa_security_cleanup(
    driver: Any,
    *,
    expected_email: str,
    password: str,
    totp_secret: str,
    resume_stage: str = "pending",
    checkpoint: Callable[[str, dict[str, object]], object] | None = None,
    progress: Callable[..., object] | None = None,
) -> dict[str, object]:
    """Remove passkeys and log out all devices through the current browser UI."""
    stage = str(resume_stage or "pending").strip().casefold()
    if stage not in _ALLOWED_RESUME_STAGES:
        return _safe_result("failed", error="resume_stage_unknown", retryable=False)
    try:
        _require_driver(driver)
    except _CleanupError as exc:
        return _safe_result("failed", error=exc.code, retryable=False)

    browser_context = PinnedBrowserContext(driver)
    try:
        _require_context(driver, browser_context, submitted=False)
        _verify_active_identity(driver, expected_email)
        _require_context(driver, browser_context, submitted=False)
    except Exception:  # noqa: BLE001 - identity errors must never expose provider details.
        return _safe_result(
            "uncertain" if stage in _UNCERTAIN_RESUME_STAGES else "failed",
            passkeys_removed=stage == "logout_submitted",
            error="identity_verification_failed", retryable=False,
        )

    if stage in _UNCERTAIN_RESUME_STAGES:
        return _safe_result(
            "uncertain",
            passkeys_removed=stage == "logout_submitted",
            logout_all_confirmed=False,
            removed_count=0,
            error="resume_requires_reconciliation",
            retryable=False,
        )

    removed_count = 0
    resuming_passkeys_removed = stage == "passkeys_removed"
    passkeys_removed = False
    submitted = False

    def guarded_checkpoint(next_stage: str, facts: dict[str, object]) -> None:
        nonlocal submitted
        _require_context(driver, browser_context, submitted=submitted)
        if next_stage in {"passkey_submitted", "logout_submitted"}:
            submitted = True
        try:
            if checkpoint is not None:
                checkpoint(next_stage, facts)
        finally:
            _require_context(driver, browser_context, submitted=submitted)

    def verify_identity() -> None:
        _require_context(driver, browser_context, submitted=submitted)
        try:
            _verify_active_identity(driver, expected_email)
        except Exception as exc:  # Do not expose identity or browser details.
            raise _CleanupError("identity_verification_failed", submitted=submitted) from exc
        finally:
            _require_context(driver, browser_context, submitted=submitted)

    def navigate(url: str, expected_query: str) -> None:
        _require_context(driver, browser_context, submitted=submitted)
        try:
            _navigate(driver, url, expected_query)
        finally:
            _require_context(driver, browser_context, submitted=submitted)
        verify_identity()

    action_checkpoint = guarded_checkpoint if checkpoint is not None else None
    try:
        try:
            navigate(_PASSKEYS_URL, "passkeys")
            if resuming_passkeys_removed:
                _verify_empty_passkeys(driver, browser_context)
                passkeys_removed = True
            else:
                _require_context(driver, browser_context, submitted=submitted)
                try:
                    removed_count = browser_twofa_security_passkeys.remove_all_passkeys(
                        driver,
                        password=password,
                        totp_secret=totp_secret,
                        checkpoint=action_checkpoint,
                        progress=progress,
                        browser_context=browser_context,
                    )
                    if type(removed_count) is int and removed_count > 0:
                        submitted = True
                finally:
                    _require_context(driver, browser_context, submitted=submitted)
                passkeys_removed = True
            navigate(_SESSIONS_URL, "sessions")
            _report_progress(progress, "logging out all devices")
            verify_identity()
            _require_context(driver, browser_context, submitted=submitted)
            try:
                browser_twofa_security_logout.logout_all(
                    driver,
                    password=password,
                    totp_secret=totp_secret,
                    checkpoint=action_checkpoint,
                    removed_count=removed_count,
                    browser_context=browser_context,
                )
                submitted = True
            finally:
                _require_context(driver, browser_context, submitted=submitted)
        except _CheckpointCallbackFailure:
            _require_context(driver, browser_context, submitted=submitted)
            raise

        summary = _summary(True, True, removed_count)
        _require_context(driver, browser_context, submitted=submitted)
        try:
            _checkpoint(
                action_checkpoint,
                "complete",
                passkeys_removed=True,
                logout_all_confirmed=True,
                removed_count=removed_count,
            )
        except Exception:  # noqa: BLE001 - UI is logged out but durable completion is unknown.
            _require_context(driver, browser_context, submitted=submitted)
            return _safe_result(
                "uncertain",
                passkeys_removed=True,
                logout_all_confirmed=True,
                removed_count=removed_count,
                error="checkpoint_failed",
                retryable=False,
            )
        _require_context(driver, browser_context, submitted=submitted)
        return _safe_result(
            "complete",
            passkeys_removed=bool(summary["passkeys_removed"]),
            logout_all_confirmed=bool(summary["logout_all_confirmed"]),
            removed_count=int(summary["removed_count"]),
            error=None,
            retryable=False,
        )
    except _CheckpointCallbackFailure as exc:
        raise exc.original
    except _CleanupError as exc:
        uncertain = exc.submitted or exc.code in {
            "action_uncertain",
            "passkey_postcondition_unknown",
            "logout_postcondition_unknown",
            "step_up_failed",
            "step_up_timeout",
        }
        return _safe_result(
            "uncertain" if uncertain else "failed",
            passkeys_removed=passkeys_removed,
            logout_all_confirmed=False,
            removed_count=removed_count,
            error=exc.code,
            retryable=not uncertain and stage != "passkeys_removed" and exc.code in {
                "passkey_state_unknown",
                "logout_state_unknown",
                "passkey_action_limit",
            },
        )
    except Exception:  # noqa: BLE001 - no raw browser/provider details cross the boundary.
        return _safe_result(
            "uncertain" if submitted else "failed",
            passkeys_removed=passkeys_removed,
            logout_all_confirmed=False,
            removed_count=removed_count,
            error="action_uncertain" if submitted else "cleanup_failed",
            retryable=False,
        )

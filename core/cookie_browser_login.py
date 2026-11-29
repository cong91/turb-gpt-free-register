"""Interactive browser launch using an account's saved ChatGPT session cookies."""
from __future__ import annotations

import logging
import threading
import time
import uuid
from contextlib import ExitStack, nullcontext
from typing import Any

from core import db
from core.account_network import preferred_account_proxy
from core.browser_profile import (
    BrowserProfileSession,
    configured_browser_profile_provider,
    open_browser_profile,
)
from core.browser_session_cookies import (
    _dedupe_cookies,
    apply_browser_cookies,
    clear_browser_cookies,
)

logger = logging.getLogger(__name__)

CHATGPT_HOME_URL = "https://chatgpt.com/"
COOKIE_BROWSER_PROXY_SCOPE = "cookie_browser_login"
_DEFAULT_STARTUP_TIMEOUT_SECONDS = 120.0
_DEFAULT_WATCH_POLL_INTERVAL = 1.0

_SESSIONS_LOCK = threading.Lock()
_ACTIVE_SESSIONS: dict[str, dict[str, Any]] = {}


def _extract_live_url(profile: BrowserProfileSession) -> str:
    info = profile.session_info
    if info is None:
        return ""
    for attr in ("live_url", "liveUrl", "session_url", "viewer_url"):
        val = getattr(info, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    raw = getattr(info, "raw", None)
    if isinstance(raw, dict):
        for key in ("live_url", "liveUrl", "session_url", "viewer_url"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _is_browser_alive(profile: BrowserProfileSession) -> bool:
    """Return True while the opened interactive browser window is still open."""
    driver = profile.driver
    if driver is None:
        return False

    # Playwright adapters always expose `.context`. Never touch `.browser` on a
    # Selenium WebDriver: Selenium 4 defines a BiDi `.browser` property that
    # raises WebDriverException when attached via debuggerAddress without BiDi.
    context = getattr(driver, "context", None)
    if context is not None:
        try:
            browser = getattr(driver, "browser", None)
            is_connected = getattr(browser, "is_connected", None)
            if callable(is_connected) and not is_connected():
                return False
            pages = getattr(context, "pages", None)
            if pages is not None:
                return len(pages) > 0
            return True
        except Exception:  # noqa: BLE001 - browser/context closed by user.
            return False

    try:
        handles = driver.window_handles
        return bool(handles)
    except Exception:  # noqa: BLE001 - Selenium window/session closed by user.
        return False


def _wait_browser_poll(profile: BrowserProfileSession, sleep_step: float) -> None:
    """Wait between liveness checks while pumping Playwright's sync dispatcher."""
    driver = profile.driver
    context = getattr(driver, "context", None)
    if context is not None:
        try:
            pages = getattr(context, "pages", None) or []
            if pages:
                wait_fn = getattr(pages[0], "wait_for_timeout", None)
                if callable(wait_fn):
                    wait_fn(max(50, int(sleep_step * 1000)))
                    return
        except Exception:  # noqa: BLE001 - target/page closed while pumping dispatcher.
            return
    time.sleep(sleep_step)


def _cleanup_profile(profile: BrowserProfileSession | None) -> None:
    if profile is None:
        return
    try:
        profile.close()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[CookieBrowser] Đóng driver thất bại: %s", exc)
    try:
        profile.cleanup()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[CookieBrowser] Dọn profile thất bại: %s", exc)


def list_active_cookie_browser_sessions() -> list[dict[str, Any]]:
    """Return metadata of currently open interactive cookie browser sessions."""
    with _SESSIONS_LOCK:
        return [dict(item) for item in _ACTIVE_SESSIONS.values()]


def launch_cookie_browser_login(
    acc_id: int,
    *,
    target_url: str = CHATGPT_HOME_URL,
    startup_timeout: float = _DEFAULT_STARTUP_TIMEOUT_SECONDS,
    poll_interval: float = _DEFAULT_WATCH_POLL_INTERVAL,
) -> dict[str, Any]:
    """Open the configured browser, inject saved cookies, and navigate to ChatGPT.

    The browser and its proxy lease are kept alive in a background daemon thread
    until the user closes the browser window.
    """
    row = db.get_account(int(acc_id))
    if row is None:
        return {"ok": False, "status": 404, "error": "Tài khoản không tồn tại"}

    email = str(row.get("email") or "").strip()
    raw_cookies = row.get("session_cookies")
    normalized_cookies = _dedupe_cookies(raw_cookies) if isinstance(raw_cookies, list) else []
    if not normalized_cookies:
        return {
            "ok": False,
            "status": 400,
            "error": "Tài khoản này chưa có cookie phiên ChatGPT đã lưu",
        }

    try:
        provider = configured_browser_profile_provider()
    except RuntimeError as exc:
        return {
            "ok": False,
            "status": 400,
            "error": (
                "Cấu hình trình duyệt hiện tại không hỗ trợ mở cửa sổ trực tiếp "
                "(hãy chọn roxy / cloak / browser_use / skyvern trong Cài đặt)"
            ),
            "detail": str(exc),
        }

    session_id = uuid.uuid4().hex
    ready = threading.Event()
    cancelled = threading.Event()
    outcome: dict[str, Any] = {}

    def _worker() -> None:
        profile: BrowserProfileSession | None = None
        launched = False
        try:
            with ExitStack() as stack:
                if provider == "skyvern":
                    active_proxy, network_route = stack.enter_context(nullcontext((None, "skyvern")))
                else:
                    active_proxy, network_route = stack.enter_context(
                        preferred_account_proxy(
                            None,
                            rotating_scope=COOKIE_BROWSER_PROXY_SCOPE,
                            lease_owner_id=f"cookie-browser:{acc_id}:{session_id}",
                        )
                    )

                logger.info(
                    "[CookieBrowser] Mở trình duyệt bằng cookie: acc_id=%s email=%s provider=%s route=%s cookies=%s",
                    acc_id,
                    email,
                    provider,
                    network_route,
                    len(normalized_cookies),
                )
                profile = open_browser_profile(proxy=active_proxy, headless=False)
                if cancelled.is_set():
                    return
                clear_browser_cookies(profile.driver)
                applied = apply_browser_cookies(profile.driver, normalized_cookies)
                if applied <= 0:
                    raise RuntimeError("Không nạp được cookie hợp lệ nào vào trình duyệt")

                profile.driver.get(target_url)
                if cancelled.is_set():
                    return

                live_url = _extract_live_url(profile)
                payload: dict[str, Any] = {
                    "ok": True,
                    "status": 200,
                    "session_id": session_id,
                    "account_id": int(acc_id),
                    "email": email,
                    "provider": profile.provider,
                    "network_route": network_route,
                    "applied_cookies": applied,
                    "url": target_url,
                    "message": f"Đã mở trình duyệt ({profile.provider}) với {applied} cookie cho {email}",
                }
                if live_url:
                    payload["live_url"] = live_url

                with _SESSIONS_LOCK:
                    _ACTIVE_SESSIONS[session_id] = {
                        "session_id": session_id,
                        "account_id": int(acc_id),
                        "email": email,
                        "provider": profile.provider,
                        "network_route": network_route,
                        "applied_cookies": applied,
                        "started_at": time.time(),
                    }

                outcome.update(payload)
                launched = True
                ready.set()

                sleep_step = max(0.05, float(poll_interval))
                while not cancelled.is_set() and _is_browser_alive(profile):
                    _wait_browser_poll(profile, sleep_step)
                logger.info(
                    "[CookieBrowser] Trình duyệt đã đóng, giải phóng tài nguyên: acc_id=%s email=%s session=%s",
                    acc_id,
                    email,
                    session_id[:8],
                )
        except Exception as exc:  # noqa: BLE001 - surface startup failures cleanly.
            logger.warning(
                "[CookieBrowser] Lỗi phiên trình duyệt cookie (acc_id=%s email=%s): %s: %s",
                acc_id,
                email,
                type(exc).__name__,
                exc,
            )
            if not launched and not cancelled.is_set():
                outcome.update({
                    "ok": False,
                    "status": 500,
                    "error": f"Không thể mở trình duyệt bằng cookie: {exc}",
                })
                ready.set()
        finally:
            with _SESSIONS_LOCK:
                _ACTIVE_SESSIONS.pop(session_id, None)
            _cleanup_profile(profile)

    thread = threading.Thread(
        target=_worker,
        name=f"cookie-browser-{acc_id}-{session_id[:6]}",
        daemon=True,
    )
    thread.start()

    if not ready.wait(timeout=max(0.05, float(startup_timeout))):
        cancelled.set()
        return {
            "ok": False,
            "status": 504,
            "error": "Quá thời gian chờ mở trình duyệt và nạp cookie",
        }
    return dict(outcome)

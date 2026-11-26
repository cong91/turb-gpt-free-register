"""Read and confirm a ChatGPT session in the current browser profile."""
from __future__ import annotations

import logging
import time
from urllib.parse import unquote, urlsplit

from core.browser_page_actions import _log_prefix
from core.browser_selenium_adapter import SeleniumPageDriver

logger = logging.getLogger(__name__)

_SESSION_BANNER_REFRESH_AFTER = 5
_SESSION_EMPTY_REFRESH_AFTER = 5
_POLL_INTERVAL = 2.0
_READ_TIMEOUT_MS = 5000
_RELOAD_TIMEOUT = 10
_ROXY_REOPEN_TIMEOUT = 35
_PROFILE_HANDOFF_ATTEMPTS = 2
_PROFILE_HANDOFF_PATHS = {
    "/about-you", "/profile", "/create-account/about", "/create-account/profile", "/signup/profile",
}
_APP_ROUTE_ROOTS = {"", "c", "g", "gpts", "home", "settings"}


class EmptyChatGPTSessionError(RuntimeError):
    """ChatGPT kept returning an empty session instead of confirming login."""


def _current_url(driver) -> str:
    try:
        return str(driver.current_url or "")
    except Exception:  # noqa: BLE001 - drivers can lose a page during a redirect.
        return ""


def _chatgpt_path(url: str) -> str | None:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme == "https" and parsed.netloc.casefold() in {"chatgpt.com", "chatgpt.com:443"}:
        return unquote(parsed.path).casefold()
    return None


def is_chatgpt_app_page(url: str) -> bool:
    """Recognize app routes, not sign-in, callback, or workspace selection."""
    path = _chatgpt_path(url)
    if path is None or path.startswith("//"):
        return False
    segments = path.removeprefix("/").split("/")
    return segments[0] in _APP_ROUTE_ROOTS and not any(segment in {".", ".."} for segment in segments)


def is_chatgpt_session_landing(url: str) -> bool:
    """An app page or its callback can proceed to session confirmation."""
    return is_chatgpt_app_page(url) or _chatgpt_path(url) == "/api/auth/callback/openai"


def _can_read_session(driver, url: str) -> bool:
    # Roxy can confirm a settled callback using its page cookie jar.
    if isinstance(driver, SeleniumPageDriver):
        return is_chatgpt_session_landing(url)
    return is_chatgpt_app_page(url)


def _read_session_via_page(driver, url: str, timeout_ms: int) -> dict | None:
    previous_timeout = driver.script_timeout
    seconds = min(previous_timeout, timeout_ms // 1000)
    if seconds < 1:
        return None
    driver.set_script_timeout(seconds)
    try:
        result = driver.execute_async_script(r"""
        const [timeout, expectedUrl, done] = arguments;
        if (window !== window.top || location.origin !== 'https://chatgpt.com'
            || location.href !== expectedUrl) { done(null); return; }
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), timeout);
        fetch('/api/auth/session', {
            credentials: 'include', cache: 'no-store', redirect: 'error', signal: controller.signal,
        }).then(async response => {
            if (response.status !== 200) return null;
            const data = await response.json();
            return data && typeof data === 'object' && !Array.isArray(data) ? {session: data} : null;
        }).then(done, () => done(null)).finally(() => clearTimeout(timer));
        """, int(seconds * 1000) - 100, url)
    finally:
        try:
            driver.set_script_timeout(previous_timeout)
        except Exception:  # noqa: BLE001 - the page may have closed while reading.
            logger.debug("Unable to restore session script timeout")
    data = result.get("session") if isinstance(result, dict) else None
    return data if isinstance(data, dict) else None


def _read_chatgpt_session_once(driver, *, timeout_ms: int = _READ_TIMEOUT_MS) -> dict | None:
    """Prefer the active tab's fetch, as in Roxy. An empty HTTP 200 is a valid read."""
    deadline = time.monotonic() + timeout_ms / 1000
    url = _current_url(driver)
    if not _can_read_session(driver, url):
        return None
    if callable(getattr(driver, "execute_async_script", None)):
        try:
            data = _read_session_via_page(driver, url, timeout_ms)
        except Exception as exc:  # noqa: BLE001 - page may navigate while reading.
            logger.debug("%s Yêu cầu từ trang tới /api/auth/session chưa hoàn tất：%s", _log_prefix(driver), type(exc).__name__)
        else:
            if data is not None:
                return {**data, "_http_status": 200}

    # A failed page read can use the adapter's cookie-sharing request client,
    # but must not start a second full timeout or follow a navigation away.
    request_session = getattr(driver, "get_chatgpt_auth_session", None)
    if not callable(request_session) or _current_url(driver) != url:
        return None
    remaining_ms = int((deadline - time.monotonic()) * 1000)
    if remaining_ms <= 0:
        return None
    try:
        data = request_session(timeout_ms=remaining_ms)
    except Exception as exc:  # noqa: BLE001 - either transport can fail while redirected.
        logger.debug("%s /api/auth/session chưa xử lý xong yêu cầu：%s", _log_prefix(driver), type(exc).__name__)
        return None
    return {**data, "_http_status": 200} if isinstance(data, dict) else None


def _switch_to_chatgpt_window_if_any(driver) -> bool:
    try:
        handles = list(driver.window_handles)
    except Exception:  # noqa: BLE001 - unsupported or closed driver.
        return False
    try:
        original = driver.current_window_handle
    except Exception:  # noqa: BLE001 - the callback tab may have already closed.
        original = None

    switched = False
    for handle in handles:
        if handle == original:
            continue
        try:
            driver.switch_to.window(handle)
            switched = True
            if _can_read_session(driver, _current_url(driver)):
                return True
        except Exception as exc:  # noqa: BLE001 - window may close during enumeration.
            logger.debug("Unable to inspect a session window: %s", type(exc).__name__)
    if switched and original in handles:
        try:
            driver.switch_to.window(original)
        except Exception:  # noqa: BLE001 - original window may already be closed.
            logger.debug("Unable to restore the original session window")
    return False


def _is_profile_handoff_page(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.netloc.casefold() in {"auth.openai.com", "auth.openai.com:443"}
        and parsed.path.rstrip("/") in _PROFILE_HANDOFF_PATHS
    )


def _open_app_after_profile(driver, url: str) -> bool:
    """Schedule the post-registration handoff only from the observed profile document."""
    try:
        return driver.execute_script(r"""
        if (window !== window.top || location.href !== arguments[0]
            || location.origin !== 'https://auth.openai.com') return false;
        setTimeout(() => location.assign('https://chatgpt.com/'), 0);
        return true;
        """, url) is True
    except Exception:  # noqa: BLE001 - navigation may already be in progress.
        logger.debug("Post-profile session navigation could not be scheduled")
        return False


def _reload_app_page(driver, url: str, timeout: int, *, reopen: bool = False) -> bool:
    previous_timeout = None
    try:
        previous_timeout = driver.page_load_timeout
        driver.set_page_load_timeout(min(timeout, previous_timeout) if previous_timeout > 0 else timeout)
        if _current_url(driver) != url or not is_chatgpt_app_page(url):
            return False
        if reopen:
            driver.get("https://chatgpt.com/")
        else:
            driver.refresh()
        return True
    except Exception as exc:  # noqa: BLE001 - resume polling even if navigation timed out.
        logger.warning("%s Tải lại trang ChatGPT chưa hoàn tất：%s", _log_prefix(driver), type(exc).__name__)
        return False
    finally:
        if previous_timeout is not None:
            try:
                driver.set_page_load_timeout(previous_timeout)
            except Exception:  # noqa: BLE001 - do not mask the reload result.
                logger.debug("Unable to restore session page-load timeout")


def _session_state(data: dict | None) -> str:
    if data is None:
        return "unavailable"
    if "WARNING_BANNER" in data:
        return "WARNING_BANNER"
    if not data or data == {"_http_status": 200}:
        return "empty"
    return "missing_token"


def _session_timeout(state: str, reads: int, refreshed: bool, http_status: object) -> RuntimeError:
    status = {"_http_status": http_status} if type(http_status) is int and 100 <= http_status <= 599 else {}
    error = EmptyChatGPTSessionError if state == "empty" else RuntimeError
    return error(
        "等待 /api/auth/session accessToken 超时："
        f"state={state}, reads={reads}, refreshed={refreshed}, http={status}"
    )


def _check_manual_stop() -> None:
    from core.registration_service import check_stop_requested

    check_stop_requested()


def _fetch_chatgpt_session(driver, timeout: int = 90, auto_jump_wait: int | None = 15) -> dict:
    """Poll the active browser for a token, keeping Roxy's banner recovery."""
    roxy = isinstance(driver, SeleniumPageDriver)
    read_timeout_ms = driver.script_timeout * 1000 if roxy else _READ_TIMEOUT_MS
    start = time.monotonic()
    deadline = start + timeout
    handoff_at = start + max(3, auto_jump_wait) if auto_jump_wait is not None else None
    handoff_attempts = 0
    reload_attempted = False
    reloaded_for = None
    reads = consecutive = 0
    state = "awaiting_app"
    last_url = ""
    http_status = None

    while time.monotonic() < deadline:
        _check_manual_stop()
        url = _current_url(driver)
        switched = not _can_read_session(driver, url) and _switch_to_chatgpt_window_if_any(driver)
        if switched:
            url = _current_url(driver)
        if switched or url != last_url:
            state, consecutive, http_status = "awaiting_app", 0, None
            last_url = url
        if not _can_read_session(driver, url):
            if (
                handoff_at is not None and time.monotonic() >= handoff_at
                and handoff_attempts < _PROFILE_HANDOFF_ATTEMPTS and _is_profile_handoff_page(url)
            ):
                handoff_attempts += 1
                if _open_app_after_profile(driver, url):
                    handoff_at = None
            time.sleep(max(0.0, min(1.0, deadline - time.monotonic())))
            continue

        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        data = _read_chatgpt_session_once(driver, timeout_ms=min(remaining_ms, read_timeout_ms))
        reads += 1
        token = data.get("accessToken") if data is not None else None
        if isinstance(token, str) and token.strip():
            _check_manual_stop()
            logger.info("%s /api/auth/session đã trả về accessToken", _log_prefix(driver))
            return data

        current_state = _session_state(data)
        logger.info("%s Đang chờ ChatGPT session：state=%s reads=%s", _log_prefix(driver), current_state, reads)
        if data is not None:
            consecutive = consecutive + 1 if current_state == state else 1
            state, http_status = current_state, data.get("_http_status")
        elif not (roxy and state == "WARNING_BANNER"):
            # A transport failure breaks an empty streak but isn't a new HTTP response.
            consecutive = 0
            if state == "awaiting_app":
                state = "unavailable"

        banner_limit = current_state == "WARNING_BANNER" and consecutive >= _SESSION_BANNER_REFRESH_AFTER
        empty_limit = not roxy and current_state == "empty" and consecutive >= _SESSION_EMPTY_REFRESH_AFTER
        if banner_limit and reloaded_for == "WARNING_BANNER":
            raise _session_timeout(state, reads, True, http_status)
        if not reload_attempted and (banner_limit or empty_limit) and is_chatgpt_app_page(url):
            _check_manual_stop()
            reload_timeout = int(deadline - time.monotonic())
            if reload_timeout >= 1:
                reload_attempted = True
                logger.warning("%s session liên tục trả về %s， đang tải lại trang ChatGPT hiện tại", _log_prefix(driver), state)
                reloaded = _reload_app_page(driver, url, reload_timeout if roxy else min(_RELOAD_TIMEOUT, reload_timeout))
                if roxy and not reloaded:
                    _check_manual_stop()
                    reopen_timeout = min(_ROXY_REOPEN_TIMEOUT, int(deadline - time.monotonic()))
                    if reopen_timeout >= 1:
                        reloaded = _reload_app_page(driver, url, reopen_timeout, reopen=True)
                if reloaded:
                    reloaded_for = state
                consecutive = 0
        time.sleep(max(0.0, min(_POLL_INTERVAL, deadline - time.monotonic())))

    raise _session_timeout(state, reads, reloaded_for is not None, http_status)

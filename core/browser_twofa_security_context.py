"""Browser identity, checkpoints, and polling for security cleanup."""
from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)
_SECURITY_VIEW_TIMEOUT_SECONDS = 20.0
_POLL_DELAY_SECONDS = 0.25


class PinnedBrowserContext:
    """Bind a cleanup to one driver's current window and optional page object."""

    def __init__(self, driver: Any):
        self._driver = driver
        self._handle = None
        self._page = None
        self._valid = False
        try:
            handle = driver.current_window_handle
            if not isinstance(handle, str) or not handle:
                return
            page = self._read_page(driver)
            if driver.current_window_handle != handle:
                return
            self._handle = handle
            self._page = page
            self._valid = True
        except Exception:  # noqa: BLE001 - an unreadable context must never be trusted.
            return

    @staticmethod
    def _read_page(driver: Any) -> Any:
        try:
            return driver.page
        except AttributeError:
            # A missing attribute is normal for raw Selenium; a broken page
            # property is not evidence that the optional page is absent.
            if inspect.getattr_static(driver, "page", None) is not None:
                raise
            return None

    def is_current(self, driver: Any) -> bool:
        if not self._valid or driver is not self._driver:
            return False
        try:
            return (
                driver.current_window_handle == self._handle
                and self._read_page(driver) is self._page
                and driver.current_window_handle == self._handle
            )
        except Exception:  # noqa: BLE001 - context reads can fail after a tab closes.
            return False


class _CleanupError(RuntimeError):
    """Internal error carrying a public-safe code and action state."""

    def __init__(self, code: str, *, submitted: bool = False):
        self.code = code
        self.submitted = submitted is True
        super().__init__(code)


class _CheckpointCallbackFailure(RuntimeError):
    """Keep persistence failures distinct from browser and UI failures."""

    def __init__(self, original: Exception):
        self.original = original
        super().__init__("checkpoint callback failed")


def _summary(passkeys_removed: bool, logout_all_confirmed: bool, removed_count: int) -> dict[str, object]:
    return {
        "passkeys_removed": passkeys_removed is True,
        "logout_all_confirmed": logout_all_confirmed is True,
        "removed_count": removed_count if type(removed_count) is int and removed_count >= 0 else 0,
    }


def _report_progress(progress: Callable[..., object] | None, detail: str) -> None:
    if progress is None:
        return
    try:
        progress(detail)
    except Exception:  # noqa: BLE001 - progress must never alter cleanup safety.
        logger.debug("Gọi hàm cập nhật tiến độ dọn bảo mật thất bại")


def _checkpoint(
    checkpoint: Callable[[str, dict[str, object]], object] | None,
    stage: str,
    *,
    passkeys_removed: bool,
    logout_all_confirmed: bool,
    removed_count: int,
) -> None:
    if checkpoint is None:
        raise _CleanupError("checkpoint_required")
    try:
        checkpoint(
            stage,
            _summary(passkeys_removed, logout_all_confirmed, removed_count),
        )
    except Exception as exc:
        raise _CheckpointCallbackFailure(exc) from exc


def _wait_for_security_view(
    inspect: Callable[[Any], dict[str, object]],
    driver: Any,
    *,
    browser_context: PinnedBrowserContext | None = None,
    settled: Callable[[dict[str, object]], bool] | None = None,
) -> dict[str, object]:
    """Wait for a settled Security view on the pinned browser tab."""
    def require_current() -> None:
        try:
            current = browser_context is None or browser_context.is_current(driver) is True
        except Exception:  # noqa: BLE001 - an unreadable context must not authorize polling.
            current = False
        if not current:
            raise _CleanupError("identity_verification_failed")

    deadline = time.monotonic() + _SECURITY_VIEW_TIMEOUT_SECONDS
    state: dict[str, object] = {}
    while True:
        require_current()
        try:
            state = inspect(driver)
        finally:
            require_current()
        if state.get("error") is True:
            return state
        if state.get("loaded") is True and not state.get("loading"):
            if settled is None or settled(state):
                return state
        if time.monotonic() >= deadline:
            return state
        time.sleep(_POLL_DELAY_SECONDS)



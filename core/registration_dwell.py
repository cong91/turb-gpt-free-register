"""Registration completion dwell behavior shared by browser drivers."""
from __future__ import annotations

import logging
import random
import time

logger = logging.getLogger(__name__)


def _post_register_dwell_seconds() -> float:
    try:
        from config import register as _register_cfg

        raw = str(getattr(_register_cfg, "POST_REGISTER_DWELL_SECONDS_RANGE", "18,45") or "0,0").strip()
    except Exception:  # noqa: BLE001
        raw = "0,0"
    try:
        parts = [float(value.strip()) for value in raw.replace(";", ",").replace("|", ",").split(",") if value.strip()]
        if not parts:
            lo = hi = 0.0
        elif len(parts) == 1:
            lo = hi = parts[0]
        else:
            lo, hi = parts[0], parts[1]
    except Exception:  # noqa: BLE001
        lo = hi = 0.0
    lo, hi = max(0.0, lo), max(0.0, hi)
    if hi < lo:
        lo, hi = hi, lo
    seconds = random.uniform(lo, hi) if hi > lo else lo
    return max(0.0, min(300.0, seconds))


def post_register_dwell(email: str, *, label: str = "sau đăng ký") -> None:
    """Pause for a configured random interval after registration succeeds."""
    seconds = _post_register_dwell_seconds()
    if seconds <= 0:
        return
    logger.info("[%s] Tạm dừng ngẫu nhiên %.1f giây sau đăng ký", label, seconds)
    time.sleep(seconds)

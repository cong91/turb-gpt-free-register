"""账号 2FA/TOTP 后台设置队列。"""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from config import email as _email_cfg
from config import twofa as _twofa_cfg
from core import db
from core.twofa_setup import setup_2fa
from core.rotating_proxy_runtime import (
    TWOFA_SETUP_PROXY_SCOPE,
    prepare_rotating_proxy_lanes,
    release_rotating_proxy,
    resolve_rotating_proxy,
)
from core.session import BrowserSession
from core.time_utils import local_now

logger = logging.getLogger(__name__)

def _bounded_int(name: str, default: int, lower: int, upper: int) -> int:
    try:
        value = int(getattr(_twofa_cfg, name, default))
    except (TypeError, ValueError):
        value = default
    return max(lower, min(upper, value))


_WORKERS = _bounded_int("TWOFA_WORKERS", 2, 1, 16)
_QUEUE_LIMIT = _bounded_int("TWOFA_QUEUE_LIMIT", 50, _WORKERS, 5000)
_EXECUTOR = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="twofa")
_QUEUE_SLOTS = threading.BoundedSemaphore(_QUEUE_LIMIT)
_RUNNING: set[int] = set()
_LOCK = threading.Lock()
_PROXY_INVENTORY_LOCK = threading.Lock()
_PROXY_INVENTORY_READY = False
_LOG_DIR = Path(__file__).resolve().parent.parent / "注册日志"


def _prepare_proxy_inventory() -> None:
    global _PROXY_INVENTORY_READY
    from config import proxy as proxy_config

    if not bool(getattr(proxy_config, "ROTATING_PROXY_ENABLED", False)):
        return
    with _PROXY_INVENTORY_LOCK:
        if not _PROXY_INVENTORY_READY:
            prepare_rotating_proxy_lanes(1, scope=TWOFA_SETUP_PROXY_SCOPE)
            _PROXY_INVENTORY_READY = True


def log_path(email: str) -> Path:
    safe = str(email or "").replace("/", "_").replace("\\", "_").replace(":", "_")
    return _LOG_DIR / f"twofa-{safe}.log"


def _normalize_proxy(proxy: str | None) -> str | None:
    """
    2FA 入口只接受真实代理地址。

    注册流程里有些 `proxy_used` 字段保存的是环境标签，例如 `skyvern:jp`、
    `browser_use:jp`，这类不是 curl_cffi 可用代理，会导致 Unsupported proxy syntax。
    """
    text = str(proxy or "").strip()
    if not text:
        return None
    low = text.lower()
    if low.startswith(("http://", "https://", "socks5://", "socks5h://", "socks4://", "socks4a://")):
        return text
    return None


def queue_settings() -> dict:
    return {"workers": _WORKERS, "queue_limit": _QUEUE_LIMIT}


def _resolve_twofa_proxy(
    proxy: str | None,
    *,
    proxy_lane_id: int | None = None,
) -> tuple[str | None, str | None]:
    mode = str(getattr(_twofa_cfg, "TWOFA_PROXY_MODE", "saved") or "saved").strip().lower()
    if mode not in {"saved", "pool"}:
        raise ValueError(f"TWOFA_PROXY_MODE={mode!r} 无效，可选 saved / pool")
    explicit_proxy = _normalize_proxy(proxy)
    if mode == "pool":
        selected_proxy = resolve_rotating_proxy(
            None,
            scope=TWOFA_SETUP_PROXY_SCOPE,
            lane_id=proxy_lane_id,
        )
        return _normalize_proxy(selected_proxy), _normalize_proxy(selected_proxy)
    selected_proxy = resolve_rotating_proxy(
        explicit_proxy,
        scope=TWOFA_SETUP_PROXY_SCOPE,
        lane_id=proxy_lane_id,
    )
    rotating_proxy = None if explicit_proxy is not None else _normalize_proxy(selected_proxy)
    return _normalize_proxy(selected_proxy), rotating_proxy


    with _LOCK:
        return int(acc_id) in _RUNNING


def _append_log(email: str, line: str, *, clear: bool = False) -> None:
    p = log_path(email)
    p.parent.mkdir(parents=True, exist_ok=True)
    stamp = local_now().strftime("%H:%M:%S")
    mode = "w" if clear else "a"
    with p.open(mode, encoding="utf-8") as f:
        f.write(f"{stamp} [INFO] {line}\n")


def _run_twofa(
    *,
    account_id: int,
    email: str,
    access_token: str,
    proxy: str | None,
    trigger: str,
    proxy_lane_id: int | None = None,
) -> dict:
    fh: logging.FileHandler | None = None
    root_logger = logging.getLogger()
    thread_name = threading.current_thread().name
    rotating_proxy: str | None = None
    try:
        with _LOCK:
            _RUNNING.add(int(account_id))
        if not db.mark_account_totp_setup_running(account_id):
            return {"ok": False, "status": "failed", "error": "账号已删除或 2FA 状态已被重置"}
        log_file = log_path(email)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text("", encoding="utf-8")
        fh = logging.FileHandler(str(log_path(email)), encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))
        fh.addFilter(lambda record: record.threadName == thread_name)
        root_logger.addHandler(fh)
        logger.info("[2FA] Bắt đầu thiết lập chạy nền：email=%s trigger=%s", email, trigger)
        real_proxy, rotating_proxy = _resolve_twofa_proxy(
            proxy,
            proxy_lane_id=proxy_lane_id,
        )
        session = BrowserSession(proxy=real_proxy, fingerprint_seed=f"account:{email.lower()}")
        _append_log(email, f"[2FA] Đã tạo phiên: proxy={'configured' if session.proxy else 'direct'} device_id={session.device_id}")
        _append_log(email, f"[2FA] Tóm tắt dấu vân tay: {session.fingerprint_summary_text()}")
        secret = setup_2fa(session, email, access_token=access_token)
        db.update_account_totp_secret(
            account_id,
            {"ok": True, "status": "success", "totp_secret": secret, "message": "2FA 设置完成"},
        )
        _append_log(email, "[2FA] Hoàn tất：khóa xác thực đã được lưu")
        logger.info("[2FA] Hoàn tất：email=%s secret_saved=True", email)
        return {"ok": True, "status": "success", "totp_secret": secret, "message": "2FA 设置完成"}
    except Exception as exc:
        result = {"ok": False, "status": "failed", "error": f"{type(exc).__name__}: {str(exc)[:500]}"}
        try:
            db.update_account_totp_secret(account_id, result)
        except Exception:
            logger.exception("[2FA] Ghi trạng thái thất bại không thành công: account_id=%s", account_id)
        try:
            _append_log(email, f"[2FA] Thất bại: {result['error']}")
        except Exception:  # noqa: BLE001, S110
            pass
        logger.exception("[2FA] Ngoại lệ chạy nền: %s", email)
        return result
    finally:
        if rotating_proxy is not None:
            release_rotating_proxy(
                scope=TWOFA_SETUP_PROXY_SCOPE,
                lane_id=proxy_lane_id,
                proxy_url=rotating_proxy,
            )
        if fh is not None:
            try:
                root_logger.removeHandler(fh)
                fh.close()
            except Exception:  # noqa: BLE001, S110
                pass
        with _LOCK:
            _RUNNING.discard(int(account_id))
        _QUEUE_SLOTS.release()


def enqueue_account_totp_setup(
    *,
    account_id: int,
    email: str,
    access_token: str,
    trigger: str = "manual",
    proxy: str | None = None,
    proxy_lane_id: int | None = None,
) -> dict:
    account_id = int(account_id)
    email = str(email or "").strip()
    access_token = str(access_token or "").strip()
    if not email:
        return {"accepted": False, "busy": False, "error": "email 为空"}
    if not access_token:
        return {"accepted": False, "busy": False, "error": "缺少 access_token"}
    if not bool(getattr(_email_cfg, "USE_EMAIL_SERVICE", False)):
        return {"accepted": False, "busy": False, "error": "启用 2FA 需要先开启 USE_EMAIL_SERVICE 自动收取邮箱验证码"}
    if not _QUEUE_SLOTS.acquire(blocking=False):
        return {"accepted": False, "busy": False, "queue_full": True, "error": "2FA 队列已满，请稍后重试"}
    if not db.claim_account_totp_setup(acc_id=account_id, trigger=trigger):
        _QUEUE_SLOTS.release()
        return {"accepted": False, "busy": True, "error": "该账号正在设置 2FA"}

    _append_log(email, f"[2FA] Đã đưa vào hàng đợi account_id={account_id} trigger={trigger}", clear=True)
    try:
        _prepare_proxy_inventory()
        future = _EXECUTOR.submit(
            _run_twofa,
            account_id=account_id,
            email=email,
            access_token=access_token,
            proxy=proxy,
            trigger=str(trigger or "manual"),
            proxy_lane_id=proxy_lane_id,
        )
        return {"accepted": True, "busy": False, "future": future, "log_path": str(log_path(email))}
    except Exception as exc:  # noqa: BLE001
        _QUEUE_SLOTS.release()
        db.update_account_totp_secret(account_id, {"ok": False, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
        return {"accepted": False, "busy": False, "error": f"{type(exc).__name__}: {exc}"}

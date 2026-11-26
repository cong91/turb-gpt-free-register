"""
WebUI 启动入口。

用法：
    python web.py                 # 默认 http://127.0.0.1:5000，仅本地访问，不自动打开浏览器
    python web.py --open-browser  # 启动后自动打开浏览器
    python web.py --port 8000     # 换端口
    python web.py --host 0.0.0.0  # 允许局域网访问（敏感工具，自行评估）

与 CLI（python main.py）完全平行，互不影响。
"""
import argparse
import logging
import os
import socket
import tempfile
import webbrowser
from pathlib import Path
from threading import Timer

from core import codex_retry_service, registration_service
from webui.app import create_app
from webui.auth import is_generated_code
from webui.twofa_access_logging import install_twofa_status_poll_filter


def _assert_listen_address_available(host: str, port: int) -> None:
    """Fail before Werkzeug can reuse a socket already owned by another server."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    address = (host, port, 0, 0) if family == socket.AF_INET6 else (host, port)
    listen_socket = socket.socket(family, socket.SOCK_STREAM)
    try:
        listen_socket.bind(address)
    except OSError as exc:
        raise RuntimeError(f"端口 {port} 已被占用，无法启动 WebUI") from exc
    finally:
        listen_socket.close()


def _acquire_single_instance(port: int):
    """持有跨进程文件锁，防止同一端口启动多个 WebUI 实例。"""
    lock_path = Path(tempfile.gettempdir()) / f"turb-gpt-free-register-web-{int(port)}.lock"
    handle = lock_path.open("a+", encoding="utf-8")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write("0")
        handle.flush()
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise RuntimeError(f"端口 {port} 的 WebUI 已在运行") from exc
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def _release_single_instance(handle) -> None:
    if handle is None:
        return
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    handle.close()


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    install_twofa_status_poll_filter(logging.getLogger("werkzeug"))


def main() -> None:
    parser = argparse.ArgumentParser(description="GPT 注册 WebUI 控制台")
    parser.add_argument("--host", default="127.0.0.1", help="绑定地址，默认仅本地 127.0.0.1")
    parser.add_argument("--port", type=int, default=5000, help="端口，默认 5000")
    parser.add_argument("--open-browser", action="store_true", help="启动后自动打开浏览器")
    parser.add_argument("--auth-code", default=None, help="WebUI 授权码；也可配置 .env: WEBUI_AUTH_CODE=...")
    parser.add_argument("--verbose", action="store_true", help="详细日志")
    args = parser.parse_args()

    _setup_logging(args.verbose)
    logger = logging.getLogger(__name__)

    if args.auth_code:
        os.environ["WEBUI_AUTH_CODE"] = args.auth_code

    try:
        _assert_listen_address_available(args.host, args.port)
        instance_lock = _acquire_single_instance(args.port)
    except RuntimeError as exc:
        logger.error(str(exc))
        raise SystemExit(2) from exc

    app = create_app(auth_code=args.auth_code)
    registration_recovery = registration_service.reconcile_interrupted_registration_jobs()
    if any(registration_recovery.values()):
        logger.warning(
            "Đã dọn trạng thái worker cũ: stopped_jobs=%s failed_gmail_assignments=%s completed_gmail_assignments=%s",
            registration_recovery["stopped_jobs"],
            registration_recovery["failed_gmail_assignments"],
            registration_recovery["completed_gmail_assignments"],
        )
    retry_recovery = codex_retry_service.reconcile_persisted_retrying_statuses()
    if retry_recovery["reset"]:
        logger.warning(
            "Đã đặt lại %s trạng thái Codex retrying không có worker đang hoạt động",
            retry_recovery["reset"],
        )
    url = f"http://{'127.0.0.1' if args.host in ('0.0.0.0', '::') else args.host}:{args.port}"
    logger.info(f"WebUI đã khởi động: {url}")
    if is_generated_code():
        from webui.auth import expected_auth_code
        logger.warning("Chưa cấu hình WEBUI_AUTH_CODE/AUTH_CODE, đã tạo mã xác thực tạm thời cho lần chạy này: %s", expected_auth_code())
    if args.host in ("0.0.0.0", "::"):
        logger.warning("Đang lắng nghe trên mọi giao diện mạng; các thiết bị khác trong mạng LAN có thể truy cập. Đây là công cụ nhạy cảm, hãy đảm bảo mạng đáng tin cậy.")

    # 默认不自动打开浏览器；需要时显式传 --open-browser
    if args.open_browser:
        Timer(1.0, lambda: webbrowser.open(url)).start()

    # debug=False：避免 reloader 双进程导致线程池/定时器重复
    try:
        app.run(host=args.host, port=args.port, debug=False, threaded=True)
    finally:
        _release_single_instance(instance_lock)


if __name__ == "__main__":
    main()

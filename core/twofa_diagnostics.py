"""Allowlisted diagnostic codes shared by 2FA persistence and WebUI results."""
from __future__ import annotations

TWOFA_DIAGNOSTIC_CODES = frozenset({
    "account_status_unavailable",
    "access_token_not_saved",
    "action_uncertain",
    "account_proxy_unavailable",
    "browser_profile_open_failed",
    "browser_session_missing",
    "browser_session_verification_failed",
    "checkpoint_failed",
    "checkpoint_required",
    "chatgpt_browser_login_failed",
    "chatgpt_oauth_login_failed",
    "cleanup_failed",
    "confirmation_missing",
    "email_verification_required",
    "identity_verification_failed",
    "local_totp_persistence_failed",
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
    "twofa_deactivation_failed",
    "twofa_secret_unchanged",
    "twofa_setup_failed",
    "untrusted_chatgpt_url",
})

TWOFA_DIAGNOSTIC_MESSAGES = {
    "account_status_unavailable": "Không đọc được trạng thái tài khoản để bắt đầu thay đổi 2FA.",
    "access_token_not_saved": "Không thể xác nhận access token được lưu; chưa chạy thao tác dọn bảo mật.",
    "action_uncertain": "Trình duyệt đã gửi một thao tác bảo mật nhưng chưa xác nhận được kết quả; không tự động bấm lại.",
    "account_proxy_unavailable": "Không thể chuẩn bị tuyến mạng cho bước dọn bảo mật.",
    "browser_profile_open_failed": "Không thể mở profile trình duyệt để tiếp tục dọn bảo mật; kiểm tra Roxy và thử lại.",
    "browser_session_missing": "Không tìm thấy phiên trình duyệt hợp lệ để tiếp tục.",
    "browser_session_verification_failed": "Không xác minh được phiên đăng nhập ChatGPT trong trình duyệt.",
    "checkpoint_failed": "Không lưu được checkpoint bảo mật sau thao tác trình duyệt.",
    "checkpoint_required": "Thiếu checkpoint bắt buộc để xác nhận thao tác bảo mật.",
    "chatgpt_browser_login_failed": "Không thể đăng nhập ChatGPT trong phiên trình duyệt.",
    "chatgpt_oauth_login_failed": "Không thể hoàn tất đăng nhập OAuth của ChatGPT.",
    "cleanup_failed": "Luồng dọn bảo mật trên trình duyệt đã thất bại trước khi xác nhận hoàn tất.",
    "confirmation_missing": "Không tìm thấy hộp xác nhận đúng cho thao tác bảo mật.",
    "email_verification_required": "ChatGPT yêu cầu mã xác minh email; mã 2FA hiện tại không thay thế được.",
    "identity_verification_failed": "Không xác minh được đúng tài khoản trong tab trình duyệt hiện tại.",
    "local_totp_persistence_failed": "Đã thay đổi 2FA từ xa nhưng không xác nhận được dữ liệu mới trong cơ sở dữ liệu cục bộ.",
    "logout_postcondition_unknown": "Đã gửi đăng xuất tất cả thiết bị nhưng chưa xác nhận được giao diện đã đăng xuất.",
    "logout_state_unknown": "Không xác định được trạng thái nút đăng xuất tất cả thiết bị.",
    "navigation_failed": "Không mở được trang bảo mật trong phiên trình duyệt hiện tại.",
    "passkey_action_limit": "Đã dừng vì số lần xóa passkey vượt giới hạn an toàn.",
    "passkey_postcondition_unknown": "Đã gửi xóa passkey nhưng chưa xác nhận được passkey đã biến mất.",
    "passkey_state_unknown": "Không xác định được danh sách passkey trên trang Security.",
    "resume_requires_reconciliation": "Lần chạy trước đã gửi thao tác bảo mật nhưng chưa có bằng chứng hoàn tất; cần đối soát thủ công.",
    "resume_stage_unknown": "Checkpoint dọn bảo mật không hợp lệ.",
    "step_up_credentials_missing": "Trang yêu cầu xác minh bổ sung nhưng thiếu thông tin cần thiết.",
    "step_up_failed": "Xác minh bổ sung cho thao tác bảo mật thất bại.",
    "step_up_timeout": "Hết thời gian chờ xác minh bổ sung cho thao tác bảo mật.",
    "twofa_deactivation_failed": "Không thể tắt mã xác thực 2FA hiện tại.",
    "twofa_secret_unchanged": "Máy chủ trả về mã 2FA trùng với mã hiện tại; không ghi nhận là đã đổi.",
    "twofa_setup_failed": "Không thể đăng ký hoặc kích hoạt mã 2FA mới.",
    "untrusted_chatgpt_url": "Phiên trình duyệt không ở đúng trang ChatGPT được tin cậy.",
}


def safe_twofa_diagnostic_code(value: object) -> str | None:
    """Return a known 2FA diagnostic code without accepting arbitrary text."""
    if not isinstance(value, str):
        return None
    code = value.strip().casefold()
    return code if code in TWOFA_DIAGNOSTIC_CODES else None


def safe_twofa_diagnostic(value: object) -> dict[str, str] | None:
    """Return a fixed user-safe diagnostic object for an allowlisted code."""
    code = safe_twofa_diagnostic_code(value)
    message = TWOFA_DIAGNOSTIC_MESSAGES.get(code) if code else None
    return {"code": code, "message": message} if code and message else None

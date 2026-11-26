"""Checkpoint and save completed registrations without browser dependencies."""
import logging
from pathlib import Path

from core import account_archive

logger = logging.getLogger(__name__)


def checkpoint_account_data(
    email: str,
    access_token: str,
    extra: dict | None = None,
    *,
    email_source: str | None = None,
    proxy_used: str | None = None,
    registration_ip: str | None = None,
) -> int:
    """在 2FA 前保存已创建账号的最小可恢复状态。"""
    from core.db import insert_account

    payload = dict(extra or {})
    from core.account_locale import derive_account_locale

    locale_fields = derive_account_locale(extra=payload)
    user = payload.get("user") or {}
    account = payload.get("account") or {}
    source_cdk = None
    if email_source == "gmail_123452026":
        from core.gmail_123452026_client import get_account_context

        context = get_account_context(email)
        source_cdk = context.cdk if context is not None else None
    elif email_source == "paymesh":
        from core.paymesh_mail_client import get_account_context

        context = get_account_context(email)
        source_cdk = context.cdk if context is not None else None
    elif str(email_source or "").strip().lower() == "bamboommo":
        try:
            from core.bamboommo_client import get_account_context_metadata

            bamboommo_metadata = get_account_context_metadata(email)
            if bamboommo_metadata:
                existing_service = payload.get("email_service")
                merged_service = dict(existing_service) if isinstance(existing_service, dict) else {}
                merged_service.update(bamboommo_metadata)
                payload["email_service"] = merged_service
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[Checkpoint] Không lưu được ngữ cảnh BambooMMO; sẽ thử khôi phục sau: %s",
                type(exc).__name__,
            )
    elif str(email_source or "").strip().lower() == "otpmail":
        try:
            from core.otpgmail_client import get_account_context_metadata

            otpmail_metadata = get_account_context_metadata(email)
            if otpmail_metadata:
                existing_service = payload.get("email_service")
                merged_service = dict(existing_service) if isinstance(existing_service, dict) else {}
                merged_service.update(otpmail_metadata)
                payload["email_service"] = merged_service
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[Checkpoint] Không lưu được ngữ cảnh OTPGmail; sẽ thử khôi phục sau: %s",
                type(exc).__name__,
            )

    row_id = insert_account(
        email=email,
        access_token=access_token,
        user_id=user.get("id"),
        user_name=user.get("name"),
        plan_type=account.get("planType"),
        expires_at=payload.get("expires"),
        device_id=payload.get("device_id"),
        proxy_used=proxy_used,
        registration_ip=registration_ip,
        account_locale=locale_fields["account_locale"],
        account_country=locale_fields["account_country"],
        account_locale_source=locale_fields["account_locale_source"],
        email_source=email_source,
        source_cdk=source_cdk,
        registration_password=str(payload.get("registration_password") or ""),
        twofa_status="pending",
        twofa_error=None,
        extra={**payload, "twofa_status": "pending", "twofa_error": None},
    )
    # The API-URL alias is already consumed at this checkpoint even if the
    # later 2FA step needs a retry. Other providers keep their existing flow.
    if email_source == "gmail_api_url":
        from core.email_provider import mark_email_consumed

        mark_email_consumed(email)
    return row_id


def save_account_data(
    email: str,
    access_token: str,
    totp_secret: str | None = None,
    extra: dict | None = None,
    output_path: Path | None = None,  # 兼容老接口，已废弃
    email_source: str | None = None,
    proxy_used: str | None = None,
    registration_ip: str | None = None,
    batch_dir: Path | None = None,
    auto_plan_check: bool | None = None,
) -> int:
    """
    将账号信息保存到 SQLite；output_path 仅为兼容旧调用方保留。
    返回新插入/更新的 row id。
    """
    from core.account_save_metadata import prepare_account_save_metadata
    from core.db import insert_account

    metadata = prepare_account_save_metadata(email, email_source, extra)
    extra = metadata["extra"]
    user = extra.get("user") or {}
    account = extra.get("account") or {}
    # 从 extra.codex 抽出顶层 codex 状态/错误，方便 WebUI 直接读账号字段
    codex = extra.get("codex") or {}
    codex_status = codex.get("status")  # success / failed / skipped
    codex_error = None
    if codex_status == "failed":
        codex_error = codex.get("message")

    row_id = insert_account(
        email=email,
        access_token=access_token,
        totp_secret=totp_secret,
        user_id=user.get("id"),
        user_name=user.get("name"),
        plan_type=account.get("planType"),
        expires_at=extra.get("expires"),
        proxy_used=proxy_used,
        registration_ip=registration_ip,
        account_locale=metadata["account_locale"],
        account_country=metadata["account_country"],
        account_locale_source=metadata["account_locale_source"],
        email_source=email_source,
        source_cdk=metadata["source_cdk"],
        registration_password=str(extra.get("registration_password") or ""),
        twofa_status=str(extra.get("twofa_status") or ("active" if totp_secret else "disabled")),
        twofa_error=extra.get("twofa_error"),
        extra=extra,
        codex_status=codex_status,
        codex_error=codex_error,
    )
    from core.email_provider import mark_email_consumed
    mark_email_consumed(email)
    account_archive._append_batch_archive(
        row_id=row_id,
        email=email,
        access_token=access_token,
        totp_secret=totp_secret,
        email_source=email_source,
        proxy_used=proxy_used,
        extra=extra,
        batch_dir=batch_dir,
    )
    logger.info("[Save] Đã lưu tài khoản vào SQLite, id=%s", row_id)

    # 2FA setup must run inside the browser session that authenticated the
    # account.  Failed setup remains retryable from the account list; a
    # bearer-token-only background worker cannot establish the required
    # ChatGPT session cookie.

    if auto_plan_check is None:
        try:
            from config import register as _register_cfg

            auto_plan_check = bool(
                getattr(_register_cfg, "AUTO_PLAN_CHECK_AFTER_REGISTER", False)
                or getattr(_register_cfg, "AUTO_CODEX_FOR_FREE_AFTER_REGISTER", False)
                or getattr(_register_cfg, "AUTO_PAY153_FOR_FREE_TRIAL_AFTER_REGISTER", False)
            )
        except Exception:  # noqa: BLE001
            auto_plan_check = False
    if not auto_plan_check:
        logger.info(
            "[Plan] Bỏ qua truy vấn gói bất đồng bộ sau đăng ký, id=%s",
            row_id,
        )
        return row_id
    # session 中的 account.planType 不能说明 Plus 试用资格。账号落库后只负责
    # 入队，由专用线程池异步查询并回写，避免占用注册工作线程。
    try:
        from core.plan_check_service import enqueue_account_plan_check

        queued = enqueue_account_plan_check(
            account_id=row_id,
            email=email,
            access_token=access_token,
            trigger="registration_auto",
        )
        if queued.get("accepted"):
            logger.info("[Plan] Đã đưa truy vấn gói sau đăng ký vào hàng đợi, id=%s", row_id)
        elif queued.get("busy"):
            logger.info("[Plan] Tài khoản đã có truy vấn gói đang chạy, id=%s", row_id)
        else:
            logger.warning(
                "[Plan] Không thể đưa truy vấn gói vào hàng đợi; đăng ký vẫn thành công, id=%s",
                row_id,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[Plan] Lỗi khi đưa truy vấn gói vào hàng đợi; đăng ký vẫn thành công, id=%s, lỗi=%s",
            row_id,
            type(exc).__name__,
        )
    return row_id

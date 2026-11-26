"""Prepare provider and locale metadata for a saved registration account."""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def prepare_account_save_metadata(email: str, email_source: str | None, extra: dict | None) -> dict:
    """Return the same provider context and derived fields used by account saves."""
    payload = dict(extra or {})
    provider = str(email_source or "").strip().lower()
    if provider in {"remail", "otpmail", "bamboommo"}:
        try:
            if provider == "remail":
                from core.remail_client import get_account_context_metadata
            elif provider == "otpmail":
                from core.otpgmail_client import get_account_context_metadata
            else:
                from core.bamboommo_client import get_account_context_metadata

            metadata = get_account_context_metadata(email)
            if metadata:
                existing = payload.get("email_service")
                service = dict(existing) if isinstance(existing, dict) else {}
                service.update(metadata)
                payload["email_service"] = service
        except Exception as exc:  # noqa: BLE001 - provider context is best effort on registration saves.
            logger.warning(
                "[Save] Không lưu được ngữ cảnh đơn hàng email; sẽ thử khôi phục sau: %s",
                type(exc).__name__,
            )

    from core.account_locale import derive_account_locale

    locale_fields = derive_account_locale(extra=payload)
    source_cdk = None
    if email_source == "gmail_123452026":
        from core.gmail_123452026_client import get_account_context

        context = get_account_context(email)
        source_cdk = context.cdk if context is not None else None
    elif email_source == "paymesh":
        from core.paymesh_mail_client import get_account_context

        context = get_account_context(email)
        source_cdk = context.cdk if context is not None else None

    return {
        "extra": payload,
        "source_cdk": source_cdk,
        **locale_fields,
    }

"""Source-bound Codex OTP handoff for the email-change workflow."""
from __future__ import annotations

import re
import time

from config import email as email_config
from core.email_change import (
    EmailChangeInput,
    poll_new_email_otp,
    snapshot_verification_code,
)
from core.gmail_api_url_client import acknowledge_verification_code

_OTP_RE = re.compile(r"^\d{6}$")
_MAX_PROVIDER_WAIT = 300.0
_MAX_PROVIDER_ATTEMPTS = 32


class EmailChangeCodexOtpError(RuntimeError):
    """The email-change OTP source cannot be used safely for Codex."""


def _validated_otp(value: object) -> str:
    normalized = str(value or "").strip()
    if not _OTP_RE.fullmatch(normalized):
        raise EmailChangeCodexOtpError("Codex email OTP source returned an invalid code")
    return normalized


def _provider_wait_seconds(value: float | int | None) -> float:
    try:
        configured = float(value) if value is not None else float(
            getattr(email_config, "OTP_MAX_WAIT", 60) or 60
        )
    except (TypeError, ValueError):
        configured = 60.0
    return min(_MAX_PROVIDER_WAIT, max(1.0, configured))


def _provider_poll_interval() -> float:
    try:
        configured = float(getattr(email_config, "OTP_POLL_INTERVAL", 3) or 3)
    except (TypeError, ValueError):
        configured = 3.0
    return min(10.0, max(0.0, configured))


class EmailChangeCodexOtpProvider:
    """Read and acknowledge Codex OTPs from one email-change Gmail source only."""

    __slots__ = (
        "_item",
        "_baseline_at",
        "_baseline_code",
        "_confirmed_code",
        "_excluded_codes",
        "_issued_codes",
        "_acknowledged_codes",
        "_max_wait",
        "_available",
    )

    def __init__(
        self,
        item: EmailChangeInput,
        confirmed_change_code: str,
        *,
        max_wait: float | int | None = None,
    ) -> None:
        self._item = item
        self._baseline_at = time.time()
        self._baseline_code = None
        self._confirmed_code = ""
        self._excluded_codes: set[str] = set()
        self._issued_codes: set[str] = set()
        self._acknowledged_codes: set[str] = set()
        self._max_wait = _provider_wait_seconds(max_wait)
        self._available = False

        try:
            self._confirmed_code = _validated_otp(confirmed_change_code)
        except EmailChangeCodexOtpError:
            return

        try:
            baseline = snapshot_verification_code(item)
        except Exception:
            # The snapshot path performs the existing source quarantine for 602.
            # The follow-up stays unavailable without exposing provider details.
            return
        if baseline is None:
            # None is ambiguous at this API boundary: it may mean an empty,
            # malformed, or transient response. It is never a trusted empty floor.
            return
        try:
            self._baseline_code = _validated_otp(baseline)
        except EmailChangeCodexOtpError:
            return

        self._excluded_codes = {self._confirmed_code, self._baseline_code}
        self._available = True

    def __repr__(self) -> str:
        return "<EmailChangeCodexOtpProvider source_bound=True>"

    def __call__(self, email: str, after_ts: float | None = None) -> str:
        expected_email = str(self._item.new_email or "").strip().casefold()
        if str(email or "").strip().casefold() != expected_email:
            raise EmailChangeCodexOtpError("Codex email OTP source mismatch")
        if not self._available:
            raise EmailChangeCodexOtpError(
                "Codex email OTP freshness could not be established"
            )

        try:
            effective_after_ts = (
                self._baseline_at if after_ts is None else float(after_ts)
            )
        except (TypeError, ValueError) as exc:
            raise EmailChangeCodexOtpError(
                "Codex email OTP timestamp is invalid"
            ) from exc

        deadline = time.monotonic() + self._max_wait
        before_code = self._baseline_code
        for _ in range(_MAX_PROVIDER_ATTEMPTS):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                candidate = poll_new_email_otp(
                    self._item,
                    after_ts=effective_after_ts,
                    before_code=before_code,
                    max_wait=remaining,
                    poll_interval=min(_provider_poll_interval(), remaining),
                )
            except Exception as exc:
                raise EmailChangeCodexOtpError(
                    "Codex email OTP source could not be read safely"
                ) from exc

            code = _validated_otp(candidate)
            before_code = code
            if code in self._excluded_codes or code in self._issued_codes:
                continue
            self._issued_codes.add(code)
            return code

        raise EmailChangeCodexOtpError(
            "Codex email OTP freshness could not be established"
        )

    def acknowledge(self, code: str) -> None:
        """Persist only an OTP handed to the Codex adapter after success."""
        value = _validated_otp(code)
        if value not in self._issued_codes:
            raise EmailChangeCodexOtpError(
                "Codex email OTP acknowledgement did not match a delivered code"
            )
        if value in self._acknowledged_codes:
            return
        try:
            acknowledge_verification_code(self._item.gmail_account(), value)
        except Exception as exc:
            raise EmailChangeCodexOtpError(
                "Codex email OTP acknowledgement failed"
            ) from exc
        self._acknowledged_codes.add(value)


def build_email_change_codex_otp_provider(
    item: EmailChangeInput,
    confirmed_change_code: str,
    *,
    max_wait: float | int | None = None,
) -> EmailChangeCodexOtpProvider:
    """Build a source-bound provider before Codex OAuth navigation."""
    return EmailChangeCodexOtpProvider(
        item,
        confirmed_change_code,
        max_wait=max_wait,
    )

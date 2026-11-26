"""Account security workflows shared by the personal-information tools."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from dataclasses import field as dataclass_field

from core.chatgpt_session_auth import fetch_session
from core.twofa_setup import TwofaSetupNotStartedError, setup_2fa_in_page
from core.browser_transport import BrowserPageTransport
from core.browser_chatgpt_session import (
    EmptyChatGPTSessionError,
    _read_chatgpt_session_once,
    is_chatgpt_app_page,
)
from core.browser_twofa_login import LoginEmailOtpRequiredError, _login_existing_account
from core.codex_login_credentials import CodexLoginCredentials
from core.email_change import _parse_credential_lines_strict

logger = logging.getLogger(__name__)
_MFA_INFO_URL = "https://chatgpt.com/backend-api/accounts/mfa_info"
_MFA_DISABLE_URL = "https://chatgpt.com/backend-api/accounts/mfa/user/disable_in_house"
_LOGIN_ATTEMPTS = 1
_MFA_FACTOR_ID_KEYS = frozenset(
    {"factor_id", "factorid", "mfa_factor_id", "mfafactorid", "native_default_factor_id"}
)


def _is_session_token_failure(exc: BaseException | None) -> bool:
    """Return whether the browser reached auth but failed to expose a session token."""
    error_text = str(exc or "").casefold()
    return any(
        marker in error_text
        for marker in (
            "without accesstoken",
            "did not provide accesstoken",
            "未拿到 accesstoken",
            "api/auth/session",
            "session token",
        )
    )


@dataclass(frozen=True, slots=True)
class TwofaChangeInput:
    email: str
    password: str = dataclass_field(repr=False)
    current_totp_secret: str = dataclass_field(repr=False)

    def credentials(self) -> CodexLoginCredentials:
        return CodexLoginCredentials(
            email=self.email,
            password=self.password,
            totp_secret=self.current_totp_secret,
        )


def parse_twofa_change_inputs(text: str) -> list[TwofaChangeInput]:
    """Parse ``email|password|current_totp_secret`` lines for a batch."""
    try:
        records = _parse_credential_lines_strict(text)
    except ValueError as exc:
        match = re.fullmatch(r"credential line (\d+) is invalid", str(exc).strip())
        if match:
            raise ValueError(
                f"Dòng {match.group(1)} không đúng định dạng. "
                "Dùng: email|password|2FA hoặc email----password----2FA"
            ) from exc
        raise
    if not records:
        raise ValueError("2FA credential input is required")

    result: list[TwofaChangeInput] = []
    seen_emails: set[str] = set()
    for email, password, secret in records:
        key = email.casefold()
        if key in seen_emails:
            raise ValueError("2FA source email must be unique")
        seen_emails.add(key)
        result.append(TwofaChangeInput(email, password, secret))
    return result


class _MfaBeforeDisableError(RuntimeError):
    """The disable request was not submitted."""

    def __init__(self, message: str, *, token_acceptable: bool = True):
        super().__init__(message)
        self.token_acceptable = token_acceptable


class _MfaAuthRejectedError(RuntimeError):
    """A direct MFA endpoint response rejected the access token."""

    def __init__(self, message: str, *, disable_submitted: bool):
        super().__init__(message)
        self.disable_submitted = disable_submitted


class _TwofaIdentityError(RuntimeError):
    """The token cannot be bound to the requested account."""


def _require_session_identity(
    session: object, item: TwofaChangeInput, access_token: str | None = None,
) -> str:
    """Return the account's session token, optionally requiring an exact match."""
    if not isinstance(session, dict):
        raise _TwofaIdentityError("Không thể xác minh định danh token 2FA")
    user = session.get("user")
    actual_email = user.get("email") if isinstance(user, dict) else None
    session_token = session.get("accessToken")
    if (
        not isinstance(actual_email, str)
        or not actual_email.strip()
        or actual_email.strip().casefold() != item.email.strip().casefold()
        or not isinstance(session_token, str)
        or not session_token.strip()
        or (access_token is not None and session_token.strip() != access_token)
    ):
        raise _TwofaIdentityError("Không thể xác minh định danh token 2FA")
    return session_token.strip()


def _require_browser_token_identity(
    driver, item: TwofaChangeInput, access_token: str | None = None, *, allow_empty: bool = False,
) -> str | None:
    """Return the current browser's account-verified ChatGPT session token."""
    try:
        if not is_chatgpt_app_page(str(getattr(driver, "current_url", "") or "")):
            driver.get("https://chatgpt.com/")
        session = _read_chatgpt_session_once(driver)
        if allow_empty and session == {"_http_status": 200}:
            return None
        return _require_session_identity(session, item, access_token)
    except Exception:  # noqa: BLE001 - no session details may escape into logs.
        raise _TwofaIdentityError("Không thể xác minh định danh token 2FA") from None


def _extract_mfa_factor_id(payload: object) -> str | None:
    """Extract the TOTP factor ID without selecting a passkey or SMS ID."""

    def factor_id_from_entry(entry: object) -> str | None:
        if not isinstance(entry, dict):
            return None
        for key in ("id", "factor_id", "factorId"):
            factor_id = str(entry.get(key) or "").strip()
            if factor_id and not bool(entry.get("is_recovery")):
                return factor_id
        return None

    def factor_id_from_totp_entries(entries: object) -> str | None:
        if isinstance(entries, dict):
            factor_id = factor_id_from_entry(entries)
            if factor_id:
                return factor_id
            entries = list(entries.values())
        if isinstance(entries, list):
            for entry in entries:
                factor_id = factor_id_from_entry(entry)
                if factor_id:
                    return factor_id
        return None

    if not isinstance(payload, dict):
        return None

    factors = payload.get("factors")
    if isinstance(factors, dict):
        factor_id = factor_id_from_totp_entries(factors.get("totp"))
        if factor_id:
            return factor_id
    elif isinstance(factors, list):
        factor_id = factor_id_from_totp_entries(
            [entry for entry in factors if isinstance(entry, dict) and str(entry.get("factor_type") or "").casefold() == "totp"]
        )
        if factor_id:
            return factor_id

    for key, candidate in payload.items():
        normalized_key = str(key).replace("-", "_").casefold()
        if normalized_key in _MFA_FACTOR_ID_KEYS:
            factor_id = str(candidate or "").strip()
            if factor_id:
                return factor_id

    nested_mfa = payload.get("mfa_info") or payload.get("mfa")
    if isinstance(nested_mfa, dict):
        return _extract_mfa_factor_id(nested_mfa)
    return None


def _mfa_request_headers(transport: BrowserPageTransport, access_token: str, path: str) -> dict:
    """Build headers used by ChatGPT's account-scoped MFA routes."""
    headers = transport.get_chatgpt_headers(referer="https://chatgpt.com/")
    headers["authorization"] = f"Bearer {access_token}"
    headers["oai-device-id"] = transport.device_id
    headers["oai-language"] = transport.navigator_language()
    headers["x-openai-target-path"] = path
    headers["x-openai-target-route"] = path
    return headers


def _login_and_get_access_token(driver, item: TwofaChangeInput) -> str:
    """Use the shared existing-account browser login and return its fresh token."""
    from core.openai_auth import AccountUnusableError

    last_error: Exception | None = None
    for attempt in range(1, _LOGIN_ATTEMPTS + 1):
        try:
            session = _login_existing_account(
                driver,
                item.email,
                item.password,
                totp_secret=item.current_totp_secret,
            )
            access_token = str(session.get("accessToken") or "").strip()
            if access_token:
                _require_session_identity(session, item, access_token)
                return access_token
            raise RuntimeError("ChatGPT login completed without accessToken")
        except Exception as exc:
            last_error = exc
            if isinstance(exc, (
                AccountUnusableError, LoginEmailOtpRequiredError,
                EmptyChatGPTSessionError, _TwofaIdentityError,
            )):
                raise
            if attempt < _LOGIN_ATTEMPTS:
                logger.warning(
                    "[2FA] Phiên đăng nhập chưa có accessToken; thử đăng nhập lại (%s/%s)",
                    attempt + 1,
                    _LOGIN_ATTEMPTS,
                )

    detail = type(last_error).__name__
    if _is_session_token_failure(last_error):
        failure_kind = "ChatGPT login did not provide accessToken"
    else:
        # Keep DOM/navigation/password failures distinct.  The caller may
        # retry a fresh browser profile, but must not mistake them for a stale
        # session and jump directly to the proxy-sensitive OAuth CSRF flow.
        failure_kind = "ChatGPT browser login failed"
    raise RuntimeError(
        f"{failure_kind} after {_LOGIN_ATTEMPTS} attempts: {detail}"
    ) from last_error


def _oauth_login_and_get_access_token(
    item: TwofaChangeInput,
    *,
    proxy: str | None = None,
) -> str:
    """Run the protocol OAuth login when the browser session/token is stale."""
    from core.account_liveness import login_account_via_oauth

    result = login_account_via_oauth(
        item.email,
        item.password,
        item.current_totp_secret,
        proxy=proxy,
    )
    access_token = str(result.get("access_token") or "").strip()
    if result.get("ok") and access_token:
        _require_session_identity(result.get("session"), item, access_token)
        logger.info("[2FA] Đăng nhập OAuth đã làm mới phiên trước khi đổi MFA")
        return access_token

    raise RuntimeError("ChatGPT OAuth login failed")


def _should_try_oauth_fallback(exc: BaseException) -> bool:
    """Limit OAuth fallback to stale/missing-session failures."""
    if isinstance(exc, EmptyChatGPTSessionError):
        return False
    error_text = str(exc or "").casefold()
    if any(
        marker in error_text
        for marker in (
            "password was rejected",
            "password_invalid",
            "account chooser",
            "totp was rejected",
            "totp rejected",
            "account deactivated",
            "locked",
            "suspended",
        )
    ):
        return False
    return "did not provide accesstoken" in error_text or _is_session_token_failure(exc)


def deactivate_2fa_in_page(driver, access_token: str | None = None) -> bool:
    """Disable the current account MFA using the authenticated browser session."""
    try:
        transport = BrowserPageTransport(driver)
        access_token = str(access_token or "").strip()
        if not access_token:
            session = fetch_session(transport)
            access_token = str(session.get("accessToken") or "").strip()
            if not access_token:
                raise _MfaBeforeDisableError("2FA deactivate requires an authenticated access token")

        info_path = "/backend-api/accounts/mfa_info"
        info_response = transport.get(
            _MFA_INFO_URL,
            headers=_mfa_request_headers(transport, access_token, info_path),
        )
        info_status_code = int(getattr(info_response, "status_code", 0) or 0)
        if info_status_code == 401 and getattr(info_response, "url", "") == _MFA_INFO_URL:
            raise _MfaAuthRejectedError("2FA factor lookup failed HTTP 401", disable_submitted=False)
        if not 200 <= info_status_code < 300:
            raise _MfaBeforeDisableError(
                f"2FA factor lookup failed HTTP {info_status_code}",
                token_acceptable=info_status_code not in {401, 403},
            )
        try:
            info = info_response.json()
        except (TypeError, ValueError):
            raise _MfaBeforeDisableError("2FA factor lookup returned invalid JSON") from None
        if not isinstance(info, dict):
            raise _MfaBeforeDisableError("2FA factor lookup returned invalid JSON")
        factor_id = _extract_mfa_factor_id(info)
        if not factor_id:
            raise _MfaBeforeDisableError("2FA factor lookup returned no factor_id")

        disable_path = "/backend-api/accounts/mfa/user/disable_in_house"
        disable_headers = _mfa_request_headers(transport, access_token, disable_path)
        disable_body = json.dumps({"factor_id": factor_id})
    except (_MfaAuthRejectedError, _MfaBeforeDisableError):
        raise
    except Exception as exc:  # noqa: BLE001 - adapter failures may contain credential data.
        raise _MfaBeforeDisableError(f"2FA factor lookup failed: {type(exc).__name__}") from None

    try:
        response = transport.post(
            _MFA_DISABLE_URL, headers=disable_headers, data=disable_body, allow_redirects=False,
        )
    except Exception as exc:  # noqa: BLE001 - adapter failures may contain credential data.
        raise RuntimeError(f"2FA deactivate request failed: {type(exc).__name__}") from None
    status_code = int(getattr(response, "status_code", 0) or 0)
    if status_code == 401 and getattr(response, "url", "") == _MFA_DISABLE_URL:
        raise _MfaAuthRejectedError("2FA deactivate failed HTTP 401", disable_submitted=True)
    if not 200 <= status_code < 300:
        hint = "; endpoint may be unavailable" if status_code in {404, 405} else ""
        raise RuntimeError(f"2FA deactivate failed HTTP {status_code}{hint}")
    logger.info("Đã tắt 2FA từ xa")
    return True


def change_twofa_in_browser(
    driver,
    item: TwofaChangeInput,
    *,
    proxy: str | None = None,
    access_token: str | None = None,
    allow_oauth_fallback: bool = True,
    resume_after_remote_disable: bool = False,
    keep_session: bool = False,
) -> dict[str, object]:
    """Login, disable the old TOTP, and enroll a new TOTP in one session."""
    # A prior attempt may have disabled the old factor before enrollment
    # failed. In that state, retry enrollment directly; disabling again would
    # turn a recoverable setup failure into a guaranteed factor lookup error.
    remote_disabled = bool(resume_after_remote_disable)
    remote_change_not_started = not remote_disabled
    setup_not_started = True
    active_access_token = ""
    verified_access_token = ""
    rejected_access_token = ""
    failure_stage = "browser session verification"
    try:
        logger.info("[2FA] xác minh phiên trình duyệt trước khi đổi 2FA")
        active_access_token = _require_browser_token_identity(driver, item, allow_empty=True) or ""
        if active_access_token:
            verified_access_token = active_access_token
        if active_access_token:
            if not resume_after_remote_disable:
                try:
                    failure_stage = "2FA deactivate"
                    remote_change_not_started = False
                    deactivate_2fa_in_page(driver, access_token=active_access_token)
                except _MfaAuthRejectedError as exc:
                    remote_change_not_started = not exc.disable_submitted
                    rejected_access_token = active_access_token
                    active_access_token = ""
                    verified_access_token = ""
                    if exc.disable_submitted:
                        raise
                    logger.warning("[2FA] accessToken bị từ chối (HTTP 401); chuyển sang đăng nhập")
                except _MfaBeforeDisableError as exc:
                    remote_change_not_started = True
                    if not exc.token_acceptable:
                        verified_access_token = ""
                    raise
                else:
                    remote_disabled = True
                    failure_stage = "browser session verification"
                    verified_access_token = ""
                    active_access_token = _require_browser_token_identity(driver, item)
                    if not active_access_token:
                        raise _TwofaIdentityError("Không thể xác minh định danh token 2FA")
                    verified_access_token = active_access_token
            if active_access_token:
                failure_stage = "2FA setup"
                setup_not_started = False
                new_secret = setup_2fa_in_page(
                    driver,
                    item.email,
                    access_token=active_access_token,
                    retry_enroll=False,
                )
                return {
                    "ok": True,
                    "email": item.email,
                    "new_totp_secret": new_secret,
                    "remote_disabled": True,
                    "access_token": active_access_token,
                }

        oauth_access_token = None
        failure_stage = "ChatGPT browser login"
        try:
            _login_and_get_access_token(driver, item)
        except Exception as exc:
            from core.openai_auth import AccountUnusableError

            if (
                not allow_oauth_fallback
                or isinstance(exc, (AccountUnusableError, LoginEmailOtpRequiredError))
                or not _should_try_oauth_fallback(exc)
            ):
                raise
            logger.warning(
                "[2FA] Đăng nhập trình duyệt chưa thiết lập được phiên; chuyển sang OAuth: %s",
                type(exc).__name__,
            )
            failure_stage = "ChatGPT OAuth login"
            oauth_access_token = _oauth_login_and_get_access_token(item, proxy=proxy)
        failure_stage = "browser session verification"
        # Browser login may rotate between reads. Protocol OAuth has a separate
        # cookie jar, so its token must also match the current browser session.
        active_access_token = _require_browser_token_identity(driver, item, oauth_access_token)
        if not active_access_token or active_access_token == rejected_access_token:
            raise _TwofaIdentityError("ChatGPT session does not contain an acceptable token")
        verified_access_token = active_access_token
        if not resume_after_remote_disable:
            was_not_started = remote_change_not_started
            try:
                failure_stage = "2FA deactivate"
                remote_change_not_started = False
                deactivate_2fa_in_page(driver, access_token=active_access_token)
            except _MfaBeforeDisableError as exc:
                remote_change_not_started = was_not_started
                if not exc.token_acceptable:
                    verified_access_token = ""
                raise
            except _MfaAuthRejectedError as exc:
                remote_change_not_started = was_not_started and not exc.disable_submitted
                verified_access_token = ""
                active_access_token = ""
                raise
            remote_disabled = True
            failure_stage = "browser session verification"
            verified_access_token = ""
            active_access_token = _require_browser_token_identity(driver, item)
            if not active_access_token:
                raise _TwofaIdentityError("Không thể xác minh định danh token 2FA")
            verified_access_token = active_access_token
        failure_stage = "2FA setup"
        setup_not_started = False
        new_secret = setup_2fa_in_page(
            driver,
            item.email,
            access_token=active_access_token,
            retry_enroll=False,
        )
        return {
            "ok": True,
            "email": item.email,
            "new_totp_secret": new_secret,
            "remote_disabled": True,
            "access_token": active_access_token,
        }
    except Exception as exc:  # noqa: BLE001 - each account must produce a result.
        # Third-party exceptions can contain opaque tokens or newly generated
        # secrets that cannot be reliably redacted. Keep only a fixed stage.
        failure_code = {
            "browser session verification": "browser_session_verification_failed",
            "2FA deactivate": "twofa_deactivation_failed",
            "2FA setup": "twofa_setup_failed",
            "ChatGPT browser login": "chatgpt_browser_login_failed",
            "ChatGPT OAuth login": "chatgpt_oauth_login_failed",
        }.get(failure_stage, "twofa_setup_failed")
        logger.warning(
            "[2FA] Luồng trình duyệt thất bại: stage=%s code=%s exception=%s remote_disabled=%s",
            failure_stage,
            failure_code,
            type(exc).__name__,
            remote_disabled,
        )
        result = {
            "ok": False,
            "email": item.email,
            "remote_disabled": remote_disabled,
            "error": f"{failure_stage} failed",
            "diagnostic_code": failure_code,
        }
        if remote_change_not_started:
            result["remote_change_not_started"] = True
        if remote_disabled and (setup_not_started or isinstance(exc, TwofaSetupNotStartedError)):
            result["activation_not_submitted"] = True
        if isinstance(exc, LoginEmailOtpRequiredError):
            result.update({
                "retryable": False,
                "diagnostic_code": "email_verification_required",
                "error": (
                    "ChatGPT yêu cầu mã xác minh email của tài khoản; mã 2FA không thay thế được. "
                    "Hãy hoàn tất xác minh email trước khi gửi yêu cầu đổi 2FA mới."
                ),
            })
        elif isinstance(exc, (EmptyChatGPTSessionError, _TwofaIdentityError)):
            result["retryable"] = False
        # Enrollment masks the MFA endpoint's HTTP status; do not persist a
        # token when setup may have rejected it, even if its identity matched.
        if verified_access_token and failure_stage != "2FA setup":
            result["access_token"] = verified_access_token
        return result
    finally:
        if not keep_session and verified_access_token:
            logout = getattr(driver, "get", None)
            if callable(logout):
                try:
                    logout("https://chatgpt.com/auth/logout")
                except Exception:  # noqa: BLE001 - logout is best-effort cleanup.
                    logger.debug("Dọn phiên đăng nhập ChatGPT thất bại")


def redact_twofa_result(result: dict[str, object]) -> dict[str, object]:
    """Remove newly generated secrets before a result crosses the API boundary."""
    safe = dict(result)
    safe.pop("new_totp_secret", None)
    safe.pop("totp_secret", None)
    safe.pop("access_token", None)
    return safe

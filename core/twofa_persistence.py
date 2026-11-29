"""SQLite transactions for TOTP rotation and its mandatory security cleanup.

The adapter owns connections and account serialization; this module never imports
``core.db``. Owner tokens stay in the claim table or are hashed in the payload.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from typing import Any

from core.twofa_diagnostics import safe_twofa_diagnostic, safe_twofa_diagnostic_code

_CLEANUP_STATUSES = frozenset({
    "pending", "passkey_submitted", "passkeys_removed", "logout_submitted", "complete", "uncertain",
})
_HISTORY_CLEANUP_STATUSES = _CLEANUP_STATUSES | {"failed"}
_RESUMABLE_STAGES = frozenset({"pending", "passkeys_removed"})


def _owner_hash(owner: str) -> str:
    return hashlib.sha256(owner.encode("utf-8")).hexdigest()


def _email(value: object) -> str:
    return str(value or "").strip().casefold()


def _secret(value: object) -> str:
    return str(value or "").strip()


def sanitize_cleanup(raw: object, *, history: bool = False, now: str = "") -> dict | None:
    """Keep only validated cleanup facts, never arbitrary diagnostics."""
    allowed_statuses = _HISTORY_CLEANUP_STATUSES if history else _CLEANUP_STATUSES
    if (not isinstance(raw, dict) or not isinstance(raw.get("status"), str)
        or raw["status"] not in allowed_statuses):
        return None
    status = raw["status"]
    passkeys = raw.get("passkeys_removed", False)
    logout = raw.get("logout_all_confirmed", False)
    if status == "complete" and (passkeys is not True or logout is not True):
        if not history:
            return None
        status = "uncertain"
    count = raw.get("removed_count", 0)
    error = raw.get("error")
    diagnostic = raw.get("diagnostic")
    diagnostic_code_value = raw.get("diagnostic_code")
    if diagnostic_code_value is None and isinstance(diagnostic, dict):
        diagnostic_code_value = diagnostic.get("code")
    diagnostic_code = safe_twofa_diagnostic_code(diagnostic_code_value) if history else None
    if (
        not isinstance(passkeys, bool) or not isinstance(logout, bool)
        or type(count) is not int or count < 0
        or (error is not None and not isinstance(error, str))
        or ("access_token_saved" in raw and not isinstance(raw["access_token_saved"], bool))
        or (history and "required" in raw and not isinstance(raw["required"], bool))
    ):
        return None
    result = {
        "status": status, "passkeys_removed": passkeys,
        "logout_all_confirmed": logout, "removed_count": count,
        "error": "Security cleanup failed; details withheld" if error and error.strip() else None,
    }
    if diagnostic_code:
        result["diagnostic_code"] = diagnostic_code
        safe_diagnostic = safe_twofa_diagnostic(diagnostic_code)
        if safe_diagnostic:
            result["diagnostic"] = safe_diagnostic
    if history:
        if "required" in raw:
            result["required"] = raw["required"]
    else:
        if "access_token_saved" in raw:
            result["access_token_saved"] = raw["access_token_saved"]
        result["updated_at"] = now
    return result


def _transition_allowed(previous: str, following: str, count: int, old_count: int) -> bool:
    if previous in {"uncertain", "complete"}:
        return False
    if previous == "passkey_submitted" and following == "pending":
        return count == old_count + 1
    if count != old_count:
        return False
    return previous == following or following in {
        "pending": {"passkey_submitted", "passkeys_removed", "uncertain"},
        "passkey_submitted": {"uncertain"},
        "passkeys_removed": {"logout_submitted", "uncertain"},
        "logout_submitted": {"uncertain"},
    }.get(previous, set())


class TwofaPersistence:
    """Operate on account, owner, checkpoint and token in one SQLite transaction."""

    def __init__(self, adapter: Any):
        self.db = adapter

    @staticmethod
    def _load(conn: sqlite3.Connection, account_id: int) -> dict | None:
        stored = conn.execute("SELECT payload FROM accounts WHERE id=?", (int(account_id),)).fetchone()
        row = json.loads(stored["payload"]) if stored is not None else None
        return row if isinstance(row, dict) else None

    @staticmethod
    def _claim(conn: sqlite3.Connection, account_id: int) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT owner_id, stage FROM twofa_security_cleanup_claims WHERE account_id=?",
            (int(account_id),),
        ).fetchone()

    @staticmethod
    def _snapshot(row: dict, email: str, totp_secret: str, generation: str | None) -> bool:
        return bool(
            _email(email) and _email(row.get("email")) == _email(email)
            and _secret(row.get("totp_secret")) == _secret(totp_secret)
            and row.get("twofa_generation") == generation
        )

    def _rotation_owned(
        self, row: dict, owner: str, email: str, secret: str, generation: str | None,
    ) -> bool:
        return bool(
            owner and generation and row.get("twofa_change_in_flight") is True
            and row.get("twofa_change_owner_hash") == _owner_hash(owner)
            and isinstance(row.get("credential_generation"), str)
            and bool(row.get("credential_generation"))
            and row.get("twofa_change_credential_generation") == row.get("credential_generation")
            and self._snapshot(row, email, secret, generation)
        )

    @staticmethod
    def _begin_allowed(row: dict, claim: sqlite3.Row | None, resume: bool) -> bool:
        cleanup = row.get("twofa_security_cleanup")
        disabled = str(row.get("twofa_error") or "").strip().casefold().startswith(
            "remote 2fa disabled; replacement failed:"
        )
        safe_resume = bool(
            disabled and str(row.get("twofa_status") or "").strip().casefold() == "failed"
            and not _secret(row.get("totp_secret")) and row.get("twofa_activation_not_submitted") is True
        )
        return not (
            "twofa_change_in_flight" in row or "twofa_change_owner_hash" in row
            or "twofa_cleanup_claim_hash" in row or claim is not None
            or row.get("totp_setup_status") in {"queued", "running"}
            or (resume and not safe_resume) or (disabled and not (resume and safe_resume))
            or ("twofa_security_cleanup" in row and (
                not isinstance(cleanup, dict) or cleanup.get("status") != "complete"
                or cleanup.get("passkeys_removed") is not True
                or cleanup.get("logout_all_confirmed") is not True
                or cleanup.get("access_token_saved") is not True
            ))
        )

    def claim_twofa_change(
        self, *, email: str, owner_id: str, expected_account_id: int | None,
        expected_totp_secret: str, expected_generation: str | None,
        registration_password: str, resume_after_remote_disable: bool = False,
        purpose: str = "change",
    ) -> dict | None:
        """Find/create and claim in one write transaction; stale snapshots fail closed."""
        email = str(email or "").strip()
        owner = str(owner_id or "").strip()
        if not email or not owner or purpose not in {"change", "setup"}:
            return None
        db = self.db
        db._ensure_sqlite()
        with db._LOCK, closing(db._sqlite_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                matches = conn.execute(
                    "SELECT id, payload FROM accounts WHERE email=? COLLATE NOCASE ORDER BY id LIMIT 2", (email,),
                ).fetchall()
                if len(matches) > 1 or (expected_account_id is None and matches) or (
                    expected_account_id is not None and (not matches or int(matches[0]["id"]) != int(expected_account_id))
                ):
                    conn.rollback()
                    return None
                created = not matches
                if created:
                    account_id = db._allocate_account_id(conn)
                    row = {
                        "id": account_id, "email": email, "created_at": db._now(), "access_token": "",
                        "registration_password": str(registration_password or ""),
                        "totp_secret": _secret(expected_totp_secret) or None,
                        "twofa_status": "pending", "twofa_error": None,
                        "extra_json": json.dumps({"registration_password": registration_password,
                                                  "personal_info_change": "twofa"}, ensure_ascii=False),
                    }
                    if expected_generation is not None:
                        conn.rollback()
                        return None
                else:
                    account_id = int(matches[0]["id"])
                    row = json.loads(matches[0]["payload"])
                    if not isinstance(row, dict) or not self._snapshot(row, email, expected_totp_secret, expected_generation):
                        conn.rollback()
                        return None
                if (not self._begin_allowed(row, self._claim(conn, account_id), resume_after_remote_disable)
                    or (purpose == "setup" and (created or _secret(row.get("totp_secret"))
                        or str(row.get("twofa_status") or "").strip().casefold() not in {"disabled", "pending", "failed"}))):
                    conn.rollback()
                    return None
                generation = uuid.uuid4().hex
                row["twofa_generation"] = generation
                row["token_generation"] = uuid.uuid4().hex
                row["twofa_change_in_flight"] = True
                row["twofa_change_owner_hash"] = _owner_hash(owner)
                row["twofa_change_purpose"] = purpose
                if not isinstance(row.get("credential_generation"), str) or not row["credential_generation"]:
                    row["credential_generation"] = uuid.uuid4().hex
                row["twofa_change_credential_generation"] = row["credential_generation"]
                db._persist_account_row(conn, row, account_id)
                conn.commit()
                return {"account_id": account_id, "created": created, "generation": generation,
                        "access_token": str(row.get("access_token") or "").strip(),
                        "token_generation": row["token_generation"]}
            except Exception:
                conn.rollback()
                raise

    def begin_twofa_change(
        self, acc_id: int, *, owner_id: str, expected_email: str,
        expected_totp_secret: str, expected_generation: str | None,
        registration_password: str, resume_after_remote_disable: bool = False,
    ) -> str | None:
        """Claim an existing account and return its new generation."""
        claim = self.claim_twofa_change(
            email=expected_email, owner_id=owner_id, expected_account_id=acc_id,
            expected_totp_secret=expected_totp_secret, expected_generation=expected_generation,
            registration_password=registration_password, resume_after_remote_disable=resume_after_remote_disable,
        )
        return str(claim["generation"]) if claim else None

    def release_twofa_change(
        self, acc_id: int, *, owner_id: str, expected_email: str, expected_totp_secret: str,
        expected_generation: str, failure_error: str | None = None,
        access_token: str | None = None, expected_access_token: str | None = None,
        expected_token_generation: str | None = None, token_saved: list[bool] | None = None,
    ) -> bool:
        """Release an unsubmitted rotation and save a verified token if its snapshot matches."""
        db = self.db
        saved = False
        db._ensure_sqlite()
        with db._LOCK, closing(db._sqlite_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._load(conn, acc_id)
                if (not row or not self._rotation_owned(row, owner_id, expected_email, expected_totp_secret, expected_generation)
                    or row.get("twofa_change_purpose") not in {"change", "setup"}):
                    conn.rollback()
                    return False
                token = _secret(access_token)
                if (token and isinstance(expected_token_generation, str) and expected_token_generation
                    and expected_access_token is not None
                    and row.get("token_generation") == expected_token_generation
                    and _secret(row.get("access_token")) == _secret(expected_access_token)):
                    row.update({"access_token": token, "token_expired": False, "token_expires_at": None,
                                "token_generation": uuid.uuid4().hex})
                    saved = True
                if failure_error is not None:
                    row["twofa_status"] = "failed"
                    row["twofa_error"] = str(failure_error).strip() or "2FA change failed"
                row.pop("twofa_change_in_flight", None)
                row.pop("twofa_change_owner_hash", None)
                row.pop("twofa_change_purpose", None)
                row.pop("twofa_change_credential_generation", None)
                db._persist_account_row(conn, row, int(acc_id))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        if saved:
            db._sync_account_exports_after_row_update()
        if token_saved is not None:
            token_saved.append(saved)
        return True

    def finish_twofa_setup(
        self, acc_id: int, *, owner_id: str, expected_email: str, expected_totp_secret: str,
        expected_generation: str, totp_secret: str, access_token: str, extra: dict,
        email_source: str | None = None, proxy_used: str | None = None,
        registration_ip: str | None = None, account_locale: str | None = None,
        account_country: str | None = None, account_locale_source: str | None = None,
        source_cdk: str | None = None,
    ) -> bool:
        """Commit confirmed setup and Outlook state while retaining the archive owner."""
        new_secret, token = _secret(totp_secret), _secret(access_token)
        if not new_secret or not token or not isinstance(extra, dict):
            return False
        db = self.db
        db._ensure_sqlite()
        with db._LOCK, closing(db._sqlite_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._load(conn, acc_id)
                if (not row or not self._rotation_owned(row, owner_id, expected_email,
                                                         expected_totp_secret, expected_generation)
                    or row.get("twofa_change_purpose") != "setup"):
                    conn.rollback()
                    return False
                password_views = (db._registration_password(row), db._extract_registration_password(row))
                setup_extra = dict(extra)
                stored_export_password = db._extract_registration_password(row)
                if stored_export_password:
                    setup_extra["registration_password"] = stored_export_password
                else:
                    setup_extra.pop("registration_password", None)
                user = setup_extra.get("user") if isinstance(setup_extra.get("user"), dict) else {}
                account = extra.get("account") if isinstance(extra.get("account"), dict) else {}
                codex = extra.get("codex") if isinstance(extra.get("codex"), dict) else {}
                values = {
                    "user_id": user.get("id"), "user_name": user.get("name"),
                    "plan_type": account.get("planType"), "expires_at": extra.get("expires"),
                    "proxy_used": proxy_used, "registration_ip": registration_ip,
                    "account_locale": account_locale, "account_country": account_country,
                    "account_locale_source": account_locale_source, "email_source": email_source,
                    "source_cdk": source_cdk, "registration_driver": extra.get("registration_driver"),
                    "codex_status": codex.get("status"),
                    "codex_error": codex.get("message") if codex.get("status") == "failed" else None,
                }
                for key, value in values.items():
                    if value is not None:
                        row[key] = value
                row.update({"totp_secret": new_secret, "twofa_status": "active", "twofa_error": None,
                            "access_token": token, "token_expired": False, "token_expires_at": None,
                            "token_generation": uuid.uuid4().hex, "archived": False, "archived_at": None,
                            "extra_json": json.dumps(setup_extra, ensure_ascii=False),
                            "twofa_change_purpose": "setup_committed"})
                if password_views != (db._registration_password(row), db._extract_registration_password(row)):
                    conn.rollback()
                    return False
                outlook = conn.execute(
                    "SELECT id, payload FROM email_pool WHERE source=? AND email=? COLLATE NOCASE LIMIT 1",
                    (db._EMAIL_SOURCES["outlook"], expected_email),
                ).fetchone()
                if outlook is not None:
                    pool = json.loads(outlook["payload"])
                    row.update({"password": pool.get("password"), "client_id": pool.get("client_id"),
                                "refresh_token": pool.get("refresh_token"), "original_email_line": db._outlook_line(pool)})
                    pool.update({"status": "used", "used_at": pool.get("used_at") or db._now(),
                                 "registered_account_id": int(acc_id), "access_token": token,
                                 "totp_secret": new_secret, "completed_at": db._now()})
                    conn.execute("UPDATE email_pool SET status=?, updated_at=?, payload=? WHERE id=?",
                                 ("used", db._now(), json.dumps(pool, ensure_ascii=False), int(outlook["id"])))
                db._persist_account_row(conn, row, int(acc_id))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        db._sync_account_exports_after_row_update()
        return True

    def finalize_twofa_setup(
        self, acc_id: int, *, owner_id: str, expected_email: str,
        expected_totp_secret: str, expected_generation: str,
    ) -> bool:
        """Release a committed setup only after its owner finishes the archive."""
        db = self.db
        db._ensure_sqlite()
        with db._LOCK, closing(db._sqlite_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._load(conn, acc_id)
                if (not row or not self._rotation_owned(row, owner_id, expected_email,
                                                         expected_totp_secret, expected_generation)
                    or row.get("twofa_change_purpose") != "setup_committed"):
                    conn.rollback()
                    return False
                for key in ("twofa_change_in_flight", "twofa_change_owner_hash", "twofa_change_purpose",
                            "twofa_change_credential_generation", "twofa_activation_not_submitted"):
                    row.pop(key, None)
                db._persist_account_row(conn, row, int(acc_id))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        db._sync_account_exports_after_row_update()
        return True

    def update_twofa_setup_metadata(
        self, acc_id: int, *, owner_id: str, expected_email: str,
        expected_totp_secret: str, expected_generation: str, updates: dict,
    ) -> bool:
        """Merge post-auth registration metadata while setup ownership remains held."""
        if not isinstance(updates, dict):
            return False
        db = self.db
        db._ensure_sqlite()
        with db._LOCK, closing(db._sqlite_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._load(conn, acc_id)
                if (not row or not self._rotation_owned(row, owner_id, expected_email,
                                                         expected_totp_secret, expected_generation)
                    or row.get("twofa_change_purpose") != "setup_committed"):
                    conn.rollback()
                    return False
                raw_extra = row.get("extra_json")
                try:
                    extra = json.loads(raw_extra) if isinstance(raw_extra, str) and raw_extra else {}
                except (TypeError, ValueError, json.JSONDecodeError):
                    extra = {}
                if not isinstance(extra, dict):
                    extra = {}
                extra.update(updates)
                row["extra_json"] = json.dumps(extra, ensure_ascii=False)
                codex = extra.get("codex") if isinstance(extra.get("codex"), dict) else None
                if codex is not None:
                    status = str(codex.get("status") or "").strip()
                    if status:
                        row["codex_status"] = status
                    row["codex_error"] = (
                        codex.get("message") if status == "failed" else None
                    )
                db._persist_account_row(conn, row, int(acc_id))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        db._sync_account_exports_after_row_update()
        return True

    def update_account_2fa(
        self, acc_id: int | None = None, email: str | None = None, *, status: str,
        totp_secret: str | None = None, error: str | None = None,
        registration_password: str | None = None, security_cleanup: dict | None = None,
        activation_not_submitted: bool = False, claim_owner_id: str | None = None,
        rotation_owner_id: str | None = None, expected_email: str | None = None,
        expected_totp_secret: str | None = None, expected_generation: str | None = None,
        access_token: str | None = None, session_cookies: list[dict] | None = None,
    ) -> bool:
        """Commit an owned rotation or a non-rotation result fenced against existing generations."""
        if activation_not_submitted and (status != "failed" or totp_secret or security_cleanup is not None):
            return False
        db = self.db
        cleanup = sanitize_cleanup(security_cleanup, now=db._now()) if security_cleanup is not None else None
        owner = str(rotation_owner_id or "").strip()
        cleanup_owner = str(claim_owner_id or "").strip()
        cleanup_complete = bool(
            cleanup is not None
            and cleanup.get("status") == "complete"
            and cleanup.get("passkeys_removed") is True
            and cleanup.get("logout_all_confirmed") is True
        )
        if security_cleanup is not None and (
            cleanup is None
            or cleanup.get("status") not in {"pending", "complete"}
            or (cleanup.get("status") == "pending" and not cleanup_owner)
            or (cleanup.get("status") == "complete" and not cleanup_complete)
            or not owner
            or status != "active" or not _secret(totp_secret)
        ):
            return False
        if claim_owner_id is not None and not cleanup_owner:
            return False
        cookies = list(session_cookies) if isinstance(session_cookies, list) and session_cookies else None
        db._ensure_sqlite()
        with db._LOCK, closing(db._sqlite_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if acc_id is None and _email(email):
                    stored = conn.execute(
                        "SELECT id FROM accounts WHERE email=? COLLATE NOCASE ORDER BY id LIMIT 2", (str(email).strip(),),
                    ).fetchall()
                    acc_id = int(stored[0]["id"]) if len(stored) == 1 else None
                row = self._load(conn, acc_id) if acc_id is not None else None
                if not row or self._claim(conn, acc_id) is not None or "twofa_cleanup_claim_hash" in row:
                    conn.rollback()
                    return False
                previous_row = dict(row)
                if owner:
                    if (not self._rotation_owned(row, owner, expected_email or "", expected_totp_secret or "", expected_generation)
                        or row.get("twofa_change_purpose") != "change"):
                        conn.rollback()
                        return False
                    if cleanup is None and not activation_not_submitted:
                        conn.rollback()
                        return False
                    if row.get("twofa_change_credential_generation") != row.get("credential_generation"):
                        conn.rollback()
                        return False
                else:
                    # Legacy setup/retry writers carry no generation. Never let one
                    # change a rotated factor, an active factor, or an owned intent.
                    existing_secret = _secret(row.get("totp_secret"))
                    if (
                        row.get("twofa_generation") is not None or "twofa_change_in_flight" in row
                        or "twofa_security_cleanup" in row
                        or (existing_secret and existing_secret != _secret(totp_secret))
                    ):
                        conn.rollback()
                        return False
                row.update({"totp_secret": _secret(totp_secret) or None,
                            "twofa_status": str(status or "failed").strip() or "failed",
                            "twofa_error": str(error or "").strip() or None})
                if registration_password is not None:
                    row["registration_password"] = str(registration_password or "")
                if cleanup is not None:
                    token = _secret(access_token)
                    if token:
                        row.update({"access_token": token, "token_expired": False, "token_expires_at": None,
                                    "token_generation": uuid.uuid4().hex})
                    if cookies is not None:
                        row["session_cookies"] = cookies
                        row["session_cookies_updated_at"] = db._now()
                    cleanup["access_token_saved"] = bool(token)
                    row["twofa_security_cleanup"] = cleanup
                    row.pop("twofa_change_in_flight", None)
                    row.pop("twofa_change_owner_hash", None)
                    row.pop("twofa_change_purpose", None)
                    row.pop("twofa_change_credential_generation", None)
                    row.pop("twofa_activation_not_submitted", None)
                    # Capture any credential revision and cleanup ownership before
                    # the single account-row write visible to other observers.
                    db._prepare_account_credential_generation(row, previous_row)
                    if cleanup_complete:
                        row.pop("twofa_cleanup_claim_hash", None)
                        row.pop("twofa_cleanup_credential_generation", None)
                    else:
                        row["twofa_cleanup_credential_generation"] = row["credential_generation"]
                        conn.execute(
                            "INSERT INTO twofa_security_cleanup_claims(account_id,owner_id,stage,claimed_at) VALUES(?,?,?,?)",
                            (int(acc_id), cleanup_owner, "pending", db._now()),
                        )
                        row["twofa_cleanup_claim_hash"] = _owner_hash(cleanup_owner)
                elif activation_not_submitted:
                    row["twofa_activation_not_submitted"] = True
                    row.pop("twofa_change_in_flight", None)
                    row.pop("twofa_change_owner_hash", None)
                    row.pop("twofa_change_purpose", None)
                    row.pop("twofa_change_credential_generation", None)
                if row["twofa_status"] == "active":
                    row["archived"] = False
                    row["archived_at"] = None
                db._persist_account_row(
                    conn,
                    row,
                    int(acc_id),
                    allow_credential_change=cleanup is not None and bool(owner),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        if cleanup_complete:
            db._sync_account_exports_after_row_update()
        return True

    def claim_twofa_security_cleanup(
        self, acc_id: int, *, stage: str, owner_id: str, expected_email: str,
        expected_totp_secret: str, expected_generation: str, expected_removed_count: int,
    ) -> str | None:
        """Acquire an unowned safe checkpoint; existing claims never expire."""
        owner = str(owner_id or "").strip()
        if not owner or not expected_generation or stage not in _RESUMABLE_STAGES or type(expected_removed_count) is not int:
            return None
        db = self.db
        db._ensure_sqlite()
        with db._LOCK, closing(db._sqlite_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._load(conn, acc_id)
                cleanup = row.get("twofa_security_cleanup") if row else None
                if (
                    not isinstance(cleanup, dict) or cleanup.get("status") != stage
                    or cleanup.get("removed_count") != expected_removed_count
                    or str(row.get("twofa_status") or "").strip().casefold() != "active"
                    or not _secret(expected_totp_secret) or not self._snapshot(row, expected_email, expected_totp_secret, expected_generation)
                    or not isinstance(row.get("credential_generation"), str) or not row.get("credential_generation")
                    or row.get("twofa_cleanup_credential_generation") != row.get("credential_generation")
                    or "twofa_change_in_flight" in row or "twofa_cleanup_claim_hash" in row
                    or self._claim(conn, acc_id) is not None
                ):
                    conn.rollback()
                    return None
                conn.execute("INSERT INTO twofa_security_cleanup_claims(account_id,owner_id,stage,claimed_at) VALUES(?,?,?,?)",
                             (int(acc_id), owner, stage, db._now()))
                row["twofa_cleanup_claim_hash"] = _owner_hash(owner)
                db._persist_account_row(conn, row, int(acc_id))
                conn.commit()
                return owner
            except sqlite3.IntegrityError:
                conn.rollback()
                return None
            except Exception:
                conn.rollback()
                raise

    def _cleanup_owned(
        self, conn: sqlite3.Connection, account_id: int, row: dict | None, *, owner: str,
        email: str, secret: str, generation: str, stage: str | None = None,
    ) -> bool:
        cleanup = row.get("twofa_security_cleanup") if row else None
        claim = self._claim(conn, account_id)
        return bool(
            isinstance(cleanup, dict) and owner and generation and claim is not None
            and claim["owner_id"] == owner and claim["stage"] == cleanup.get("status")
            and (stage is None or claim["stage"] == stage)
            and row.get("twofa_cleanup_claim_hash") == _owner_hash(owner)
            and str(row.get("twofa_status") or "").strip().casefold() == "active"
            and _secret(secret) and self._snapshot(row, email, secret, generation)
            and isinstance(row.get("credential_generation"), str) and bool(row.get("credential_generation"))
            and row.get("twofa_cleanup_credential_generation") == row.get("credential_generation")
            and "twofa_change_in_flight" not in row
        )

    def owns_twofa_security_cleanup_claim(
        self, acc_id: int, *, owner_id: str, stage: str, email: str, totp_secret: str,
        generation: str, removed_count: int,
    ) -> bool:
        if stage not in _RESUMABLE_STAGES or type(removed_count) is not int:
            return False
        db = self.db
        db._ensure_sqlite()
        with closing(db._sqlite_conn()) as conn:
            row = self._load(conn, acc_id)
            return bool(self._cleanup_owned(conn, acc_id, row, owner=owner_id, email=email,
                                             secret=totp_secret, generation=generation, stage=stage)
                        and row["twofa_security_cleanup"].get("removed_count") == removed_count)

    def has_twofa_security_cleanup_claim(self, acc_id: int) -> bool:
        db = self.db
        db._ensure_sqlite()
        with closing(db._sqlite_conn()) as conn:
            row = self._load(conn, acc_id)
            return self._claim(conn, acc_id) is not None or bool(row and "twofa_cleanup_claim_hash" in row)

    def release_twofa_security_cleanup_claim(
        self, acc_id: int, *, owner_id: str, expected_email: str,
        expected_totp_secret: str, expected_generation: str,
    ) -> bool:
        db = self.db
        db._ensure_sqlite()
        with db._LOCK, closing(db._sqlite_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._load(conn, acc_id)
                cleanup = row.get("twofa_security_cleanup") if row else None
                if (not isinstance(cleanup, dict) or cleanup.get("status") not in _RESUMABLE_STAGES
                    or not self._cleanup_owned(conn, acc_id, row, owner=owner_id, email=expected_email,
                                               secret=expected_totp_secret, generation=expected_generation)):
                    conn.rollback()
                    return False
                conn.execute("DELETE FROM twofa_security_cleanup_claims WHERE account_id=? AND owner_id=?",
                             (int(acc_id), owner_id))
                row.pop("twofa_cleanup_claim_hash", None)
                db._persist_account_row(conn, row, int(acc_id))
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise

    def update_twofa_security_cleanup(
        self, acc_id: int, *, status: str, passkeys_removed: bool = False,
        logout_all_confirmed: bool = False, removed_count: int = 0, error: str | None = None,
        claim_owner_id: str, expected_email: str, expected_totp_secret: str, expected_generation: str,
    ) -> bool:
        db = self.db
        cleanup = sanitize_cleanup({"status": status, "passkeys_removed": passkeys_removed,
                                    "logout_all_confirmed": logout_all_confirmed,
                                    "removed_count": removed_count, "error": error}, now=db._now())
        if (cleanup is None or status == "complete"
            or (status in {"pending", "passkey_submitted"} and (passkeys_removed or logout_all_confirmed))
            or (status in {"passkeys_removed", "logout_submitted"} and (not passkeys_removed or logout_all_confirmed))
            or (status == "uncertain" and logout_all_confirmed)):
            return False
        db._ensure_sqlite()
        with db._LOCK, closing(db._sqlite_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._load(conn, acc_id)
                previous = row.get("twofa_security_cleanup") if row else None
                previous_count = previous.get("removed_count") if isinstance(previous, dict) else None
                if (not self._cleanup_owned(conn, acc_id, row, owner=claim_owner_id, email=expected_email,
                                            secret=expected_totp_secret, generation=expected_generation)
                    or type(previous_count) is not int or previous_count < 0
                    or not _transition_allowed(str(previous.get("status") or ""), status, removed_count, previous_count)):
                    conn.rollback()
                    return False
                if isinstance(previous.get("access_token_saved"), bool):
                    cleanup["access_token_saved"] = previous["access_token_saved"]
                if status == "logout_submitted":
                    # Any token present before the remote logout may be revoked.
                    row["access_token"] = ""
                    row["token_expired"] = True
                    row["token_expires_at"] = None
                    row["token_generation"] = uuid.uuid4().hex
                    row.pop("session_cookies", None)
                    row.pop("session_cookies_updated_at", None)
                row["twofa_security_cleanup"] = cleanup
                conn.execute("UPDATE twofa_security_cleanup_claims SET stage=? WHERE account_id=? AND owner_id=?",
                             (status, int(acc_id), claim_owner_id))
                db._persist_account_row(conn, row, int(acc_id))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        if status == "logout_submitted":
            db._sync_account_exports_after_row_update()
        return True

    def save_twofa_cleanup_access_token(
        self, acc_id: int, *, access_token: str, claim_owner_id: str, expected_access_token: str,
        expected_email: str, expected_totp_secret: str, expected_generation: str,
    ) -> bool:
        token = _secret(access_token)
        if not token:
            return False
        db = self.db
        db._ensure_sqlite()
        with db._LOCK, closing(db._sqlite_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._load(conn, acc_id)
                cleanup = row.get("twofa_security_cleanup") if row else None
                if (not isinstance(cleanup, dict) or cleanup.get("status") not in _RESUMABLE_STAGES
                    or not self._cleanup_owned(conn, acc_id, row, owner=claim_owner_id, email=expected_email,
                                               secret=expected_totp_secret, generation=expected_generation)
                    or _secret(row.get("access_token")) != _secret(expected_access_token)):
                    conn.rollback()
                    return False
                row.update({"access_token": token, "token_expired": False, "token_expires_at": None,
                            "token_generation": uuid.uuid4().hex})
                cleanup["access_token_saved"] = True
                cleanup["updated_at"] = db._now()
                db._persist_account_row(conn, row, int(acc_id))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        db._sync_account_exports_after_row_update()
        return True

    def complete_twofa_security_cleanup(
        self, acc_id: int, *, expected_access_token: str, removed_count: int, claim_owner_id: str,
        expected_email: str, expected_totp_secret: str, expected_generation: str,
    ) -> bool:
        """Complete only after logout intent quarantined all pre-logout tokens."""
        db = self.db
        cleanup = sanitize_cleanup({"status": "complete", "passkeys_removed": True,
                                    "logout_all_confirmed": True, "removed_count": removed_count}, now=db._now())
        if cleanup is None or not _secret(expected_access_token):
            return False
        db._ensure_sqlite()
        with db._LOCK, closing(db._sqlite_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._load(conn, acc_id)
                previous = row.get("twofa_security_cleanup") if row else None
                if (not self._cleanup_owned(conn, acc_id, row, owner=claim_owner_id, email=expected_email,
                                            secret=expected_totp_secret, generation=expected_generation, stage="logout_submitted")
                    or previous.get("passkeys_removed") is not True
                    or previous.get("access_token_saved") is not True
                    or previous.get("removed_count") != removed_count
                    or _secret(row.get("access_token")) or row.get("token_expired") is not True):
                    conn.rollback()
                    return False
                cleanup["access_token_saved"] = True
                row["twofa_security_cleanup"] = cleanup
                row["token_generation"] = uuid.uuid4().hex
                row.pop("twofa_cleanup_claim_hash", None)
                row.pop("twofa_cleanup_credential_generation", None)
                conn.execute("DELETE FROM twofa_security_cleanup_claims WHERE account_id=? AND owner_id=?",
                             (int(acc_id), claim_owner_id))
                db._persist_account_row(conn, row, int(acc_id))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        db._sync_account_exports_after_row_update()
        return True

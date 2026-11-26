"""Import mailbox material as already-registered account records."""
from __future__ import annotations

import json
from contextlib import closing

from core import db


def import_registered_email_accounts(records: list[dict], source: str | None) -> tuple[int, int]:
    """Create accounts and consume their mailbox rows in one SQLite transaction."""
    source_key = (source or "").strip().lower()
    if source_key not in {"outlook", "generic_api", "imap"}:
        raise ValueError("source 必须显式传入 outlook / generic_api / imap")

    with db._LOCK:
        db._ensure_sqlite()
        with closing(db._sqlite_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                accounts = db._load_accounts(conn=conn)
                mailbox_rows = db._load_collection(source_key, conn=conn)
                next_account_id = db._account_next_id(conn)
                inserted = skipped = 0

                for raw in records:
                    email = (raw.get("email") or "").strip()
                    if not email:
                        skipped += 1
                        continue
                    if db._find_by_email(accounts, email):
                        skipped += 1
                        continue

                    now = db._now()
                    original_line = email
                    if source_key == "imap":
                        password = str(raw.get("imap_password") or raw.get("password") or "").strip()
                        server = str(raw.get("imap_server") or raw.get("server") or "").strip()
                        try:
                            port = int(raw.get("imap_port") or raw.get("port") or 993)
                        except (TypeError, ValueError):
                            port = 0
                        if not password or not server or not (1 <= port <= 65535):
                            skipped += 1
                            continue
                        ssl_raw = raw.get("imap_ssl", raw.get("use_ssl", True))
                        use_ssl = ssl_raw if isinstance(ssl_raw, bool) else str(ssl_raw).strip().lower() not in {
                            "0", "false", "no", "off",
                        }
                        pool_row = db._find_by_email(mailbox_rows, email)
                        values = {
                            "imap_password": password,
                            "imap_server": server,
                            "imap_port": port,
                            "imap_username": str(raw.get("imap_username") or raw.get("username") or "").strip(),
                            "imap_ssl": bool(use_ssl),
                        }
                        if pool_row is None:
                            pool_row = {
                                "id": db._next_id(mailbox_rows), "email": email, **values,
                                "status": "used", "used_at": now,
                                "note": "导入为已注册账号，用于 Codex 授权", "imported_at": now,
                            }
                            mailbox_rows.append(pool_row)
                        else:
                            pool_row.update(values)
                        pool_row["status"] = "used"
                        pool_row["used_at"] = pool_row.get("used_at") or now
                        pool_row["completed_at"] = pool_row.get("completed_at") or now
                        pool_row["note"] = pool_row.get("note") or "导入为已注册账号，用于 Codex 授权"
                        pool_row["copy_line"] = db._imap_email_line(pool_row)
                        original_line = db._imap_email_line(pool_row)
                    elif source_key == "generic_api":
                        code_url = (raw.get("code_url") or raw.get("url") or "").strip()
                        if not code_url:
                            skipped += 1
                            continue
                        pool_row = db._find_by_email(mailbox_rows, email)
                        if pool_row is None:
                            pool_row = {
                                "id": db._next_id(mailbox_rows), "email": email, "code_url": code_url,
                                "status": "used", "used_at": now,
                                "note": "导入为已注册账号，用于 Codex 授权", "imported_at": now,
                            }
                            mailbox_rows.append(pool_row)
                        else:
                            pool_row["code_url"] = code_url or pool_row.get("code_url")
                        pool_row["status"] = "used"
                        pool_row["used_at"] = pool_row.get("used_at") or now
                        pool_row["completed_at"] = pool_row.get("completed_at") or now
                        pool_row["note"] = pool_row.get("note") or "导入为已注册账号，用于 Codex 授权"
                        pool_row["copy_line"] = db._generic_api_email_line(pool_row)
                        original_line = db._generic_api_email_line(pool_row)
                    else:
                        password = (raw.get("password") or "").strip()
                        client_id = (raw.get("client_id") or raw.get("clientId") or "").strip()
                        refresh_token = (raw.get("refresh_token") or raw.get("refreshToken") or "").strip()
                        if not (password and client_id and refresh_token):
                            skipped += 1
                            continue
                        pool_row = db._find_by_email(mailbox_rows, email)
                        if pool_row is None:
                            pool_row = {
                                "id": db._next_id(mailbox_rows), "email": email,
                                "password": password, "client_id": client_id,
                                "refresh_token": refresh_token, "status": "used", "used_at": now,
                                "note": "导入为已注册账号，用于 Codex 授权", "imported_at": now,
                            }
                            mailbox_rows.append(pool_row)
                        else:
                            pool_row["password"] = password or pool_row.get("password")
                            pool_row["client_id"] = client_id or pool_row.get("client_id")
                            pool_row["refresh_token"] = refresh_token or pool_row.get("refresh_token")
                        pool_row["status"] = "used"
                        pool_row["used_at"] = pool_row.get("used_at") or now
                        pool_row["completed_at"] = pool_row.get("completed_at") or now
                        pool_row["note"] = pool_row.get("note") or "导入为已注册账号，用于 Codex 授权"
                        pool_row["copy_line"] = db._outlook_line(pool_row)
                        original_line = db._outlook_line(pool_row)

                    row_id = next_account_id
                    next_account_id += 1
                    access_token = (raw.get("access_token") or raw.get("token") or "").strip()
                    totp_secret = (raw.get("totp_secret") or raw.get("totp") or "").strip() or None
                    account = {
                        "id": row_id,
                        "email": email,
                        "created_at": now,
                        "access_token": access_token,
                        "totp_secret": totp_secret,
                        "user_id": raw.get("user_id"),
                        "user_name": raw.get("user_name") or "Imported Account",
                        "plan_type": raw.get("plan_type"),
                        "expires_at": raw.get("expires_at"),
                        "device_id": raw.get("device_id"),
                        "registration_password": (raw.get("registration_password") or raw.get("account_password") or "").strip(),
                        "proxy_used": raw.get("proxy_used"),
                        "email_source": source_key,
                        "extra_json": json.dumps({"imported_registered": True}, ensure_ascii=False),
                        "codex_status": raw.get("codex_status") or "",
                        "codex_error": raw.get("codex_error"),
                        "updated_at": now,
                        "original_email_line": original_line,
                    }
                    if source_key == "outlook":
                        account["password"] = pool_row.get("password")
                        account["client_id"] = pool_row.get("client_id")
                        account["refresh_token"] = pool_row.get("refresh_token")
                    account["copy_line"] = db._account_line(account)
                    accounts.append(account)

                    pool_row["registered_account_id"] = row_id
                    pool_row["access_token"] = access_token
                    if totp_secret:
                        pool_row["totp_secret"] = totp_secret
                    inserted += 1

                db._save_accounts(accounts, conn=conn)
                if source_key == "outlook":
                    db._save_outlook(mailbox_rows, conn=conn)
                elif source_key == "generic_api":
                    db._save_generic_api_emails(mailbox_rows, conn=conn)
                else:
                    db._save_imap_emails(mailbox_rows, conn=conn)
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        if inserted:
            db._refresh_account_exports_after_bulk_write(best_effort=True)
        return inserted, skipped

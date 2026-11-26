"""Persist personal-information batches and fence credential exports."""
from __future__ import annotations

import hashlib
import json
import threading
import uuid
from contextlib import closing
from typing import Callable

from core.personal_info_change_history import sanitize_personal_info_change_results

_STATE_KEY = "personal_info_change_batches"
_MAX_BATCHES = 32


class PersonalInfoChangeStore:
    """Store sanitized batches and resolve export rows under a SQLite lock."""

    def __init__(
        self,
        *,
        connect: Callable,
        ensure_sqlite: Callable,
        decorate_account: Callable,
        account_line: Callable,
        now: Callable,
        lock: threading.RLock,
    ):
        self._connect = connect
        self._ensure_sqlite = ensure_sqlite
        self._decorate_account = decorate_account
        self._account_line = account_line
        self._now = now
        self._lock = lock

    def save_batch(self, batch_id: str, mode: str, results: list[dict]) -> dict:
        batch_key = str(batch_id or "").strip()
        mode_key = str(mode or "").strip().lower()
        if not batch_key:
            raise ValueError("personal information batch_id is required")
        if mode_key not in {"email", "twofa", "password"}:
            raise ValueError("personal information mode is invalid")

        safe_results = sanitize_personal_info_change_results(results)
        with self._lock:
            self._ensure_sqlite()
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    state = self._read_state(conn)
                    candidate_ids = self._eligible_account_ids(
                        conn, safe_results, mode=mode_key,
                    )
                    candidate_ids = self._bind_candidate_identities(conn, candidate_ids)
                    revision = self._revision(mode_key, safe_results, candidate_ids)
                    batch = {
                        "batch_id": batch_key,
                        "mode": mode_key,
                        "created_at": self._now(),
                        "results": safe_results,
                        "exportable_count": len(candidate_ids),
                        "export_account_ids": candidate_ids,
                        "export_revision": revision,
                    }
                    batches = state.get("batches")
                    if not isinstance(batches, dict):
                        batches = {}
                    batches[batch_key] = batch
                    if len(batches) > _MAX_BATCHES:
                        ordered_ids = sorted(
                            batches,
                            key=lambda value: str((batches[value] or {}).get("created_at") or ""),
                            reverse=True,
                        )
                        batches = {key: batches[key] for key in ordered_ids[:_MAX_BATCHES]}
                    self._write_state(conn, {"latest_batch_id": batch_key, "batches": batches})
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
        public_batch = dict(batch)
        public_batch.pop("export_account_ids", None)
        return public_batch

    def get_batch(self, batch_id: str | None = None) -> dict | None:
        requested_id = str(batch_id or "").strip()
        with self._lock:
            self._ensure_sqlite()
            with closing(self._connect()) as conn:
                state = self._read_state(conn)
        batches = state.get("batches")
        if not isinstance(batches, dict):
            return None
        selected_id = requested_id or str(state.get("latest_batch_id") or "").strip()
        batch = batches.get(selected_id)
        if not isinstance(batch, dict):
            return None
        public_batch = dict(batch)
        public_batch.pop("export_account_ids", None)
        return public_batch

    def get_export_rows(self, batch_id: str | None = None) -> list[dict]:
        self._lock.acquire()
        conn = None
        try:
            self._ensure_sqlite()
            conn = self._connect()
            conn.execute("BEGIN")
            state = self._read_state(conn)
            batches = state.get("batches") if isinstance(state, dict) else None
            selected_id = str(batch_id or "").strip() or str(state.get("latest_batch_id") or "").strip() if isinstance(state, dict) else ""
            batch = batches.get(selected_id) if isinstance(batches, dict) else None
            if not isinstance(batch, dict) or not isinstance(batch.get("results"), list):
                return []
            candidates = self._batch_export_ids(batch)
            return self._resolve_account_rows(conn, batch, candidates)
        finally:
            if conn is not None:
                conn.rollback()
                conn.close()
            self._lock.release()

    def export_snapshot(
        self, batch_id: str | None = None, *, expected_revision: str | None = None,
    ) -> tuple[int, str] | None:
        """Lock account claims through validation and full response assembly."""
        if not isinstance(expected_revision, str) or not expected_revision:
            return None
        snapshot = self._read_export_snapshot(
            batch_id, include_rows=False, expected_revision=expected_revision,
        )
        if snapshot is None:
            return None
        count, content = snapshot
        return count, content

    def _read_export_snapshot(
        self, batch_id: str | None, *, include_rows: bool, expected_revision: str | None = None,
    ):
        self._lock.acquire()
        conn = None
        committed = False
        try:
            self._ensure_sqlite()
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            state = self._read_state(conn)
            batches = state.get("batches")
            if not isinstance(batches, dict):
                return None
            selected_id = str(batch_id or "").strip() or str(state.get("latest_batch_id") or "").strip()
            batch = batches.get(selected_id)
            if not isinstance(batch, dict) or batch.get("export_revision") != expected_revision:
                return None
            result_ids = self._batch_export_ids(batch)
            if not result_ids:
                return (0, "") if not include_rows else (0, [])

            rows = self._resolve_account_rows(conn, batch, result_ids)
            if len(rows) != len(result_ids):
                if include_rows:
                    return len(rows), rows
                return None
            value = rows if include_rows else "".join(
                f"{self._account_line(row, 'modern')}\n" for row in rows
            )
            conn.commit()
            committed = True
            return len(rows), value
        finally:
            try:
                if conn is not None:
                    if not committed:
                        conn.rollback()
                    conn.close()
            finally:
                self._lock.release()

    def _bind_candidate_identities(self, conn, candidates: list[dict]) -> list[dict]:
        bound = []
        for item in candidates:
            stored = conn.execute("SELECT payload FROM accounts WHERE id=?", (item["account_id"],)).fetchone()
            if stored is None:
                return []
            row = json.loads(stored["payload"])
            account_uuid = row.get("account_uuid") if isinstance(row, dict) else None
            credential_generation = row.get("credential_generation") if isinstance(row, dict) else None
            if (
                not isinstance(account_uuid, str) or not account_uuid
                or not isinstance(credential_generation, str) or not credential_generation
            ):
                return []
            line = self._account_line(self._decorate_account(row), "modern")
            line_revision = hashlib.sha256(line.encode("utf-8")).hexdigest()
            bound.append({
                **item,
                "account_uuid": account_uuid,
                "credential_generation": credential_generation,
                "line_revision": line_revision,
            })
        return bound

    @staticmethod
    def _revision(mode: str, results: list[dict], export_account_ids: list[dict]) -> str:
        document = {
            "mode": mode,
            "results": results,
            "export_account_ids": export_account_ids,
        }
        encoded = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _batch_export_ids(self, batch: dict) -> list[tuple[int, str]]:
        results = batch.get("results")
        if not isinstance(results, list):
            return []
        requested = batch.get("export_account_ids")
        if not isinstance(requested, list) or type(batch.get("exportable_count")) is not int:
            return []
        if batch["exportable_count"] != len(requested):
            return []
        expected_revision = batch.get("export_revision")
        if not isinstance(expected_revision, str) or expected_revision != self._revision(
            str(batch.get("mode") or "").strip().casefold(), results, requested,
        ):
            return []
        allowed = set()
        for item in requested:
            if not isinstance(item, dict) or type(item.get("result_index")) is not int:
                return []
            index = item["result_index"]
            account_id = item.get("account_id")
            account_uuid = item.get("account_uuid")
            credential_generation = item.get("credential_generation")
            line_revision = item.get("line_revision")
            if (
                index < 0 or index >= len(results) or type(account_id) is not int or account_id <= 0
                or not isinstance(account_uuid, str) or not account_uuid
                or not isinstance(credential_generation, str) or not credential_generation
                or not isinstance(line_revision, str) or not line_revision
                or not isinstance(results[index], dict) or results[index].get("account_id") != account_id
                or (index, account_id) in allowed
            ):
                return []
            allowed.add((index, account_id))

        candidates = []
        require_cleanup = str(batch.get("mode") or "").strip().casefold() == "twofa"
        identities = {
            item["result_index"]: (
                item["account_uuid"], item["credential_generation"], item["line_revision"],
            )
            for item in requested
        }
        for index, result in enumerate(results):
            if (index, result.get("account_id") if isinstance(result, dict) else None) not in allowed:
                continue
            if not isinstance(result, dict) or not self._result_exportable(result, require_cleanup=require_cleanup):
                return []
            account_id = result.get("account_id")
            if type(account_id) is not int or account_id <= 0:
                return []
            email = result.get("new_email") or result.get("email")
            if not isinstance(email, str) or not email.strip():
                return []
            account_uuid, credential_generation, line_revision = identities[index]
            candidates.append((
                account_id, email.strip().casefold(), account_uuid, credential_generation, line_revision,
            ))
        return candidates if len(candidates) == len(allowed) else []

    def _eligible_account_ids(self, conn, results: list[dict], *, mode: str) -> list[dict]:
        require_cleanup = mode == "twofa"
        candidates = []
        seen = set()
        for index, result in enumerate(results):
            if (
                not isinstance(result, dict)
                or not self._result_exportable(result, require_cleanup=require_cleanup)
            ):
                continue
            account_id = result.get("account_id")
            email = result.get("new_email") or result.get("email")
            if type(account_id) is not int or account_id <= 0 or not isinstance(email, str) or not email.strip():
                continue
            identity = (account_id, email.strip().casefold())
            if identity not in seen:
                seen.add(identity)
                candidates.append((index, identity))
        batch = {"mode": mode}
        rows = self._resolve_account_rows(conn, batch, [identity for _, identity in candidates])
        eligible = {
            (int(row["id"]), str(row.get("email") or "").strip().casefold())
            for row in rows
        }
        return [
            {"result_index": index, "account_id": account_id}
            for index, (account_id, email) in candidates
            if (account_id, email) in eligible
        ]

    def _resolve_account_rows(self, conn, batch: dict, candidates: list[tuple]) -> list[dict]:
        rows = []
        for candidate in candidates:
            account_id, expected_email = candidate[:2]
            expected_uuid = candidate[2] if len(candidate) > 2 else None
            expected_credential_generation = candidate[3] if len(candidate) > 3 else None
            expected_line_revision = candidate[4] if len(candidate) > 4 else None
            stored = conn.execute(
                "SELECT a.payload, c.account_id AS claim_id FROM accounts a "
                "LEFT JOIN twofa_security_cleanup_claims c ON c.account_id=a.id WHERE a.id=?",
                (account_id,),
            ).fetchone()
            if stored is None or stored["claim_id"] is not None:
                continue
            row = json.loads(stored["payload"])
            if not isinstance(row, dict):
                continue
            email = str(row.get("email") or "").strip().casefold()
            if expected_email and email != expected_email:
                continue
            if (
                expected_uuid is not None and row.get("account_uuid") != expected_uuid
                or expected_credential_generation is not None
                and row.get("credential_generation") != expected_credential_generation
                or expected_line_revision is not None
                and hashlib.sha256(
                    self._account_line(self._decorate_account(row), "modern").encode("utf-8")
                ).hexdigest() != expected_line_revision
            ):
                continue
            if "twofa_change_in_flight" in row or "twofa_cleanup_claim_hash" in row:
                continue
            twofa_status = str(row.get("twofa_status") or "").strip().casefold()
            cleanup = row.get("twofa_security_cleanup")
            has_cleanup = "twofa_security_cleanup" in row
            if row.get("twofa_activation_not_submitted") is True or twofa_status in {"failed", "pending"}:
                continue
            if (str(batch.get("mode") or "").strip().casefold() == "twofa" or has_cleanup) and (
                twofa_status != "active" or not str(row.get("totp_secret") or "").strip()
                or not isinstance(cleanup, dict) or cleanup.get("status") != "complete"
                or cleanup.get("passkeys_removed") is not True
                or cleanup.get("logout_all_confirmed") is not True
                or cleanup.get("access_token_saved") is not True
            ):
                continue
            rows.append(self._decorate_account(row))
        return rows

    @staticmethod
    def _result_exportable(result: dict, *, require_cleanup: bool = False) -> bool:
        if not isinstance(result, dict) or result.get("change_status") != "success":
            return False
        if result.get("account_id") is None:
            return False
        if require_cleanup and result.get("security_cleanup_required") is not True:
            return False
        if result.get("security_cleanup_required") is True or require_cleanup:
            cleanup = result.get("security_cleanup")
            return bool(
                result.get("persisted") is True
                and result.get("access_token_saved") is True
                and isinstance(cleanup, dict)
                and cleanup.get("status") == "complete"
                and cleanup.get("passkeys_removed") is True
                and cleanup.get("logout_all_confirmed") is True
                and type(cleanup.get("removed_count")) is int
                and cleanup.get("removed_count", -1) >= 0
            )
        return True

    @staticmethod
    def _read_state(conn) -> dict:
        key = f"named:{_STATE_KEY}"
        row = conn.execute(
            "SELECT payload_json FROM app_documents WHERE document_key=?", (key,),
        ).fetchone()
        if row is None:
            return {}
        try:
            state = json.loads(row["payload_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        return state if isinstance(state, dict) else {}

    @staticmethod
    def _write_state(conn, state: dict) -> None:
        conn.execute(
            "INSERT INTO app_documents(document_key, payload_json, updated_at) "
            "VALUES (?, ?, CURRENT_TIMESTAMP) ON CONFLICT(document_key) DO UPDATE SET "
            "payload_json=excluded.payload_json, updated_at=excluded.updated_at "
            "WHERE app_documents.payload_json <> excluded.payload_json",
            (f"named:{_STATE_KEY}", json.dumps(state, ensure_ascii=False)),
        )

    def _close_export(self, conn, *, commit: bool) -> None:
        try:
            if commit:
                conn.commit()
            else:
                conn.rollback()
        finally:
            conn.close()
            self._lock.release()

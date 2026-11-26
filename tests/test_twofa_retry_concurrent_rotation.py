"""Synthetic retry-versus-rotation contracts in isolated temporary databases."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

_TEST_FILE = Path(__file__).resolve()
if str(_TEST_FILE.parent) not in sys.path:
    sys.path.insert(0, str(_TEST_FILE.parent))
import twofa_concurrency_sandbox as sandbox

_EMAIL = "retry@example.invalid"
_PASSWORD = "synthetic-registration-password"
_TOKEN = "synthetic-session-token"
_SECRET = "JBSWY3DPEHPK3PXP"
_OTHER_SECRET = "GEZDGNBVGY3TQOJQ"
_IS_CHILD = len(sys.argv) > 1 and sys.argv[1] == "--contract"
_db = None
_violations = None


class TwofaRetryConcurrentRotationTests(unittest.TestCase):
    """Run each case in a child guarded before its first project import."""

    def _run_contract(self, method: str) -> None:
        with tempfile.TemporaryDirectory(prefix="twofa-retry-") as directory:
            root = Path(directory).resolve()
            (root / "empty.env").write_text("", encoding="utf-8")
            process = sandbox.launch(_TEST_FILE, root, "--contract", method)
            try:
                stdout, stderr = process.communicate(timeout=3 * sandbox.WORKER_TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate()
                self.fail(f"isolated contract timed out: {method}\n{stdout}\n{stderr}")
            self.assertEqual(process.returncode, 0, f"{method}\n{stdout}\n{stderr}")


class _RetryContracts(unittest.TestCase if _IS_CHILD else object):
    def setUp(self) -> None:
        self.root = Path(os.environ[sandbox.ROOT_VARIABLE]).resolve()
        self.account_id = _db.insert_account(
            email=_EMAIL, access_token="old-token", registration_password=_PASSWORD,
            twofa_status="failed", extra={"registration_password": _PASSWORD, "registration_name": "Test User"},
        )
        self.account_generation = str(_db.get_account(self.account_id).get("credential_generation") or "")
        self.addCleanup(self._assert_no_forbidden_access)

    def _assert_no_forbidden_access(self) -> None:
        self.assertEqual(_violations, [])

    def _account(self) -> dict:
        return _db.get_account(self.account_id)

    def _profile(self):
        return SimpleNamespace(provider="cloak", driver=Mock(), timeout=5, keep_open=False, close=Mock(), cleanup=Mock())

    def _patch_flow(self, *, setup=None, events=None):
        from contextlib import ExitStack

        from core import browser_twofa_retry as retry

        stack = ExitStack()
        self.addCleanup(stack.close)
        self.profile = self._profile()
        self.open_profile = stack.enter_context(patch.object(retry, "open_browser_profile", return_value=self.profile))
        self.proxy = stack.enter_context(patch.object(retry, "preferred_account_proxy", return_value=nullcontext((None, "direct"))))
        self.login = stack.enter_context(patch.object(retry, "_login_existing_account", return_value={
            "accessToken": _TOKEN, "user": {"email": _EMAIL, "id": "user-id", "name": "Test"},
            "account": {"planType": "free"}, "expires": "2028-01-01",
        }))
        self.setup = stack.enter_context(patch.object(retry, "setup_2fa_in_page", side_effect=setup or (lambda *_a, **_k: _SECRET)))
        self.consume = stack.enter_context(patch.object(retry, "mark_email_consumed", side_effect=lambda _email: events.append("consume") if events is not None else True))
        self.archive = stack.enter_context(patch.object(retry, "_append_batch_archive", side_effect=lambda **_kw: events.append("archive") if events is not None else None))
        stack.enter_context(patch.object(retry, "resolve_email_source", return_value="outlook"))
        stack.enter_context(patch.object(retry, "human_delay"))
        for target in (
            "config.register.AUTO_PLAN_CHECK_AFTER_REGISTER", "config.register.AUTO_CODEX_FOR_FREE_AFTER_REGISTER",
            "config.register.AUTO_PAY153_FOR_FREE_TRIAL_AFTER_REGISTER", "config.codex.ENABLE_CODEX_AUTO",
        ):
            stack.enter_context(patch(target, False))
        return retry

    def test_canonical_initialization_backfills_only_invalid_generations(self) -> None:
        base = {
            "email": "fixture@example.invalid", "account_uuid": "fixture-account-uuid",
            "registration_password": _PASSWORD,
            "access_token": _TOKEN, "extra_json": json.dumps({"other": "preserve"}),
            "twofa_change_in_flight": True, "twofa_change_credential_generation": "old-marker",
            "twofa_security_cleanup": {"status": "pending"},
        }
        invalid = [None, "", False, True, 0, 1.25, [], {}]
        payloads = [dict(base), *(dict(base, credential_generation=value) for value in invalid)]
        payloads.extend([
            dict(base, credential_generation="existing-generation"),
            dict(base, credential_generation=" "),
            dict(base, credential_generation="\0"),
        ])
        raw_payloads = [json.dumps(payload, ensure_ascii=False) for payload in payloads]
        raw_payloads.extend(["{", "[]", '"value"', "null"])
        with closing(_db._sqlite_conn()) as conn:
            conn.execute("DELETE FROM accounts WHERE id=?", (self.account_id,))
            conn.executemany(
                "INSERT INTO accounts(id,email,status,archived,created_at,updated_at,payload) "
                "VALUES(?,?,?,1,?,?,?)",
                [(index, "fixture@example.invalid", "failed", "created", "unchanged", raw)
                 for index, raw in enumerate(raw_payloads, 1)],
            )
            conn.executescript("""
                CREATE TABLE generation_updates (account_id INTEGER NOT NULL);
                CREATE TRIGGER record_generation_update AFTER UPDATE ON accounts
                BEGIN INSERT INTO generation_updates VALUES (NEW.id); END;
            """)

        _db._SQLITE_READY = False
        _db._ensure_sqlite()
        with closing(_db._sqlite_conn()) as conn:
            first = conn.execute(
                "SELECT id,email,status,archived,created_at,updated_at,payload FROM accounts ORDER BY id"
            ).fetchall()
            updated_ids = [row[0] for row in conn.execute("SELECT account_id FROM generation_updates ORDER BY account_id")]
        self.assertEqual(updated_ids, list(range(1, len(invalid) + 2)))
        generations = set()
        for index, raw in enumerate(raw_payloads, 1):
            stored = first[index - 1]
            self.assertEqual(tuple(stored[:6]), (index, "fixture@example.invalid", "failed", 1, "created", "unchanged"))
            if index <= len(invalid) + 1:
                actual = json.loads(stored["payload"])
                generation = actual.pop("credential_generation")
                self.assertEqual(UUID(generation).version, 4)
                self.assertEqual(UUID(generation).hex, generation)
                generations.add(generation)
                expected = json.loads(raw)
                expected.pop("credential_generation", None)
                self.assertEqual(actual, expected)
            else:
                self.assertEqual(stored["payload"], raw)
        self.assertEqual(len(generations), len(invalid) + 1)

        _db._SQLITE_READY = False
        _db._ensure_sqlite()
        with closing(_db._sqlite_conn()) as conn:
            second = conn.execute(
                "SELECT id,email,status,archived,created_at,updated_at,payload FROM accounts ORDER BY id"
            ).fetchall()
            updates_after_restart = conn.execute("SELECT COUNT(*) FROM generation_updates").fetchone()[0]
        self.assertEqual([tuple(row) for row in first], [tuple(row) for row in second])
        self.assertEqual(updates_after_restart, len(invalid) + 1)

    def test_backfill_statement_is_atomic_on_failure(self) -> None:
        original = json.dumps({"email": _EMAIL, "registration_password": _PASSWORD})
        with closing(_db._sqlite_conn()) as conn:
            conn.execute("UPDATE accounts SET payload=? WHERE id=?", (original, self.account_id))
            conn.execute(
                "INSERT INTO accounts(id,email,payload) VALUES(?,?,?)",
                (self.account_id + 1, "second@example.invalid", original),
            )
            conn.execute("""
                CREATE TRIGGER reject_generation_update BEFORE UPDATE ON accounts
                WHEN NEW.id = 2 BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END
            """)
        _db._SQLITE_READY = False
        with self.assertRaises(sqlite3.IntegrityError):
            _db._ensure_sqlite()
        with closing(_db._sqlite_conn()) as conn:
            rows = conn.execute("SELECT payload FROM accounts ORDER BY id").fetchall()
        self.assertEqual([row[0] for row in rows], [original, original])
        self.assertFalse(_db._SQLITE_READY)

    def test_retry_uses_backfilled_credential_generation(self) -> None:
        with closing(_db._sqlite_conn()) as conn:
            payload = json.loads(conn.execute(
                "SELECT payload FROM accounts WHERE id=?", (self.account_id,),
            ).fetchone()[0])
            payload.pop("credential_generation")
            conn.execute("UPDATE accounts SET payload=? WHERE id=?", (json.dumps(payload), self.account_id))
        _db._SQLITE_READY = False
        snapshot = self._account()
        generation = snapshot["credential_generation"]
        self.assertEqual(UUID(generation).version, 4)
        retry = self._patch_flow()
        result = retry.run_twofa_retry(snapshot, expected_credential_generation=generation)
        self.assertTrue(result["ok"])
        self.assertEqual(self._account()["credential_generation"], generation)
        self.setup.assert_called_once()
        self.assertNotIn(_PASSWORD, repr(result))
        self.assertNotIn(_TOKEN, repr(result))

    def test_backfilled_generation_fences_password_aba_before_retry(self) -> None:
        with closing(_db._sqlite_conn()) as conn:
            payload = json.loads(conn.execute(
                "SELECT payload FROM accounts WHERE id=?", (self.account_id,),
            ).fetchone()[0])
            payload.pop("credential_generation")
            conn.execute("UPDATE accounts SET payload=? WHERE id=?", (json.dumps(payload), self.account_id))
        _db._SQLITE_READY = False
        snapshot = self._account()
        generation = snapshot["credential_generation"]
        self.assertTrue(_db.update_account_password(self.account_id, password="synthetic-other-password"))
        self.assertTrue(_db.update_account_password(self.account_id, password=_PASSWORD))
        self.assertNotEqual(self._account()["credential_generation"], generation)
        retry = self._patch_flow()
        result = retry.run_twofa_retry(snapshot, expected_credential_generation=generation)
        self.assertFalse(result["ok"])
        self.proxy.assert_not_called()
        self.open_profile.assert_not_called()
        self.setup.assert_not_called()
        self.assertNotIn("twofa_change_in_flight", self._account())

    def test_stale_none_snapshot_after_rotation_fails_before_proxy(self) -> None:
        retry = self._patch_flow()
        stale = self._account()
        self.assertIsNone(stale.get("twofa_generation"))
        rotation = _db.claim_twofa_change(
            email=_EMAIL, owner_id="rotation", expected_account_id=self.account_id,
            expected_totp_secret="", expected_generation=None, registration_password=_PASSWORD,
        )
        self.assertTrue(rotation)
        result = retry.run_twofa_retry(stale, expected_generation=None)
        self.assertFalse(result["ok"])
        self.assertFalse(result["retryable"])
        self.proxy.assert_not_called()
        self.open_profile.assert_not_called()
        self.setup.assert_not_called()
        self.assertTrue(self._account()["twofa_change_in_flight"])

    def test_enqueue_preserves_none_generation_through_worker(self) -> None:
        from core import registration_service as service

        source = _db.create_job(email_source="outlook", email=_EMAIL)
        _db.update_job(source["id"], status="failed", email=_EMAIL, account_id=self.account_id)
        submitted = []

        class Executor:
            def submit(self, fn, *args):
                submitted.append((fn, args))

        with patch.object(service, "_account_supports_twofa_retry", return_value=True), patch.object(
            service, "get_executor", return_value=Executor(),
        ), patch.object(service, "get_twofa_executor", return_value=Executor()), patch(
            "core.rotating_proxy_runtime.prepare_rotating_proxy_lanes",
        ) as prepare:
            queued = service.retry_job(source["id"], workers=1)
        self.assertTrue(queued["ok"])
        prepare.assert_not_called()
        self.assertEqual(len(submitted), 1)
        target, args = submitted[0]
        self.assertIs(target, service._run_twofa_retry_job)
        self.assertIsNone(args[-2])
        self.assertEqual(args[-1], self.account_generation)
        rotation = _db.claim_twofa_change(
            email=_EMAIL, owner_id="rotation", expected_account_id=self.account_id,
            expected_totp_secret="", expected_generation=None, registration_password=_PASSWORD,
        )
        self.assertTrue(rotation)
        self._patch_flow()
        with patch.object(service, "_configured_twofa_retry_driver", return_value="cloak"):
            target(*args)
        job = _db.get_job(queued["job"]["id"])
        self.assertEqual(job["status"], "failed")
        self.proxy.assert_not_called()
        self.setup.assert_not_called()
        self.assertTrue(self._account()["twofa_change_in_flight"])

    def test_rotation_claims_while_retry_waits_on_stale_snapshot(self) -> None:
        retry = self._patch_flow()
        snapshot = self._account()
        waiting = threading.Event()
        proceed = threading.Event()
        results = []
        errors = []
        original_claim = _db.claim_twofa_change

        def delayed_claim(**kwargs):
            if kwargs.get("purpose") == "setup":
                waiting.set()
                if not proceed.wait(sandbox.WORKER_TIMEOUT):
                    raise AssertionError("retry did not resume")
            return original_claim(**kwargs)

        def run_retry():
            try:
                results.append(retry.run_twofa_retry(snapshot, expected_generation=None))
            except Exception as exc:  # noqa: BLE001 - propagate thread failures to the contract.
                errors.append(type(exc).__name__)

        with patch.object(_db, "claim_twofa_change", side_effect=delayed_claim):
            worker = threading.Thread(target=run_retry)
            worker.start()
            try:
                self.assertTrue(waiting.wait(sandbox.WORKER_TIMEOUT))
                rotation = original_claim(
                    email=_EMAIL, owner_id="rotation", expected_account_id=self.account_id,
                    expected_totp_secret="", expected_generation=None, registration_password=_PASSWORD,
                )
                self.assertTrue(rotation)
            finally:
                proceed.set()
                worker.join(sandbox.WORKER_TIMEOUT)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["ok"])
        self.proxy.assert_not_called()
        self.setup.assert_not_called()
        self.assertTrue(self._account()["twofa_change_in_flight"])

    def test_setup_claim_blocks_competing_rotation_until_archive_finalizes(self) -> None:
        events = []
        retry = self._patch_flow(events=events)
        original_finish, original_finalize = _db.finish_twofa_setup, _db.finalize_twofa_setup

        def finish(*args, **kwargs):
            events.append("finish")
            self.assertTrue(self._account()["twofa_change_in_flight"])
            return original_finish(*args, **kwargs)

        def archive(**kwargs):
            events.append("archive")
            row = self._account()
            self.assertEqual(row["twofa_change_purpose"], "setup_committed")
            competing = _db.claim_twofa_change(
                email=_EMAIL, owner_id="rotation", expected_account_id=self.account_id,
                expected_totp_secret=_SECRET, expected_generation=row["twofa_generation"],
                registration_password=_PASSWORD,
            )
            self.assertIsNone(competing)

        def finalize(*args, **kwargs):
            events.append("finalize")
            self.assertTrue(self._account()["twofa_change_in_flight"])
            return original_finalize(*args, **kwargs)

        with patch.object(_db, "finish_twofa_setup", side_effect=finish), patch.object(
            _db, "finalize_twofa_setup", side_effect=finalize,
        ), patch.object(retry, "_append_batch_archive", side_effect=archive):
            result = retry.run_twofa_retry(self._account(), expected_generation=None)
        self.assertTrue(result["ok"])
        self.assertEqual(events, ["finish", "consume", "archive", "finalize"])
        row = self._account()
        self.assertEqual(row["totp_secret"], _SECRET)
        self.assertEqual(row["access_token"], _TOKEN)
        self.assertEqual(row["twofa_status"], "active")
        self.assertNotIn("twofa_change_in_flight", row)
        self.assertNotIn(_SECRET, repr(result))
        self.assertNotIn(_TOKEN, repr(result))
        self.setup.assert_called_once_with(self.profile.driver, _EMAIL, reauth=True, retry_enroll=False)

    def test_ambiguous_enrollment_never_retries_or_releases(self) -> None:
        retry = self._patch_flow(setup=lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("synthetic-token synthetic-secret")))
        with patch.object(_db, "release_twofa_change", wraps=_db.release_twofa_change) as release:
            result = retry.run_twofa_retry(self._account(), max_attempts=3, browser_restart_attempts=3)
        self.assertFalse(result["ok"])
        self.assertIn("không tự động thử lại", result["message"])
        self.setup.assert_called_once()
        self.open_profile.assert_called_once()
        release.assert_not_called()
        self.assertTrue(self._account()["twofa_change_in_flight"])
        self.assertNotIn("synthetic-token", repr(result))

    def test_proven_not_started_can_retry_then_release(self) -> None:
        from core.twofa_setup import TwofaSetupNotStartedError
        retry = self._patch_flow(setup=lambda *_a, **_k: (_ for _ in ()).throw(TwofaSetupNotStartedError("safe")))
        result = retry.run_twofa_retry(self._account(), max_attempts=2, browser_restart_attempts=2)
        self.assertFalse(result["ok"])
        self.assertEqual(self.setup.call_count, 4)
        self.assertEqual(self.open_profile.call_count, 2)
        self.assertNotIn("twofa_change_in_flight", self._account())
        self.assertEqual(self._account()["twofa_status"], "failed")

    def test_failures_after_activation_keep_claim_and_do_not_repeat(self) -> None:
        for boundary in ("finish", "consume", "archive", "finalize"):
            with self.subTest(boundary=boundary):
                if boundary != "finish":
                    self.account_id = _db.insert_account(
                        email=f"{boundary}@example.invalid", access_token="old-token",
                        registration_password=_PASSWORD, twofa_status="failed",
                    )
                account = self._account()
                email = account["email"]
                retry = self._patch_flow()
                self.login.return_value["user"]["email"] = email
                patcher = {
                    "finish": patch.object(_db, "finish_twofa_setup", return_value=False),
                    "consume": patch.object(retry, "mark_email_consumed", side_effect=RuntimeError("private")),
                    "archive": patch.object(retry, "_append_batch_archive", side_effect=RuntimeError("private")),
                    "finalize": patch.object(_db, "finalize_twofa_setup", return_value=False),
                }[boundary]
                with patcher, patch.object(_db, "release_twofa_change", wraps=_db.release_twofa_change) as release:
                    result = retry.run_twofa_retry(account, max_attempts=3, browser_restart_attempts=3)
                self.assertFalse(result["ok"])
                self.setup.assert_called_once()
                self.open_profile.assert_called_once()
                release.assert_not_called()
                row = self._account()
                self.assertTrue(row["twofa_change_in_flight"])
                self.assertEqual(row.get("twofa_change_purpose"), "setup" if boundary == "finish" else "setup_committed")
                self.assertNotIn("private", repr(result))
                self.assertNotIn(_SECRET, repr(result))
                self.assertNotIn(_TOKEN, repr(result))

    def test_registration_save_preserves_provider_metadata_and_side_effect_order(self) -> None:
        from core import (
            account_archive,
            account_locale,
            account_persistence,
            bamboommo_client,
            email_provider,
            otpgmail_client,
            remail_client,
        )

        providers = {
            "remail": remail_client,
            "otpmail": otpgmail_client,
            "bamboommo": bamboommo_client,
        }
        for provider, module in providers.items():
            with self.subTest(provider=provider):
                events = []
                email = f"{provider}@example.invalid"

                def metadata(_email, *, _events=events):
                    _events.append("metadata")
                    return {"order": "synthetic-order"}

                def locale(*, _events=events, **kwargs):
                    _events.append("locale")
                    return {"account_locale": "en-us", "account_country": "US", "account_locale_source": "geoip"}

                def insert(*, _events=events, **kwargs):
                    _events.append("insert")
                    self.assertEqual(kwargs["extra"]["email_service"], {"existing": True, "order": "synthetic-order"})
                    self.assertEqual(kwargs["account_country"], "US")
                    return 42

                with patch.object(module, "get_account_context_metadata", side_effect=metadata), patch.object(
                    account_locale, "derive_account_locale", side_effect=locale,
                ), patch.object(_db, "insert_account", side_effect=insert), patch.object(
                    email_provider, "mark_email_consumed", side_effect=lambda _email, _events=events: _events.append("consume"),
                ), patch.object(account_archive, "_append_batch_archive", side_effect=lambda _events=events, **_kw: _events.append("archive")):
                    row_id = account_persistence.save_account_data(
                        email, _TOKEN, totp_secret=_SECRET, email_source=provider,
                        extra={"email_service": {"existing": True}}, auto_plan_check=False,
                    )
                self.assertEqual(row_id, 42)
                self.assertEqual(events, ["metadata", "locale", "insert", "consume", "archive"])

    def test_provider_metadata_is_prepared_before_consumption_and_export(self) -> None:
        from core import account_locale, gmail_123452026_client

        events = []
        retry = self._patch_flow(events=events)
        original_finish = _db.finish_twofa_setup
        original_finalize = _db.finalize_twofa_setup

        def locale(**kwargs):
            events.append("locale")
            return {"account_locale": "en-us", "account_country": "US", "account_locale_source": "geoip"}

        def context(email):
            events.append("cdk")
            return SimpleNamespace(cdk="synthetic-cdk")

        def finish(*args, **kwargs):
            events.append("finish")
            return original_finish(*args, **kwargs)

        def finalize(*args, **kwargs):
            events.append("finalize")
            return original_finalize(*args, **kwargs)

        with patch.object(retry, "resolve_email_source", return_value="gmail_123452026"), patch.object(
            account_locale, "derive_account_locale", side_effect=locale,
        ), patch.object(gmail_123452026_client, "get_account_context", side_effect=context), patch.object(
            _db, "finish_twofa_setup", side_effect=finish,
        ), patch.object(_db, "finalize_twofa_setup", side_effect=finalize), patch.object(
            _db, "_sync_account_exports_after_row_update",
        ):
            result = retry.run_twofa_retry(self._account())
        self.assertTrue(result["ok"])
        self.assertEqual(events, ["locale", "locale", "locale", "locale", "cdk", "finish", "consume", "archive", "finalize"])
        row = self._account()
        self.assertEqual(row["source_cdk"], "synthetic-cdk")
        self.assertEqual(row["account_locale"], "en-us")
        self.assertEqual(row["account_country"], "US")
        self.assertEqual(row["account_locale_source"], "geoip")
        self.assertEqual(row["user_id"], "user-id")
        self.assertEqual(row["plan_type"], "free")
        self.assertEqual(row["registration_password"], _PASSWORD)

    def test_stale_password_in_caller_is_rejected_before_proxy(self) -> None:
        retry = self._patch_flow()
        snapshot = self._account()
        snapshot["registration_password"] = "stale-password"
        result = retry.run_twofa_retry(snapshot)
        self.assertFalse(result["ok"])
        self.proxy.assert_not_called()
        self.setup.assert_not_called()
        self.assertNotIn("twofa_change_in_flight", self._account())
        self.assertEqual(self._account()["registration_password"], _PASSWORD)

    def test_identity_mismatch_never_enrolls(self) -> None:
        retry = self._patch_flow()
        self.login.return_value["user"]["email"] = "other@example.invalid"
        result = retry.run_twofa_retry(self._account(), max_attempts=1, browser_restart_attempts=1)
        self.assertFalse(result["ok"])
        self.setup.assert_not_called()
        self.assertNotIn("twofa_change_in_flight", self._account())


def _isolated_contract(method: str):
    def run(self):
        self._run_contract(method)
    run.__name__ = method
    return run


for _name in dir(_RetryContracts):
    if _name.startswith("test_"):
        setattr(TwofaRetryConcurrentRotationTests, _name, _isolated_contract(_name))


if __name__ == "__main__":
    if _IS_CHILD:
        _db, _app_state_db, _violations = sandbox.bootstrap(_TEST_FILE)
        suite = unittest.TestSuite([_RetryContracts(sys.argv[2])])
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        sys.exit(0 if result.wasSuccessful() else 1)
    unittest.main()

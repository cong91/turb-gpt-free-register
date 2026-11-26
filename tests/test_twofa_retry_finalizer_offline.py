"""Offline regressions for overlapping 2FA batch finalizers and retries."""
from __future__ import annotations

import http.client
import json
import os
import socket
import sqlite3
import ssl
import tempfile
import threading
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

HEADERS = {"Origin": "http://localhost", "X-Auth-Code": "test-auth"}
EMAILS = ("first@example.invalid", "second@example.invalid")
CREDENTIALS = "\n".join(f"{email}|dummy-password|DUMMYTOTP" for email in EMAILS)
TOKEN = "SYNTHETIC_ACCESS_TOKEN_MUST_NOT_LEAK"


def setUpModule():
    global _stack, _root, _db, _api, _routes, _app, _progress_lock, _rejected_db_paths, _network_attempts, _persistence_mock
    _stack = ExitStack()
    _root = Path(_stack.enter_context(tempfile.TemporaryDirectory())).resolve()
    sqlite_path = _root / "turb.sqlite3"
    env_path = _root / "empty.env"
    env_path.write_text("", encoding="utf-8")
    environment = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP") if key in os.environ}
    environment.update({"TURB_ENV_FILE": str(env_path), "USERPROFILE": str(_root), "HOME": str(_root)})
    _stack.enter_context(patch.dict(os.environ, environment, clear=True))
    _rejected_db_paths = []
    _network_attempts = []
    real_connect = sqlite3.connect

    def blocked_network(*_args, **_kwargs):
        _network_attempts.append(True)
        raise AssertionError("network blocked")

    def isolated_connect(database, *args, **kwargs):
        if Path(database).resolve() != sqlite_path:
            _rejected_db_paths.append(str(database))
            raise AssertionError("attempted to connect outside the temporary database")
        return real_connect(database, *args, **kwargs)

    _stack.enter_context(patch.object(sqlite3, "connect", side_effect=isolated_connect))
    with closing(sqlite3.connect(sqlite_path)):
        pass
    for owner, name in (
        (socket.socket, "connect"), (socket.socket, "connect_ex"), (socket.socket, "sendto"),
        (ssl.SSLSocket, "connect"), (ssl.SSLSocket, "connect_ex"),
        (socket, "create_connection"), (socket, "getaddrinfo"),
        (http.client.HTTPConnection, "connect"), (http.client.HTTPSConnection, "connect"),
    ):
        _stack.enter_context(patch.object(owner, name, side_effect=blocked_network))

    import requests
    from curl_cffi.requests import Session as CurlSession
    _stack.enter_context(patch.object(requests.Session, "request", side_effect=blocked_network))
    _stack.enter_context(patch.object(CurlSession, "request", side_effect=blocked_network))

    from core import app_state_db
    _stack.enter_context(patch.object(app_state_db, "APP_STATE_DB_PATH", sqlite_path))
    from core import db
    _db = db
    for name, value in {
        "_DATA_DIR": _root,
        "_LOG_DIR": _root / "logs",
        "_DEFAULT_SQLITE_PATH": sqlite_path,
        "_SQLITE_PATH": sqlite_path,
        "_ACCOUNTS_JSON": _root / "accounts.json",
        "_OUTLOOK_JSON": _root / "outlook.json",
        "_JOBS_JSON": _root / "jobs.json",
        "_SQLITE_READY": False,
        "_SQLITE_READY_PATH": None,
    }.items():
        _stack.enter_context(patch.object(db, name, value))

    from webui import twofa_change_api, twofa_change_progress
    from webui.app import create_app
    from webui.personal_info_progress import _progress_lock as progress_lock
    _api, _routes, _progress_lock = twofa_change_progress, twofa_change_api, progress_lock
    _persistence_mock = _stack.enter_context(patch.object(
        _api, "_persist_twofa_progress_batch", wraps=_api._persist_twofa_progress_batch,
    ))
    _app = create_app(auth_code="test-auth")


def tearDownModule():
    try:
        if _rejected_db_paths or _network_attempts:
            raise AssertionError("attempted network or database connection outside the temporary bootstrap")
    finally:
        _stack.close()


def _result(email, account_id, *, complete):
    return {
        "email": email,
        "account_id": account_id,
        "ok": True,
        "persisted": True,
        "access_token_saved": True,
        "access_token": TOKEN,
        "twofa_updated": True,
        "security_cleanup_required": True,
        "retryable": not complete,
        "security_cleanup": {
            "status": "complete" if complete else "failed",
            "passkeys_removed": complete,
            "logout_all_confirmed": complete,
            "removed_count": 1,
            "retryable": not complete,
            "error": None if complete else TOKEN,
            "token": TOKEN,
        },
    }


class TwofaRetryFinalizerOfflineTests(unittest.TestCase):
    def setUp(self):
        with _progress_lock:
            _api._twofa_progress.clear()
        _db.app_state_db.set_named_document("personal_info_change_batches", {})
        self.client = _app.test_client()
        self.ids = [
            _db.insert_account(
                email=email, access_token=TOKEN, registration_password="dummy-password",
                totp_secret="DUMMYTOTP", twofa_status="active",
            )
            for email in EMAILS
        ]
        with closing(sqlite3.connect(_root / "turb.sqlite3")) as connection, connection:
            for account_id in self.ids:
                row = connection.execute("SELECT payload FROM accounts WHERE id = ?", (account_id,)).fetchone()
                account = json.loads(row[0])
                account["twofa_security_cleanup"] = {
                    "status": "complete", "passkeys_removed": True, "logout_all_confirmed": True,
                    "removed_count": 1, "access_token_saved": True,
                }
                connection.execute("UPDATE accounts SET payload = ? WHERE id = ?", (json.dumps(account), account_id))
        self.partial = _result(EMAILS[0], self.ids[0], complete=False)
        self.retried = _result(EMAILS[0], self.ids[0], complete=True)
        self.other = _result(EMAILS[1], self.ids[1], complete=True)
        self.events = []
        self.threads = []
        self.errors = []
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.addCleanup(self._release_threads)

    def _event(self):
        event = threading.Event()
        self.events.append(event)
        return event

    def _spawn(self, target, *args):
        def guarded():
            try:
                target(*args)
            except Exception as exc:  # noqa: BLE001 - propagate thread failures to the test.
                self.errors.append(exc)
        thread = threading.Thread(target=guarded, daemon=True)
        self.threads.append(thread)
        thread.start()

    def _release_threads(self):
        for event in self.events:
            event.set()
        for thread in self.threads:
            thread.join(5)
        self.assertFalse(any(thread.is_alive() for thread in self.threads), "worker failed to stop")
        self.assertEqual(self.errors, [])
        with _progress_lock:
            _api._twofa_progress.clear()

    def _wait(self, event):
        self.assertTrue(event.wait(5), "worker did not reach synchronization point")

    def _start(self, worker):
        self.patches.enter_context(patch.object(_api, "run_twofa_change_batch", side_effect=worker))
        self.patches.enter_context(patch.object(
            _api, "_start_twofa_progress_batch",
            side_effect=lambda *args: self._spawn(_api._run_twofa_progress_batch, *args),
        ))
        response = self.client.post(
            "/api/accounts/change-twofa", json={"credentials": CREDENTIALS, "workers": 2}, headers=HEADERS,
        )
        self.assertEqual(response.status_code, 202, response.get_json())
        return response.get_json()["batch_id"]

    def _retry(self, batch_id, *, all_failed=False):
        route = "change-twofa-retry-failed" if all_failed else "change-twofa-retry"
        response = self.client.post(
            f"/api/accounts/{route}",
            json={"batch_id": batch_id, "index": 0, "credentials": CREDENTIALS}, headers=HEADERS,
        )
        self.assertEqual(response.status_code, 202, response.get_json())
        return response.get_json()

    def _snapshot(self, batch_id):
        response = self.client.get(f"/api/accounts/change-twofa-status?batch_id={batch_id}", headers=HEADERS)
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def _assert_final(self, batch_id):
        snapshot = self._snapshot(batch_id)
        self.assertEqual(snapshot["status"], "completed")
        self.assertEqual([row["status"] for row in snapshot["results"]], ["success", "success"])
        for row in snapshot["results"]:
            self.assertIs(row["persisted"], True)
            self.assertIs(row["access_token_saved"], True)
            self.assertIs(row["security_cleanup_required"], True)
            self.assertIs(row["security_cleanup"]["passkeys_removed"], True)
            self.assertIs(row["security_cleanup"]["logout_all_confirmed"], True)
        self.assertEqual((snapshot["succeeded"], snapshot["failed"], snapshot["exportable_count"]), (2, 0, 2))
        history = _db.get_personal_info_change_batch(batch_id)
        self.assertEqual([row["change_status"] for row in history["results"]], ["success", "success"])
        self.assertEqual([row["account_id"] for row in history["results"]], self.ids)
        self.assertEqual(history["exportable_count"], 2)
        response = self.client.post(
            "/api/accounts/personal-info/export", json={"batch_id": batch_id}, headers=HEADERS,
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        exported = response.get_data(as_text=True)
        for email in EMAILS:
            self.assertIn(email, exported)
        self.assertNotIn(TOKEN, json.dumps(snapshot))
        self.assertNotIn(TOKEN, json.dumps(history))
        self.assertNotIn(TOKEN, exported)
        self.assertEqual(_persistence_mock.call_args.args[0], batch_id)
        self.assertEqual(
            [result["change_status"] for result in _persistence_mock.call_args.args[1]], ["success", "success"],
        )
        self.assertNotIn(TOKEN, json.dumps(_persistence_mock.call_args.args[1]))

    def _assert_retry_race(self, all_failed):
        partial_ready, release_original = self._event(), self._event()

        def worker(items, *, progress_callback, **kwargs):
            if len(items) == 2:
                progress_callback(0, {"status": "failed", "result": self.partial})
                partial_ready.set()
                self._wait(release_original)
                progress_callback(0, {"status": "failed", "result": self.partial})
                progress_callback(1, {"status": "success", "result": self.other})
                return [self.partial, self.other]
            self.assertEqual(kwargs["cleanup_only_indexes"], {0})
            progress_callback(0, {"status": "success", "result": self.retried})
            return [self.retried]

        batch_id = self._start(worker)
        self._wait(partial_ready)
        if all_failed:
            self.patches.enter_context(patch.object(
                _api, "_start_twofa_retry_failed", side_effect=_api._run_twofa_retry_failed_batch,
            ))
        else:
            self.patches.enter_context(patch.object(
                _api, "_start_twofa_retry", side_effect=_api._run_twofa_retry,
            ))
        retried = self._retry(batch_id, all_failed=all_failed)
        self.assertEqual(retried["results"][0]["status"], "success")
        self.assertEqual(retried["status"], "running")
        release_original.set()
        self.threads[0].join(5)
        self._assert_final(batch_id)

    def test_original_finalizer_cannot_replace_a_completed_single_retry(self):
        self._assert_retry_race(False)

    def test_original_finalizer_cannot_replace_a_completed_retry_all(self):
        self._assert_retry_race(True)

    def test_retry_all_preserves_each_retried_worker_result(self):
        partial_ready, release_original = self._event(), self._event()
        other_partial = _result(EMAILS[1], self.ids[1], complete=False)

        def worker(items, *, progress_callback, **kwargs):
            if "cleanup_only_indexes" not in kwargs:
                progress_callback(0, {"status": "failed", "result": self.partial})
                progress_callback(1, {"status": "failed", "result": other_partial})
                partial_ready.set()
                self._wait(release_original)
                return [self.partial, other_partial]
            self.assertEqual(kwargs["cleanup_only_indexes"], {0, 1})
            self.assertEqual([item.email for item in items], list(EMAILS))
            progress_callback(0, {"status": "success", "result": self.retried})
            progress_callback(1, {"status": "success", "result": self.other})
            return [self.retried, self.other]

        batch_id = self._start(worker)
        self._wait(partial_ready)
        self.patches.enter_context(patch.object(
            _api, "_start_twofa_retry_failed", side_effect=_api._run_twofa_retry_failed_batch,
        ))
        snapshot = self._retry(batch_id, all_failed=True)
        self.assertEqual([row["status"] for row in snapshot["results"]], ["success", "success"])
        self.assertEqual(snapshot["status"], "running")
        release_original.set()
        self.threads[0].join(5)
        self._assert_final(batch_id)

    def test_missing_original_return_keeps_another_workers_callback_result(self):
        partial_ready, release_original = self._event(), self._event()

        def worker(items, *, progress_callback, **_kwargs):
            if len(items) == 2:
                progress_callback(0, {"status": "failed", "result": self.partial})
                partial_ready.set()
                self._wait(release_original)
                progress_callback(1, {"status": "success", "result": self.other})
                return []
            return [self.retried]

        batch_id = self._start(worker)
        self._wait(partial_ready)
        self.patches.enter_context(patch.object(
            _api, "_start_twofa_retry", side_effect=_api._run_twofa_retry,
        ))
        self._retry(batch_id)
        release_original.set()
        self.threads[0].join(5)
        self._assert_final(batch_id)

    def test_original_finalizer_waits_for_inflight_retry(self):
        partial_ready, release_original = self._event(), self._event()
        retry_ready, release_retry = self._event(), self._event()

        def worker(items, *, progress_callback, **_kwargs):
            if len(items) == 2:
                progress_callback(0, {"status": "failed", "result": self.partial})
                partial_ready.set()
                self._wait(release_original)
                progress_callback(1, {"status": "success", "result": self.other})
                return [self.partial, self.other]
            retry_ready.set()
            self._wait(release_retry)
            progress_callback(0, {"status": "success", "result": self.retried})
            return [self.retried]

        batch_id = self._start(worker)
        self._wait(partial_ready)
        self.patches.enter_context(patch.object(
            _api, "_start_twofa_retry", side_effect=lambda *args: self._spawn(_api._run_twofa_retry, *args),
        ))
        self._retry(batch_id)
        self._wait(retry_ready)
        release_original.set()
        self.threads[0].join(5)
        snapshot = self._snapshot(batch_id)
        self.assertEqual(snapshot["status"], "running")
        self.assertEqual([row["status"] for row in snapshot["results"]], ["running", "success"])
        self.assertIsNone(_db.get_personal_info_change_batch(batch_id))
        release_retry.set()
        self.threads[-1].join(5)
        self._assert_final(batch_id)

    def test_old_retry_callback_and_return_cannot_replace_new_retry(self):
        first_callback, release_first = self._event(), self._event()
        retry_calls = 0

        def worker(items, *, progress_callback, **_kwargs):
            nonlocal retry_calls
            if len(items) == 2:
                return [self.partial, self.other]
            retry_calls += 1
            if retry_calls == 1:
                progress_callback(0, {"status": "failed", "result": self.partial})
                first_callback.set()
                self._wait(release_first)
                progress_callback(0, {"status": "failed", "result": self.partial})
                return [self.partial]
            progress_callback(0, {"status": "success", "result": self.retried})
            return [self.retried]

        batch_id = self._start(worker)
        self.threads[0].join(5)
        self.patches.enter_context(patch.object(
            _api, "_start_twofa_retry", side_effect=lambda *args: self._spawn(_api._run_twofa_retry, *args),
        ))
        self._retry(batch_id)
        self._wait(first_callback)
        self._retry(batch_id)
        self.threads[-1].join(5)
        snapshot = self._snapshot(batch_id)
        self.assertEqual(snapshot["results"][0]["status"], "success")
        self.assertEqual(snapshot["status"], "running")
        self.assertEqual(_db.get_personal_info_change_batch(batch_id)["results"][0]["change_status"], "partial_failure")
        release_first.set()
        self.threads[1].join(5)
        self._assert_final(batch_id)

    def test_failed_retry_launch_preserves_original_partial_and_other_worker(self):
        partial_ready, release_original = self._event(), self._event()

        def worker(_items, *, progress_callback, **_kwargs):
            progress_callback(0, {"status": "failed", "result": self.partial})
            partial_ready.set()
            self._wait(release_original)
            return [self.partial, self.other]

        batch_id = self._start(worker)
        self._wait(partial_ready)
        self.patches.enter_context(patch.object(_api, "_start_twofa_retry", side_effect=RuntimeError("synthetic")))
        response = self.client.post(
            "/api/accounts/change-twofa-retry",
            json={"batch_id": batch_id, "index": 0, "credentials": CREDENTIALS}, headers=HEADERS,
        )
        self.assertEqual(response.status_code, 500)
        release_original.set()
        self.threads[0].join(5)
        snapshot = self._snapshot(batch_id)
        self.assertEqual(snapshot["status"], "completed")
        self.assertEqual([row["status"] for row in snapshot["results"]], ["partial_failure", "success"])
        history = _db.get_personal_info_change_batch(batch_id)
        self.assertEqual([row["change_status"] for row in history["results"]], ["partial_failure", "success"])
        self.assertEqual(history["exportable_count"], 1)
        self.assertNotIn(TOKEN, json.dumps(snapshot))
        self.assertNotIn(TOKEN, json.dumps(history))

    def test_crash_without_retries_persists_terminal_failures(self):
        def worker(_items, **_kwargs):
            raise RuntimeError("synthetic batch failure")

        batch_id = self._start(worker)
        self.threads[0].join(5)
        snapshot = self._snapshot(batch_id)
        self.assertEqual(snapshot["status"], "completed")
        self.assertEqual((snapshot["succeeded"], snapshot["failed"], snapshot["exportable_count"]), (0, 2, 0))
        self.assertEqual([row["status"] for row in snapshot["results"]], ["failed", "failed"])
        history = _db.get_personal_info_change_batch(batch_id)
        self.assertEqual([row["change_status"] for row in history["results"]], ["failed", "failed"])
        self.assertEqual(history["exportable_count"], 0)
        self.assertEqual(self.client.post(
            "/api/accounts/personal-info/export", json={"batch_id": batch_id}, headers=HEADERS,
        ).status_code, 400)

    def test_incomplete_success_is_never_persisted_as_success_or_exported(self):
        valid = _result(EMAILS[0], self.ids[0], complete=True)
        cases = [
            {"ok": True, "account_id": self.ids[0], "email": EMAILS[0]},
            {key: value for key, value in valid.items() if key != "security_cleanup_required"},
            {key: value for key, value in valid.items() if key != "security_cleanup"},
        ]
        for field in ("ok", "persisted", "access_token_saved", "security_cleanup_required"):
            cases.append({key: value for key, value in valid.items() if key != field})
            for value in (False, 1, "true", None):
                cases.append({**valid, field: value})
        for field in ("passkeys_removed", "logout_all_confirmed", "status"):
            cases.append({**valid, "security_cleanup": {
                key: value for key, value in valid["security_cleanup"].items() if key != field
            }})
        for field in ("passkeys_removed", "logout_all_confirmed"):
            for value in (False, 1, "true", None):
                cases.append({**valid, "security_cleanup": {**valid["security_cleanup"], field: value}})
        for status in ("failed", "uncertain", "COMPLETE", None):
            cases.append({**valid, "security_cleanup": {**valid["security_cleanup"], "status": status}})

        for index, result in enumerate(cases):
            with self.subTest(case=index):
                _db.app_state_db.set_named_document("personal_info_change_batches", {})
                with patch.object(_api, "run_twofa_change_batch", return_value=[result]), patch.object(
                    _api, "_start_twofa_progress_batch", side_effect=_api._run_twofa_progress_batch,
                ):
                    response = self.client.post(
                        "/api/accounts/change-twofa",
                        json={"credentials": CREDENTIALS.splitlines()[0]}, headers=HEADERS,
                    )
                self.assertEqual(response.status_code, 202)
                snapshot = response.get_json()
                batch_id = snapshot["batch_id"]
                self.assertEqual((snapshot["succeeded"], snapshot["failed"], snapshot["exportable_count"]), (0, 1, 0))
                self.assertNotEqual(snapshot["results"][0]["status"], "success")
                history = _db.get_personal_info_change_batch(batch_id)
                self.assertNotEqual(history["results"][0]["change_status"], "success")
                self.assertEqual(history["exportable_count"], 0)
                self.assertEqual(_db.get_personal_info_change_export_rows(batch_id), [])
                self.assertEqual(self.client.post(
                    "/api/accounts/personal-info/export", json={"batch_id": batch_id}, headers=HEADERS,
                ).status_code, 400)

    def test_original_worker_crash_does_not_erase_an_inflight_retry(self):
        partial_ready, release_original = self._event(), self._event()
        retry_ready, release_retry = self._event(), self._event()

        def worker(items, *, progress_callback, **_kwargs):
            if len(items) == 2:
                progress_callback(0, {"status": "failed", "result": self.partial})
                progress_callback(1, {"status": "success", "result": self.other})
                partial_ready.set()
                self._wait(release_original)
                raise RuntimeError("synthetic batch failure")
            retry_ready.set()
            self._wait(release_retry)
            return [self.retried]

        batch_id = self._start(worker)
        self._wait(partial_ready)
        self.patches.enter_context(patch.object(
            _api, "_start_twofa_retry", side_effect=lambda *args: self._spawn(_api._run_twofa_retry, *args),
        ))
        self._retry(batch_id)
        self._wait(retry_ready)
        release_original.set()
        self.threads[0].join(5)
        snapshot = self._snapshot(batch_id)
        self.assertEqual(snapshot["status"], "running")
        self.assertEqual([row["status"] for row in snapshot["results"]], ["running", "success"])
        self.assertIsNone(_db.get_personal_info_change_batch(batch_id))
        release_retry.set()
        self.threads[-1].join(5)
        self._assert_final(batch_id)

    def test_inflight_retry_callback_cannot_persist_until_its_worker_returns(self):
        callback_ready, release_retry = self._event(), self._event()

        def worker(items, *, progress_callback, **_kwargs):
            if len(items) == 2:
                return [self.partial, self.other]
            progress_callback(0, {"status": "success", "result": self.retried})
            callback_ready.set()
            self._wait(release_retry)
            return [self.retried]

        batch_id = self._start(worker)
        self.threads[0].join(5)
        self.patches.enter_context(patch.object(
            _api, "_start_twofa_retry", side_effect=lambda *args: self._spawn(_api._run_twofa_retry, *args),
        ))
        self._retry(batch_id)
        self._wait(callback_ready)
        snapshot = self._snapshot(batch_id)
        self.assertEqual(snapshot["status"], "running")
        self.assertEqual(snapshot["results"][0]["status"], "success")
        history = _db.get_personal_info_change_batch(batch_id)
        self.assertEqual(history["results"][0]["change_status"], "partial_failure")
        export = self.client.post(
            "/api/accounts/personal-info/export", json={"batch_id": batch_id}, headers=HEADERS,
        )
        self.assertEqual(export.status_code, 409)
        release_retry.set()
        self.threads[-1].join(5)
        self._assert_final(batch_id)

    def test_invalid_or_missing_original_results_do_not_erase_retry(self):
        for original_results in ([None, self.other], []):
            with self.subTest(original_results=len(original_results)):
                partial_ready, release_original = self._event(), self._event()

                def worker(
                    items, *, progress_callback, ready=partial_ready,
                    release=release_original, results=original_results, **_kwargs,
                ):
                    if len(items) == 2:
                        progress_callback(0, {"status": "failed", "result": self.partial})
                        ready.set()
                        self._wait(release)
                        return results
                    return [self.retried]

                batch_id = self._start(worker)
                self._wait(partial_ready)
                self.patches.enter_context(patch.object(
                    _api, "_start_twofa_retry", side_effect=_api._run_twofa_retry,
                ))
                self._retry(batch_id)
                release_original.set()
                self.threads[-1].join(5)
                snapshot = self._snapshot(batch_id)
                self.assertEqual(snapshot["results"][0]["status"], "success")
                self.assertEqual(snapshot["results"][1]["status"], "success" if original_results else "failed")
                self.assertEqual(_db.get_personal_info_change_batch(batch_id)["results"][0]["change_status"], "success")
                self.patches.close()

    def test_retry_waits_for_older_history_write_and_then_replaces_it(self):
        save_entered, release_save, retry_entered = self._event(), self._event(), self._event()
        release_original = self._event()
        real_save = _db.save_personal_info_change_batch
        real_parse = _routes.parse_twofa_change_inputs
        saved = []

        def slow_save(batch_id, mode, results):
            if not saved:
                saved.append("entered")
                save_entered.set()
                self._wait(release_save)
            return real_save(batch_id, mode, results)

        def parse(credentials):
            retry_entered.set()
            return real_parse(credentials)

        def worker(items, **_kwargs):
            if len(items) == 2:
                self._wait(release_original)
                return [self.partial, self.other]
            return [self.retried]

        self.patches.enter_context(patch.object(_db, "save_personal_info_change_batch", side_effect=slow_save))
        batch_id = self._start(worker)
        release_original.set()
        self._wait(save_entered)
        self.patches.enter_context(patch.object(_routes, "parse_twofa_change_inputs", side_effect=parse))
        self.patches.enter_context(patch.object(
            _api, "_start_twofa_retry", side_effect=_api._run_twofa_retry,
        ))
        responses = []

        def request_retry():
            client = _app.test_client()
            responses.append(client.post(
                "/api/accounts/change-twofa-retry",
                json={"batch_id": batch_id, "index": 0, "credentials": CREDENTIALS}, headers=HEADERS,
            ))

        self._spawn(request_retry)
        self._wait(retry_entered)
        release_save.set()
        self.threads[-1].join(5)
        self.threads[0].join(5)
        self.assertEqual(responses[0].status_code, 202)
        self._assert_final(batch_id)

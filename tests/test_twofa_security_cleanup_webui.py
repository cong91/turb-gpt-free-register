"""HTTP and retry safety tests for 2FA cleanup."""
from __future__ import annotations

import copy
import json
import socket
import unittest
from concurrent.futures import Future
from unittest.mock import patch

from core import browser_twofa_change
from webui import twofa_change_progress
from webui.app import create_app
from webui.personal_info_progress import _progress_lock

CREDENTIALS = "user@example.com|password|OLDSECRET"
HEADERS = {"Origin": "http://localhost", "X-Auth-Code": "test-auth"}


def _cleanup(status="complete", *, retryable=False, passkeys=True, logout=True):
    return {
        "status": status,
        "passkeys_removed": passkeys,
        "logout_all_confirmed": logout,
        "removed_count": 2,
        "error": None if status == "complete" else "cleanup failed",
        "retryable": retryable,
    }


def _result(email="user@example.com", *, status="complete", retryable=False):
    return {
        "email": email,
        "account_id": 7 if email == "user@example.com" else 8,
        "ok": True,
        "persisted": True,
        "access_token_saved": True,
        "twofa_updated": True,
        "security_cleanup_required": True,
        "security_cleanup": _cleanup(
            status, retryable=retryable, passkeys=status == "complete", logout=status == "complete"
        ),
        "retryable": retryable,
    }


class TwofaSecurityCleanupApiTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app(auth_code="test-auth").test_client()
        thread_patch = patch("webui.twofa_change_progress.threading.Thread")
        thread = thread_patch.start()
        self.addCleanup(thread_patch.stop)

        def immediate_thread(*, target, args, **_kwargs):
            class ImmediateThread:
                def start(self):
                    target(*args)
            return ImmediateThread()

        thread.side_effect = immediate_thread
        self.thread = thread
        worker_patch = patch("webui.twofa_change_progress.run_twofa_change_batch")
        save_patch = patch("webui.twofa_change_progress.db.save_personal_info_change_batch")
        self.worker = worker_patch.start()
        self.save = save_patch.start()
        self.addCleanup(worker_patch.stop)
        self.addCleanup(save_patch.stop)

        def save_batch(batch_id, mode, results):
            return {
                "batch_id": batch_id,
                "exportable_count": sum(
                    result.get("change_status") == "success"
                    and type(result.get("account_id")) is int
                    and result.get("account_id") == (7 if result.get("email") == "user@example.com" else 8)
                    for result in results
                ),
            }

        self.save.side_effect = save_batch
        self.addCleanup(self._clear_progress)

    @staticmethod
    def _clear_progress():
        with _progress_lock:
            twofa_change_progress._twofa_progress.clear()

    def _start(self, credentials=CREDENTIALS):
        return self.client.post(
            "/api/accounts/change-twofa", json={"credentials": credentials}, headers=HEADERS,
        )

    def _retry(self, batch_id, index=0, credentials=CREDENTIALS):
        return self.client.post(
            "/api/accounts/change-twofa-retry",
            json={"batch_id": batch_id, "index": index, "credentials": credentials}, headers=HEADERS,
        )

    def _retry_all(self, batch_id, credentials=CREDENTIALS):
        return self.client.post(
            "/api/accounts/change-twofa-retry-failed",
            json={"batch_id": batch_id, "credentials": credentials}, headers=HEADERS,
        )

    def test_callback_claimed_success_cannot_make_incomplete_cleanup_exportable(self):
        snapshots = []
        result = _result(status="failed", retryable=True)
        result["security_cleanup"]["error"] = "SECRET_CLEANUP"

        def run(items, *, progress_callback, **_kwargs):
            progress_callback(0, {"status": "success", "detail": "SECRET_DETAIL"})
            batch_id = next(iter(twofa_change_progress._twofa_progress))
            snapshots.append(twofa_change_progress._twofa_progress_snapshot(batch_id))
            progress_callback(0, {"status": "success", "detail": "SECRET_DETAIL", "result": result})
            snapshots.append(twofa_change_progress._twofa_progress_snapshot(batch_id))
            return [result]

        self.worker.side_effect = run
        response = self._start()
        payload = response.get_json()
        self.assertEqual(response.status_code, 202, payload)
        self.assertNotEqual(snapshots[0]["results"][0]["status"], "success")
        self.assertEqual(snapshots[1]["results"][0]["status"], "partial_failure")
        self.assertEqual(payload["results"][0]["status"], "partial_failure")
        self.assertEqual((payload["succeeded"], payload["failed"], payload["exportable_count"]), (0, 1, 0))
        self.assertEqual(payload["results"][0]["security_cleanup"]["status"], "failed")
        self.assertTrue(payload["results"][0]["retryable"])
        self.assertNotIn("SECRET_", json.dumps(payload))
        persisted = self.save.call_args.args[2][0]
        self.assertEqual(persisted["change_status"], "partial_failure")
        self.assertEqual(persisted["security_cleanup"]["status"], "failed")
        self.assertNotIn("SECRET_", json.dumps(persisted))

    def test_exportable_count_is_capped_when_persistence_reports_too_many(self):
        self.save.side_effect = None
        self.save.return_value = {"batch_id": "batch", "exportable_count": 8}
        self.worker.return_value = [_result(status="failed", retryable=True)]
        payload = self._start().get_json()
        self.assertEqual((payload["succeeded"], payload["failed"], payload["exportable_count"]), (0, 1, 0))
        self.assertEqual(self.save.call_args.args[2][0]["change_status"], "partial_failure")

    def test_absent_worker_result_is_failed_even_after_success_callback(self):
        def run(items, *, progress_callback, **_kwargs):
            progress_callback(0, {"status": "success"})
            return []

        self.worker.side_effect = run
        payload = self._start().get_json()
        self.assertEqual(payload["status"], "completed")
        self.assertEqual((payload["succeeded"], payload["failed"], payload["exportable_count"]), (0, 1, 0))
        self.assertEqual(payload["results"][0]["status"], "failed")
        self.assertEqual(self.save.call_args.args[2][0]["change_status"], "failed")

    def test_late_status_only_success_does_not_erase_partial_result(self):
        result = _result(status="failed", retryable=True)

        def run(items, *, progress_callback, **_kwargs):
            progress_callback(0, {"status": "failed", "result": result})
            progress_callback(0, {"status": "success", "detail": "SECRET_LATE"})
            batch_id = next(iter(twofa_change_progress._twofa_progress))
            snapshot = twofa_change_progress._twofa_progress_snapshot(batch_id)
            self.assertEqual(snapshot["results"][0]["status"], "partial_failure")
            self.assertNotIn("SECRET_LATE", json.dumps(snapshot))
            return [result]

        self.worker.side_effect = run
        payload = self._start().get_json()
        self.assertEqual((payload["succeeded"], payload["failed"]), (0, 1))

    def test_cleanup_summary_without_required_marker_blocks_retry(self):
        result = _result(status="failed", retryable=True)
        result.pop("security_cleanup_required")
        self.worker.return_value = [result]
        payload = self._start().get_json()
        self.assertEqual(payload["results"][0]["status"], "partial_failure")
        self.assertFalse(payload["results"][0]["retryable"])
        self.assertEqual(self._retry(payload["batch_id"]).status_code, 409)

    def test_uncertain_cleanup_blocks_single_and_batch_retry(self):
        result = _result(status="uncertain", retryable=True)
        self.worker.return_value = [result]
        payload = self._start().get_json()
        self.assertEqual(payload["results"][0]["status"], "partial_failure")
        self.assertIs(payload["results"][0]["retryable"], False)
        self.assertEqual(self._retry(payload["batch_id"]).status_code, 409)
        self.assertEqual(self._retry_all(payload["batch_id"]).status_code, 409)
        self.worker.assert_called_once()

    def test_malformed_cleanup_retry_flags_block_single_and_batch_retry(self):
        for field in ("result", "cleanup"):
            for value in (None, 0, 1, "true", [], {}):
                with self.subTest(field=field, value=value):
                    result = _result(status="failed", retryable=True)
                    target = result if field == "result" else result["security_cleanup"]
                    target["retryable"] = value
                    self.worker.return_value = [result]
                    initial = self._start().get_json()
                    self.assertIs(initial["results"][0]["retryable"], False)
                    self.assertEqual(self._retry(initial["batch_id"]).status_code, 409)
                    self.assertEqual(self._retry_all(initial["batch_id"]).status_code, 409)

    def test_cleanup_only_retry_uses_worker_and_persists_complete_result(self):
        previous = _result(status="failed", retryable=True)
        previous["codex"] = {"status": "success", "ok": True, "credential_saved": True}
        previous["plan_check"] = {
            "accepted": True, "ok": True, "current_plan_type": "free", "plus_trial_eligible": True,
        }
        retried = _result()
        self.worker.side_effect = [[previous], [retried]]
        initial = self._start().get_json()
        retry = self._retry(initial["batch_id"])
        payload = retry.get_json()
        self.assertEqual(retry.status_code, 202, payload)
        self.assertEqual(payload["results"][0]["status"], "success")
        for field in ("persisted", "access_token_saved", "security_cleanup_required"):
            self.assertIs(payload["results"][0][field], True)
        self.assertEqual(payload["results"][0]["security_cleanup"]["status"], "complete")
        self.assertEqual(payload["results"][0]["codex"], {
            "status": "success", "ok": True, "credential_saved": True,
        })
        self.assertEqual((payload["succeeded"], payload["failed"], payload["exportable_count"]), (1, 0, 1))
        self.assertEqual(self.worker.call_count, 2)
        self.assertEqual(self.worker.call_args.args[0][0].email, "user@example.com")
        self.assertEqual(self.worker.call_args.kwargs["cleanup_only_indexes"], {0})
        persisted = self.save.call_args.args[2][0]
        self.assertEqual(persisted["codex"], payload["results"][0]["codex"])
        self.assertEqual(payload["results"][0]["plan_check"], initial["results"][0]["plan_check"])
        self.assertEqual(persisted["plan_check"], initial["results"][0]["plan_check"])
        self.assertNotIn("OLDSECRET", json.dumps(payload))

    def test_initial_result_with_mismatched_account_id_cannot_export(self):
        previous = _result()
        previous["account_id"] = 999
        previous["email"] = "user@example.com"
        self.worker.return_value = [previous]
        payload = self._start().get_json()
        self.assertEqual(payload["results"][0]["account_id"], 999)
        self.assertEqual(payload["exportable_count"], 0)
        self.assertEqual(self.save.call_args.args[2][0]["change_status"], "success")

    def test_retry_with_missing_or_mismatched_identity_fails_closed(self):
        for changes in (
            {"account_id": 8},
            {"account_id": None},
            {"account_id": True},
            {"email": "other@example.com"},
            {"email": None},
        ):
            with self.subTest(changes=changes):
                previous = _result(status="failed", retryable=True)
                previous["codex"] = {"status": "success", "ok": True, "credential_saved": True}
                retried = dict(_result(), **changes)
                self.worker.side_effect = [[previous], [retried]]
                initial = self._start().get_json()
                retry = self._retry(initial["batch_id"])
                self.assertEqual(retry.status_code, 202, retry.get_json())
                row = retry.get_json()["results"][0]
                self.assertEqual(row["account_id"], previous["account_id"])
                self.assertEqual(row["status"], "partial_failure")
                self.assertEqual(row["security_cleanup"]["status"], "uncertain")
                self.assertFalse(row["retryable"])
                self.assertEqual(row["codex"], initial["results"][0]["codex"])
                self.assertEqual(self.save.call_args.args[2][0]["change_status"], "partial_failure")

    def test_busy_cleanup_only_retry_preserves_result_and_allows_another_retry(self):
        self.worker.return_value = [_result(status="failed", retryable=True)]
        initial = self._start().get_json()
        previous = copy.deepcopy(self.save.call_args.args[2][0])
        busy = {
            "ok": False, "persisted": False, "email": "user@example.com",
            "busy": True, "retryable": True, "error": "SECRET_BUSY",
        }
        snapshots = []

        def run(_items, *, progress_callback, **_kwargs):
            progress_callback(0, {"status": "failed", "result": busy})
            snapshots.append(twofa_change_progress._twofa_progress_snapshot(initial["batch_id"]))
            return [busy]

        self.worker.side_effect = run
        retry = self._retry(initial["batch_id"])
        payload = retry.get_json()
        self.assertEqual(retry.status_code, 202, payload)
        self.assertEqual(snapshots[0]["results"][0], initial["results"][0])
        self.assertEqual(payload["results"][0], initial["results"][0])
        self.assertEqual((payload["succeeded"], payload["failed"], payload["exportable_count"]), (0, 1, 0))
        self.assertEqual(self.save.call_args.args[2], [previous])
        self.assertNotIn("SECRET_BUSY", json.dumps(payload))

        self.worker.side_effect = None
        self.worker.return_value = [_result()]
        retried = self._retry(initial["batch_id"])
        self.assertEqual(retried.status_code, 202)
        self.assertEqual(retried.get_json()["results"][0]["status"], "success")
        self.assertEqual(self.worker.call_args.kwargs["cleanup_only_indexes"], {0})

    def test_busy_then_completed_cleanup_never_rotates_on_single_retry(self):
        self.worker.return_value = [_result(status="failed", retryable=True)]
        initial = self._start().get_json()
        self.worker.side_effect = None
        self.worker.side_effect = browser_twofa_change.run_twofa_change_batch
        account = {
            "id": 7, "email": "user@example.com", "twofa_status": "active", "totp_secret": "NEWTOTP",
            "access_token": "test-access-token",
            "twofa_security_cleanup": {
                "status": "passkeys_removed", "passkeys_removed": True,
                "logout_all_confirmed": False, "removed_count": 2, "access_token_saved": True,
            },
        }

        class ImmediateExecutor:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def submit(self, fn, *args, **kwargs):
                future = Future()
                future.set_result(fn(*args, **kwargs))
                return future

        with (
            patch.object(browser_twofa_change, "ThreadPoolExecutor", ImmediateExecutor),
            patch.object(browser_twofa_change, "prepare_rotating_proxy_lanes") as prepare,
            patch.object(browser_twofa_change.db, "get_account_by_email", return_value=account) as get_account,
            patch.object(browser_twofa_change, "open_browser_profile") as open_profile,
            patch.object(browser_twofa_change, "change_twofa_in_browser") as rotate,
            patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network")) as network,
        ):
            with browser_twofa_change._TWOFA_CHANGE_LOCKS_GUARD:
                browser_twofa_change._TWOFA_CHANGE_ACTIVE.add("user@example.com")
            try:
                busy = self._retry(initial["batch_id"])
            finally:
                with browser_twofa_change._TWOFA_CHANGE_LOCKS_GUARD:
                    browser_twofa_change._TWOFA_CHANGE_ACTIVE.discard("user@example.com")
            self.assertEqual(busy.status_code, 202, busy.get_json())
            self.assertEqual(busy.get_json()["results"][0], initial["results"][0])
            get_account.assert_not_called()

            # Simulate the competing worker committing completion between retries.
            account["twofa_security_cleanup"].update({
                "status": "complete", "passkeys_removed": True, "logout_all_confirmed": True,
            })
            completed = self._retry(initial["batch_id"])
            self.assertEqual(completed.status_code, 202, completed.get_json())
            self.assertEqual(completed.get_json()["results"][0]["status"], "success")
            self.assertEqual(completed.get_json()["results"][0]["security_cleanup"]["status"], "complete")
            self.assertEqual(self.save.call_args.args[2][0]["security_cleanup"]["status"], "complete")
            self.assertEqual(self.worker.call_args.kwargs["cleanup_only_indexes"], {0})
            self.assertEqual(prepare.call_count, 2)
            get_account.assert_called_once_with("user@example.com")
            open_profile.assert_not_called()
            rotate.assert_not_called()
            network.assert_not_called()

    def test_retry_all_busy_result_preserves_only_its_retryable_row(self):
        credentials = f"{CREDENTIALS}\nsecond@example.com|password|OLDSECRET\nthird@example.com|password|OLDSECRET"
        self.worker.return_value = [
            _result(),
            _result("second@example.com", status="failed", retryable=True),
            _result("third@example.com", status="failed", retryable=True),
        ]
        initial = self._start(credentials).get_json()
        previous = copy.deepcopy(self.save.call_args.args[2][1])
        busy = {
            "ok": False, "persisted": False, "email": "second@example.com",
            "busy": True, "retryable": True, "error": "SECRET_BUSY",
        }
        unknown = {"ok": False, "persisted": False, "email": "third@example.com", "error": "SECRET_FAILURE"}
        snapshots = []

        def run(items, *, progress_callback, **_kwargs):
            self.assertEqual([item.email for item in items], ["second@example.com", "third@example.com"])
            progress_callback(0, {"status": "failed", "result": busy})
            progress_callback(1, {"status": "failed", "result": unknown})
            snapshots.append(twofa_change_progress._twofa_progress_snapshot(initial["batch_id"]))
            return [busy, unknown]

        self.worker.side_effect = run
        retry = self._retry_all(initial["batch_id"], credentials)
        payload = retry.get_json()
        self.assertEqual(retry.status_code, 202, payload)
        self.assertEqual(snapshots[0]["results"][1], initial["results"][1])
        self.assertEqual(payload["results"][1], initial["results"][1])
        self.assertEqual(payload["results"][2]["security_cleanup"]["status"], "uncertain")
        self.assertIs(payload["results"][2]["retryable"], False)
        self.assertEqual((payload["succeeded"], payload["failed"], payload["exportable_count"]), (1, 2, 1))
        persisted = self.save.call_args.args[2]
        self.assertEqual(persisted[1], previous)
        self.assertEqual(persisted[2]["security_cleanup"]["status"], "uncertain")
        self.assertNotIn("SECRET_", json.dumps(payload))

        self.worker.side_effect = None
        self.worker.return_value = [_result("second@example.com")]
        retried = self._retry_all(initial["batch_id"], credentials)
        self.assertEqual(retried.status_code, 202)
        self.assertEqual([item.email for item in self.worker.call_args.args[0]], ["second@example.com"])
        self.assertEqual([row["status"] for row in retried.get_json()["results"]], ["success", "success", "partial_failure"])
        self.assertEqual(self.worker.call_args.kwargs["cleanup_only_indexes"], {0})

    def test_retry_all_maps_cleanup_intent_to_selected_item_positions(self):
        credentials = "\n".join(
            f"{email}|password|OLDSECRET" for email in (
                "first@example.com", "second@example.com", "third@example.com",
                "fourth@example.com", "fifth@example.com",
            )
        )
        self.worker.side_effect = [
            [
                _result("first@example.com"),
                {"ok": False, "persisted": False, "email": "second@example.com", "error": "login failed"},
                _result("third@example.com", status="failed", retryable=True),
                _result("fourth@example.com", status="uncertain", retryable=True),
                _result("fifth@example.com", status="failed", retryable=True),
            ],
            [
                {**_result("second@example.com"), "account_id": 8},
                _result("third@example.com"),
                _result("fifth@example.com"),
            ],
        ]
        initial = self._start(credentials).get_json()
        retry = self._retry_all(initial["batch_id"], credentials)
        self.assertEqual(retry.status_code, 202, retry.get_json())
        self.assertEqual(
            [item.email for item in self.worker.call_args.args[0]],
            ["second@example.com", "third@example.com", "fifth@example.com"],
        )
        self.assertEqual(self.worker.call_args.kwargs["cleanup_only_indexes"], {1, 2})
        self.assertEqual(
            [row["status"] for row in retry.get_json()["results"]],
            ["success", "success", "success", "partial_failure", "success"],
        )

    def test_non_cleanup_single_retry_has_no_cleanup_intent(self):
        self.worker.side_effect = [
            [{
                "ok": False, "persisted": False, "email": "user@example.com", "error": "login failed",
                "codex": {"status": "skipped", "ok": False},
            }],
            [_result()],
        ]
        initial = self._start().get_json()
        retry = self._retry(initial["batch_id"])
        self.assertEqual(retry.status_code, 202, retry.get_json())
        self.assertFalse(self.worker.call_args.kwargs.get("cleanup_only_indexes"))
        self.assertEqual(retry.get_json()["results"][0]["status"], "success")
        self.assertNotIn("codex", retry.get_json()["results"][0])

    def test_pre_rotation_retry_flags_reject_nonbooleans_and_preserve_missing_semantics(self):
        for value, allowed in ((None, False), (0, False), (1, False), ("true", False),
                               ("false", False), ([], False), ({}, False), (False, False), (True, True)):
            with self.subTest(value=value):
                failure = {
                    "ok": False, "persisted": False, "email": "user@example.com",
                    "error": "login failed", "retryable": value,
                }
                self.worker.side_effect = [[failure], [_result()]]
                initial = self._start().get_json()
                row = initial["results"][0]
                self.assertNotIn("security_cleanup_required", row)
                self.assertNotIn("security_cleanup", row)
                self.assertIs(row["retryable"], allowed)
                retry = self._retry(initial["batch_id"])
                self.assertEqual(retry.status_code, 202 if allowed else 409)
                if allowed:
                    self.assertFalse(self.worker.call_args.kwargs["cleanup_only_indexes"])
                else:
                    self.assertEqual(self._retry_all(initial["batch_id"]).status_code, 409)

        failure = {"ok": False, "persisted": False, "email": "user@example.com", "error": "login failed"}
        self.worker.side_effect = [[failure], [_result()]]
        initial = self._start().get_json()
        self.assertNotIn("retryable", initial["results"][0])
        self.assertEqual(self._retry_all(initial["batch_id"]).status_code, 202)
        self.assertFalse(self.worker.call_args.kwargs["cleanup_only_indexes"])

    def test_retry_all_skips_nonboolean_flags_and_retries_legacy_rows(self):
        credentials = f"{CREDENTIALS}\nsecond@example.com|password|OLDSECRET"
        self.worker.side_effect = [
            [
                {"ok": False, "email": "user@example.com", "retryable": None},
                {"ok": False, "email": "second@example.com"},
            ],
            [_result("second@example.com")],
        ]
        initial = self._start(credentials).get_json()
        self.assertIs(initial["results"][0]["retryable"], False)
        self.assertNotIn("retryable", initial["results"][1])
        retry = self._retry_all(initial["batch_id"], credentials)
        self.assertEqual(retry.status_code, 202, retry.get_json())
        self.assertEqual([item.email for item in self.worker.call_args.args[0]], ["second@example.com"])
        self.assertEqual(self.worker.call_args.kwargs["cleanup_only_indexes"], set())
        self.assertEqual([row["status"] for row in retry.get_json()["results"]], ["failed", "success"])

    def test_retry_all_selects_only_explicitly_safe_cleanup_rows(self):
        credentials = f"{CREDENTIALS}\nsecond@example.com|password|OLDSECRET"
        self.worker.side_effect = [
            [_result(status="uncertain", retryable=True), _result("second@example.com", status="failed", retryable=True)],
            [_result("second@example.com")],
        ]
        initial = self._start(credentials).get_json()
        retry = self._retry_all(initial["batch_id"], credentials)
        payload = retry.get_json()
        self.assertEqual(retry.status_code, 202, payload)
        self.assertEqual([item.email for item in self.worker.call_args.args[0]], ["second@example.com"])
        self.assertEqual([row["status"] for row in payload["results"]], ["partial_failure", "success"])
        self.assertEqual((payload["succeeded"], payload["failed"], payload["exportable_count"]), (1, 1, 1))

    def test_only_literal_retryable_busy_results_preserve_cleanup(self):
        cases = (
            {"busy": False, "retryable": True},
            {"busy": True, "retryable": False},
            {"busy": 1, "retryable": True},
            {"busy": True, "retryable": 1},
            {"busy": True},
            {"retryable": True},
            {"busy": True, "retryable": True, "ok": True},
            {"busy": True, "retryable": True, "persisted": True},
            {"busy": True, "retryable": True, "remote_disabled": True},
            {"busy": True, "retryable": True, "twofa_updated": True},
            {"busy": True, "retryable": True, "security_cleanup": {"status": "uncertain"}},
        )
        for flags in cases:
            with self.subTest(flags=flags):
                self.worker.side_effect = [
                    [_result(status="failed", retryable=True)],
                    [{"ok": False, "persisted": False, "email": "user@example.com", **flags}],
                ]
                initial = self._start().get_json()
                response = self._retry(initial["batch_id"])
                self.assertEqual(response.status_code, 202)
                row = response.get_json()["results"][0]
                self.assertEqual(row["security_cleanup"]["status"], "uncertain")
                self.assertIs(row["retryable"], False)
                self.assertEqual(self.save.call_args.args[2][0]["security_cleanup"]["status"], "uncertain")
                self.assertEqual(self._retry(initial["batch_id"]).status_code, 409)

    def test_busy_cannot_restore_a_nonretryable_cleanup_result(self):
        self.worker.return_value = [_result(status="uncertain", retryable=True)]
        initial = self._start().get_json()
        twofa_change_progress._apply_twofa_progress(initial["batch_id"], 0, {
            "status": "failed",
            "result": {"ok": False, "persisted": False, "busy": True, "retryable": True},
        })
        row = twofa_change_progress._twofa_progress_snapshot(initial["batch_id"])["results"][0]
        self.assertEqual(row["security_cleanup"]["status"], "uncertain")
        self.assertIs(row["retryable"], False)
        self.assertEqual(self._retry(initial["batch_id"]).status_code, 409)

    def test_failed_retry_keeps_partial_outcome_and_cleanup_safety_state(self):
        self.worker.side_effect = [[_result(status="failed", retryable=True)], RuntimeError("synthetic worker exception")]
        initial = self._start().get_json()
        retry = self._retry(initial["batch_id"])
        row = retry.get_json()["results"][0]
        self.assertEqual(row["status"], "partial_failure")
        self.assertEqual(row["security_cleanup"]["status"], "uncertain")
        self.assertFalse(row["retryable"])
        self.assertEqual(self.save.call_args.args[2][0]["change_status"], "partial_failure")
        self.assertNotIn("SECRET_EXCEPTION", json.dumps(retry.get_json()))

    def test_retry_all_crash_preserves_partial_result_and_blocks_further_retries(self):
        self.worker.side_effect = [[_result(status="failed", retryable=True)], RuntimeError("synthetic worker exception")]
        initial = self._start().get_json()
        retry = self._retry_all(initial["batch_id"])
        row = retry.get_json()["results"][0]
        self.assertEqual(row["status"], "partial_failure")
        self.assertEqual(row["security_cleanup"]["status"], "uncertain")
        self.assertFalse(row["retryable"])
        self.assertEqual(self._retry(initial["batch_id"]).status_code, 409)
        self.assertNotIn("SECRET_EXCEPTION", json.dumps(retry.get_json()))

    def test_cross_origin_and_missing_auth_cannot_start_or_retry_workers(self):
        for route, data in (
            ("change-twofa", {"credentials": CREDENTIALS}),
            ("change-twofa-retry", {"batch_id": "batch", "index": 0, "credentials": CREDENTIALS}),
            ("change-twofa-retry-failed", {"batch_id": "batch", "credentials": CREDENTIALS}),
        ):
            with self.subTest(route=route):
                response = self.client.post(
                    f"/api/accounts/{route}", json=data,
                    headers={"Origin": "https://attacker.example", "X-Auth-Code": "test-auth"},
                )
                self.assertEqual(response.status_code, 403)
                response = self.client.post(f"/api/accounts/{route}", json=data)
                self.assertEqual(response.status_code, 401)
        self.worker.assert_not_called()
        self.thread.assert_not_called()



if __name__ == "__main__":
    unittest.main()

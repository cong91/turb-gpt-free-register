"""Security regressions at the 2FA progress and history boundary."""
import json
import unittest
from unittest.mock import patch

from webui import twofa_change_api
from webui.app import create_app
from webui.personal_info_progress import _progress_lock

HEADERS = {"Origin": "http://localhost", "X-Auth-Code": "test-auth"}
CREDENTIALS = "user@example.com|SYNTHETIC_PASSWORD|SYNTHETIC_OTP"


class TwofaWebuiPublicBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app(auth_code="test-auth").test_client()
        worker_patch = patch("webui.twofa_change_progress.run_twofa_change_batch")
        save_patch = patch("webui.twofa_change_progress.db.save_personal_info_change_batch")
        thread_patch = patch("webui.twofa_change_progress.threading.Thread")
        self.worker = worker_patch.start()
        self.save = save_patch.start()
        thread = thread_patch.start()
        self.addCleanup(worker_patch.stop)
        self.addCleanup(save_patch.stop)
        self.addCleanup(thread_patch.stop)
        self.save.side_effect = lambda batch_id, _mode, _results: {"batch_id": batch_id, "exportable_count": 0}

        def immediate(*, target, args, **_kwargs):
            class Thread:
                def start(self):
                    target(*args)
            return Thread()

        thread.side_effect = immediate
        self.addCleanup(self.clear_progress)

    @staticmethod
    def clear_progress():
        with _progress_lock:
            twofa_change_api._twofa_progress.clear()

    def start(self):
        response = self.client.post(
            "/api/accounts/change-twofa", json={"credentials": CREDENTIALS}, headers=HEADERS,
        )
        self.assertEqual(response.status_code, 202)
        return response.get_json()

    def test_unmarked_worker_failure_projects_only_safe_fields_in_snapshot_and_history(self):
        secret = "SYNTHETIC_LEAK"
        self.worker.return_value = [{
            "ok": False, "persisted": False, "email": f"{secret}@invalid.example",
            "password": secret, "nested": {"token": secret}, "error": f"https://host/{secret}",
            "warning": secret, "codex": {"status": "failed", "reason": secret},
            "plan_check": {"accepted": True, "ok": False, "error": secret},
            "retryable": True,
        }]
        payload = self.start()
        persisted = self.save.call_args.args[2]
        for public in (payload, persisted):
            serialized = json.dumps(public)
            self.assertNotIn(secret, serialized)
            self.assertNotIn("SYNTHETIC_PASSWORD", serialized)
            self.assertNotIn("SYNTHETIC_OTP", serialized)
            self.assertNotIn("https://", serialized)
        self.assertEqual(payload["results"][0]["email"], "user@example.com")
        self.assertIs(payload["results"][0]["retryable"], True)

    def test_unmarked_failure_diagnostic_is_allowlisted_before_snapshot_and_history(self):
        secret = "SYNTHETIC_DIAGNOSTIC_SECRET"
        expected = {
            "code": "passkey_state_unknown",
            "message": "Không xác định được danh sách passkey trên trang Security.",
        }
        self.worker.return_value = [{
            "ok": False, "persisted": False, "email": "user@example.com",
            "diagnostic": {"code": "passkey_state_unknown", "message": secret, "extra": secret},
            "diagnostic_code": "passkey_state_unknown",
        }]
        payload = self.start()
        public = payload["results"][0]
        persisted = self.save.call_args.args[2][0]
        self.assertEqual(public["diagnostic"], expected)
        self.assertEqual(persisted["diagnostic"], expected)
        self.assertNotIn(secret, json.dumps(payload))
        self.assertNotIn(secret, json.dumps(persisted))

        self.worker.return_value = [{
            "ok": False, "persisted": False, "email": "user@example.com",
            "diagnostic": {"code": secret, "message": secret},
        }]
        unknown = self.start()["results"][0]
        self.assertNotIn("diagnostic", unknown)
        self.assertNotIn(secret, json.dumps(unknown))

    def test_late_original_callback_cannot_change_completed_snapshot_or_history(self):
        callbacks = []
        complete = {
            "ok": True, "persisted": True, "access_token_saved": True, "account_id": 7,
            "security_cleanup_required": True,
            "security_cleanup": {"status": "complete", "passkeys_removed": True, "logout_all_confirmed": True},
        }

        def worker(_items, *, progress_callback, **_kwargs):
            callbacks.append(progress_callback)
            return [complete]

        self.worker.side_effect = worker
        initial = self.start()
        self.assertEqual(initial["results"][0]["status"], "success")
        callbacks[0](0, {"status": "running", "email": "SYNTHETIC_LEAK@invalid.example"})
        response = self.client.get(
            "/api/accounts/change-twofa-status", query_string={"batch_id": initial["batch_id"]}, headers=HEADERS,
        )
        self.assertEqual(response.get_json(), initial)
        self.assertEqual(self.save.call_count, 1)

    def test_cleanup_failure_without_updated_marker_still_cannot_fall_back_to_totp_retry(self):
        failure = {
            "ok": True, "persisted": True, "access_token_saved": True, "retryable": True,
            "security_cleanup_required": True,
            "security_cleanup": {"status": "failed", "retryable": True},
        }
        unknown = {"ok": False, "persisted": False, "retryable": True, "error": "SYNTHETIC_LEAK"}
        self.worker.side_effect = [[failure], [unknown]]
        initial = self.start()
        self.assertIs(initial["results"][0]["retryable"], True)
        retry = self.client.post(
            "/api/accounts/change-twofa-retry",
            json={"batch_id": initial["batch_id"], "index": 0, "credentials": CREDENTIALS},
            headers=HEADERS,
        )
        self.assertEqual(retry.status_code, 202)
        row = retry.get_json()["results"][0]
        self.assertEqual(row["security_cleanup"]["status"], "uncertain")
        self.assertIs(row["retryable"], False)
        self.assertEqual(self.worker.call_args.kwargs["cleanup_only_indexes"], {0})
        again = self.client.post(
            "/api/accounts/change-twofa-retry-failed",
            json={"batch_id": initial["batch_id"], "credentials": CREDENTIALS}, headers=HEADERS,
        )
        self.assertEqual(again.status_code, 409)
        self.assertNotIn("SYNTHETIC_LEAK", json.dumps(retry.get_json()))

    def test_invalid_single_retry_result_finishes_instead_of_staying_running(self):
        self.worker.side_effect = [
            [{"ok": False, "email": "user@example.com", "retryable": True}],
            [None],
        ]
        initial = self.start()
        response = self.client.post(
            "/api/accounts/change-twofa-retry",
            json={"batch_id": initial["batch_id"], "index": 0, "credentials": CREDENTIALS},
            headers=HEADERS,
        )
        self.assertEqual(response.status_code, 202)
        payload = response.get_json()
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["results"][0]["status"], "failed")
        self.assertEqual((payload["pending"], payload["running"]), (0, 0))
        self.assertEqual(self.save.call_count, 2)

    def test_late_retry_callback_cannot_change_completed_snapshot(self):
        callbacks = []
        failure = {"ok": False, "email": "user@example.com", "retryable": True}

        def retry(_items, *, progress_callback, **_kwargs):
            callbacks.append(progress_callback)
            return [failure]

        self.worker.return_value = [failure]
        initial = self.start()
        self.worker.side_effect = retry
        response = self.client.post(
            "/api/accounts/change-twofa-retry",
            json={"batch_id": initial["batch_id"], "index": 0, "credentials": CREDENTIALS},
            headers=HEADERS,
        )
        self.assertEqual(response.status_code, 202)
        final = response.get_json()
        callbacks[0](0, {"status": "running", "detail": "SYNTHETIC_LEAK"})
        snapshot = self.client.get(
            "/api/accounts/change-twofa-status", query_string={"batch_id": initial["batch_id"]}, headers=HEADERS,
        ).get_json()
        self.assertEqual(snapshot, final)
        self.assertEqual(self.save.call_count, 2)

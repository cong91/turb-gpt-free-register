"""HTTP tests for single and batch 2FA retries."""
import unittest
from unittest.mock import patch

from webui import twofa_change_progress
from webui.app import create_app
from webui.personal_info_progress import _progress_lock


def _immediate_thread(thread_mock):
    def start_thread(*, target, args, **_kwargs):
        class ImmediateThread:
            def start(self):
                target(*args)

        return ImmediateThread()

    thread_mock.side_effect = start_thread


def _twofa_success(email, account_id=None):
    return {
        "ok": True,
        "persisted": True,
        "access_token_saved": True,
        "security_cleanup_required": True,
        "security_cleanup": {
            "status": "complete", "passkeys_removed": True, "logout_all_confirmed": True,
        },
        "email": email,
        "account_id": account_id,
    }


class TwofaRetryFailedApiTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app(auth_code="test-auth").test_client()
        save_patcher = patch(
            "webui.twofa_change_progress.db.save_personal_info_change_batch",
            return_value={"batch_id": "b" * 32, "exportable_count": 1},
        )
        self.save_batch = save_patcher.start()
        self.addCleanup(save_patcher.stop)

    def tearDown(self):
        with _progress_lock:
            twofa_change_progress._twofa_progress.clear()

    @patch("webui.twofa_change_progress.threading.Thread")
    @patch("webui.twofa_change_progress.run_twofa_change_batch")
    def test_retry_success_clears_previous_error(self, run_batch, thread):
        _immediate_thread(thread)
        run_batch.side_effect = [
            [{"ok": False, "persisted": False, "email": "user@example.com", "error": "old failure"}],
            [_twofa_success("user@example.com")],
        ]
        credentials = "user@example.com----pw----TOTPBASE32"
        initial = self.client.post(
            "/api/accounts/change-twofa",
            json={"credentials": credentials},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        retry = self.client.post(
            "/api/accounts/change-twofa-retry",
            json={"batch_id": initial.get_json()["batch_id"], "index": 0, "credentials": credentials},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        row = retry.get_json()["results"][0]
        self.assertEqual(row["status"], "success")
        self.assertNotIn("error", row)
        self.assertNotIn("old failure", row["detail"])

    @patch("webui.twofa_change_progress.threading.Thread")
    @patch("webui.twofa_change_progress.run_twofa_change_batch")
    def test_retry_all_start_failure_restores_failed_rows(self, run_batch, thread):
        _immediate_thread(thread)
        run_batch.return_value = [
            {"ok": False, "persisted": False, "email": "user@example.com", "error": "initial failure"},
        ]
        credentials = "user@example.com----pw----TOTPBASE32"
        initial = self.client.post(
            "/api/accounts/change-twofa",
            json={"credentials": credentials},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        batch_id = initial.get_json()["batch_id"]
        thread.side_effect = RuntimeError("thread unavailable")
        retry = self.client.post(
            "/api/accounts/change-twofa-retry-failed",
            json={"batch_id": batch_id, "credentials": credentials},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        snapshot = self.client.get(
            f"/api/accounts/change-twofa-status?batch_id={batch_id}",
            headers={"X-Auth-Code": "test-auth"},
        ).get_json()
        self.assertEqual(retry.status_code, 500)
        self.assertEqual(snapshot["status"], "completed")
        self.assertEqual(snapshot["results"][0]["status"], "failed")
        self.assertEqual(snapshot["running"], 0)

    @patch("webui.twofa_change_progress.threading.Thread")
    @patch("webui.twofa_change_progress.run_twofa_change_batch")
    def test_retry_failed_reruns_only_failed_rows_with_workers(self, run_batch, thread):
        _immediate_thread(thread)
        run_batch.side_effect = [
            [
                _twofa_success("a@example.com", 1),
                {"ok": False, "persisted": False, "email": "b@example.com", "error": "login failed"},
            ],
            [
                _twofa_success("b@example.com", 2),
            ],
        ]
        credentials = "a@example.com----pw----TOTPBASE32\nb@example.com----pw----TOTPBASE32"

        initial = self.client.post(
            "/api/accounts/change-twofa",
            json={"credentials": credentials, "workers": 2},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        self.assertEqual(initial.status_code, 202, initial.get_json())
        batch_id = initial.get_json()["batch_id"]
        self.assertEqual(initial.get_json()["failed"], 1)

        retry = self.client.post(
            "/api/accounts/change-twofa-retry-failed",
            json={"batch_id": batch_id, "credentials": credentials, "workers": 3},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )

        self.assertEqual(retry.status_code, 202, retry.get_json())
        payload = retry.get_json()
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["failed"], 0)
        self.assertEqual(run_batch.call_count, 2)
        retried_items = run_batch.call_args_list[1].args[0]
        self.assertEqual([item.email for item in retried_items], ["b@example.com"])
        self.assertEqual(run_batch.call_args_list[1].kwargs["workers"], 3)

    @patch("webui.twofa_change_progress.threading.Thread")
    @patch("webui.twofa_change_progress.run_twofa_change_batch")
    def test_retry_failed_skips_row_already_retrying(self, run_batch, thread):
        _immediate_thread(thread)
        run_batch.return_value = [
            {"ok": False, "persisted": False, "email": "a@example.com", "error": "x"},
            {"ok": False, "persisted": False, "email": "b@example.com", "error": "y"},
        ]
        credentials = "a@example.com----pw----TOTPBASE32\nb@example.com----pw----TOTPBASE32"
        initial = self.client.post(
            "/api/accounts/change-twofa",
            json={"credentials": credentials},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        batch_id = initial.get_json()["batch_id"]

        # Row 0 đang được retry thủ công (running): retry-all chỉ chạy row 1.
        with _progress_lock:
            twofa_change_progress._twofa_progress[batch_id]["results"][0]["status"] = "running"
        run_batch.side_effect = None
        run_batch.return_value = [
            _twofa_success("b@example.com", 9),
        ]

        retry = self.client.post(
            "/api/accounts/change-twofa-retry-failed",
            json={"batch_id": batch_id, "credentials": credentials, "workers": 2},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )

        self.assertEqual(retry.status_code, 202, retry.get_json())
        retried_items = run_batch.call_args_list[-1].args[0]
        self.assertEqual([item.email for item in retried_items], ["b@example.com"])

    @patch("webui.twofa_change_progress.threading.Thread")
    @patch("webui.twofa_change_progress.run_twofa_change_batch")
    def test_retry_failed_rejects_when_no_failed_rows(self, run_batch, thread):
        _immediate_thread(thread)
        run_batch.return_value = [
            _twofa_success("a@example.com", 1),
        ]
        initial = self.client.post(
            "/api/accounts/change-twofa",
            json={"credentials": "a@example.com----pw----TOTPBASE32"},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        retry = self.client.post(
            "/api/accounts/change-twofa-retry-failed",
            json={
                "batch_id": initial.get_json()["batch_id"],
                "credentials": "a@example.com----pw----TOTPBASE32",
            },
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        self.assertEqual(retry.status_code, 409, retry.get_json())
        self.assertIn("Không có tài khoản lỗi", retry.get_json()["error"])

    @patch("webui.twofa_change_progress.threading.Thread")
    @patch("webui.twofa_change_progress.run_twofa_change_batch")
    def test_codex_option_is_snapshotted_and_preserved_for_row_retry(self, run_batch, thread):
        _immediate_thread(thread)
        run_batch.side_effect = [
            [{"ok": False, "persisted": False, "email": "user@example.com", "error": "login", "codex": {"status": "skipped", "ok": False, "reason": "change failed"}}],
            [{"ok": False, "persisted": False, "email": "user@example.com", "error": "login again", "codex": {"status": "skipped", "ok": False, "reason": "change failed"}}],
        ]
        client = self.client
        initial = client.post(
            "/api/accounts/change-twofa",
            json={"credentials": "user@example.com----pw----TOTPBASE32", "login_codex_after_change": True},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        self.assertEqual(initial.status_code, 202, initial.get_json())
        batch_id = initial.get_json()["batch_id"]
        self.assertTrue(run_batch.call_args_list[0].kwargs["login_codex_after_change"])
        with _progress_lock:
            twofa_change_progress._twofa_progress[batch_id]["login_codex_after_change"] = True

        retry = client.post(
            "/api/accounts/change-twofa-retry",
            json={"batch_id": batch_id, "index": 0, "credentials": "user@example.com----pw----TOTPBASE32"},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        self.assertEqual(retry.status_code, 202, retry.get_json())
        self.assertTrue(run_batch.call_args_list[1].kwargs["login_codex_after_change"])
        self.assertEqual(retry.get_json()["results"][0]["codex"]["status"], "skipped")

        with (
            patch("webui.twofa_change_progress.threading.Thread") as invalid_thread,
            patch("webui.twofa_change_progress.run_twofa_change_batch") as invalid_run_batch,
        ):
            response = self.client.post(
                "/api/accounts/change-twofa",
                json={"credentials": "user@example.com----pw----TOTPBASE32", "login_codex_after_change": "false"},
                headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
            )
        self.assertEqual(response.status_code, 400, response.get_json())
        invalid_thread.assert_not_called()
        invalid_run_batch.assert_not_called()

    @patch("webui.twofa_change_progress.threading.Thread")
    @patch("webui.twofa_change_progress.run_twofa_change_batch")
    def test_per_row_retry_allowed_while_another_retry_is_running(self, run_batch, thread):
        _immediate_thread(thread)
        run_batch.side_effect = [
            [
                {"ok": False, "persisted": False, "email": "a@example.com", "error": "x"},
                {"ok": False, "persisted": False, "email": "b@example.com", "error": "y"},
            ],
            [_twofa_success("b@example.com", 9)],
        ]
        credentials = "a@example.com----pw----TOTPBASE32\nb@example.com----pw----TOTPBASE32"
        initial = self.client.post(
            "/api/accounts/change-twofa",
            json={"credentials": credentials},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        batch_id = initial.get_json()["batch_id"]
        with _progress_lock:
            twofa_change_progress._twofa_progress[batch_id]["results"][0]["status"] = "running"
            twofa_change_progress._twofa_progress[batch_id]["status"] = "running"
        retry = self.client.post(
            "/api/accounts/change-twofa-retry",
            json={"batch_id": batch_id, "index": 1, "credentials": credentials},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        self.assertEqual(retry.status_code, 202, retry.get_json())
        self.assertEqual(retry.get_json()["results"][1]["status"], "success")
        self.assertEqual([item.email for item in run_batch.call_args_list[1].args[0]], ["b@example.com"])



if __name__ == "__main__":
    unittest.main()

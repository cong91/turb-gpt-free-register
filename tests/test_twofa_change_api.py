import json
import unittest
from unittest.mock import patch

from webui.app import create_app


class TwofaApiTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app(auth_code="test-auth").test_client()

    @staticmethod
    def _run_thread_target_immediately(thread_mock):
        def start_thread(*, target, args, **_kwargs):
            class ImmediateThread:
                def start(self):
                    target(*args)

            return ImmediateThread()

        thread_mock.side_effect = start_thread

    @patch("webui.twofa_change_progress.threading.Thread")
    @patch("webui.twofa_change_progress.db.save_personal_info_change_batch")
    @patch("webui.twofa_change_progress.run_twofa_change_batch")
    def test_change_twofa_route_returns_statuses_and_persists_export_batch(self, run_batch, save_batch, thread):
        self._run_thread_target_immediately(thread)
        run_batch.return_value = [{
            "ok": True,
            "persisted": True,
            "access_token_saved": True,
            "security_cleanup_required": True,
            "twofa_updated": True,
            "security_cleanup": {
                "status": "complete",
                "passkeys_removed": True,
                "logout_all_confirmed": True,
                "removed_count": 0,
                "retryable": False,
            },
            "email": "user@example.com",
            "account_id": 7,
            "access_token": "token-must-stay-server-side",
            "new_totp_secret": "SECRET-MUST-STAY-SERVER-SIDE",
        }]
        save_batch.return_value = {"batch_id": "b" * 32, "exportable_count": 1}

        response = self.client.post(
            "/api/accounts/change-twofa",
            json={"credentials": "user@example.com----password----OLDSECRET", "workers": 2},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )

        self.assertEqual(response.status_code, 202, response.get_json())
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["succeeded"], 1)
        self.assertRegex(payload["batch_id"], r"^[0-9a-f]{32}$")
        self.assertRegex(payload["change_batch_id"], r"^b{32}$")
        self.assertEqual(payload["exportable_count"], 1)
        self.assertNotIn("new_totp_secret", json.dumps(payload))
        self.assertNotIn("token-must-stay-server-side", json.dumps(payload))
        run_batch.assert_called_once()
        parsed_item = run_batch.call_args.args[0][0]
        self.assertEqual(parsed_item.password, "password")
        self.assertEqual(parsed_item.current_totp_secret, "OLDSECRET")
        save_batch.assert_called_once()
        self.assertEqual(save_batch.call_args.args[1], "twofa")

    @patch("webui.twofa_change_progress.threading.Thread")
    def test_change_twofa_route_returns_batch_for_progress_polling(self, thread):
        response = self.client.post(
            "/api/accounts/change-twofa",
            json={"credentials": "user@example.com|password|OLDSECRET", "workers": 2},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )

        self.assertEqual(response.status_code, 202, response.get_json())
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "running")
        self.assertEqual(payload["pending"], 1)
        self.assertEqual(payload["results"][0]["status"], "queued")
        self.assertNotIn("OLDSECRET", json.dumps(payload))
        thread.assert_called_once()
        thread.return_value.start.assert_called_once_with()

        status_response = self.client.get(
            f"/api/accounts/change-twofa-status?batch_id={payload['batch_id']}",
            headers={"X-Auth-Code": "test-auth"},
        )
        self.assertEqual(status_response.status_code, 200, status_response.get_json())
        status_payload = status_response.get_json()
        self.assertEqual(status_payload["batch_id"], payload["batch_id"])
        self.assertEqual(status_payload["results"][0]["email"], "user@example.com")
        self.assertEqual(status_payload["results"][0]["status"], "queued")

    @patch("webui.twofa_change_progress.threading.Thread")
    @patch("webui.twofa_change_progress.db.save_personal_info_change_batch", return_value={"batch_id": "d" * 32, "exportable_count": 0})
    @patch("webui.twofa_change_progress.run_twofa_change_batch")
    def test_change_twofa_route_fails_when_access_token_was_not_saved(self, run_batch, _save_batch, thread):
        self._run_thread_target_immediately(thread)
        run_batch.return_value = [{
            "ok": True,
            "persisted": True,
            "access_token_saved": False,
            "email": "user@example.com",
            "account_id": 7,
        }]

        response = self.client.post(
            "/api/accounts/change-twofa",
            json={"credentials": "user@example.com|password|OLDSECRET"},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )

        payload = response.get_json()
        self.assertEqual(response.status_code, 202, payload)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["succeeded"], 0)
        self.assertEqual(payload["failed"], 1)

    @patch("webui.twofa_change_progress.db.save_personal_info_change_batch")
    @patch("webui.twofa_change_progress.run_twofa_change_batch")
    @patch("webui.twofa_change_progress.threading.Thread")
    def test_change_twofa_manual_retry_accepts_credentials_without_server_retention(
        self,
        thread,
        run_batch,
        save_batch,
    ):
        self._run_thread_target_immediately(thread)
        run_batch.side_effect = [
            [{
                "ok": False,
                "persisted": False,
                "email": "user@example.com",
                "error": "temporary login failure",
            }],
            [{
                "ok": True,
                "persisted": True,
                "email": "user@example.com",
                "account_id": 7,
                "access_token_saved": True,
                "security_cleanup_required": True,
                "twofa_updated": True,
                "security_cleanup": {
                    "status": "complete",
                    "passkeys_removed": True,
                    "logout_all_confirmed": True,
                    "removed_count": 0,
                    "retryable": False,
                },
                "new_totp_secret": "SECRET-MUST-STAY-SERVER-SIDE",
            }],
        ]
        save_batch.side_effect = [
            {"batch_id": "e" * 32, "exportable_count": 0},
            {"batch_id": "f" * 32, "exportable_count": 1},
        ]

        initial = self.client.post(
            "/api/accounts/change-twofa",
            json={"credentials": "user@example.com|password|OLDSECRET"},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        self.assertEqual(initial.status_code, 202, initial.get_json())
        initial_payload = initial.get_json()
        self.assertEqual(initial_payload["failed"], 1)

        retry = self.client.post(
            "/api/accounts/change-twofa-retry",
            json={
                "batch_id": initial_payload["batch_id"],
                "index": 0,
                "credentials": "user@example.com|password|OLDSECRET",
            },
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )

        self.assertEqual(retry.status_code, 202, retry.get_json())
        payload = retry.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["results"][0]["status"], "success")
        self.assertNotIn("OLDSECRET", json.dumps(payload))
        self.assertNotIn("SECRET-MUST-STAY-SERVER-SIDE", json.dumps(payload))
        self.assertEqual(run_batch.call_count, 2)
        retried_items = run_batch.call_args_list[1].args[0]
        self.assertEqual(len(retried_items), 1)
        retried_item = retried_items[0]
        self.assertEqual(retried_item.email, "user@example.com")
        self.assertEqual(retried_item.password, "password")
        self.assertEqual(retried_item.current_totp_secret, "OLDSECRET")
        from webui import twofa_change_api

        self.assertNotIn("items", twofa_change_api._twofa_progress[initial_payload["batch_id"]])

    @patch("webui.twofa_change_progress.threading.Thread", side_effect=RuntimeError("thread unavailable"))
    def test_change_twofa_start_failure_marks_each_row_retryable(self, _thread):
        response = self.client.post(
            "/api/accounts/change-twofa",
            json={"credentials": "user@example.com|password|OLDSECRET"},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )

        self.assertEqual(response.status_code, 500, response.get_json())
        batch_id = response.get_json()["batch_id"]
        status = self.client.get(
            f"/api/accounts/change-twofa-status?batch_id={batch_id}",
            headers={"X-Auth-Code": "test-auth"},
        )
        payload = status.get_json()
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["results"][0]["status"], "failed")
        self.assertIn("thử lại từng tài khoản", payload["results"][0]["detail"])

    @patch("webui.twofa_change_progress.db.save_personal_info_change_batch", return_value={"batch_id": "g" * 32, "exportable_count": 0})
    @patch("webui.twofa_change_progress.run_twofa_change_batch")
    @patch("webui.twofa_change_progress.threading.Thread")
    def test_manual_retry_rejects_remote_success_without_local_persistence(self, thread, run_batch, _save_batch):
        self._run_thread_target_immediately(thread)
        run_batch.return_value = [{
            "ok": True,
            "persisted": False,
            "remote_disabled": True,
            "retryable": False,
            "email": "user@example.com",
            "warning": "local 2FA persistence was not updated",
        }]

        initial = self.client.post(
            "/api/accounts/change-twofa",
            json={"credentials": "user@example.com|password|OLDSECRET"},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        batch_id = initial.get_json()["batch_id"]
        retry = self.client.post(
            "/api/accounts/change-twofa-retry",
            json={
                "batch_id": batch_id,
                "index": 0,
                "credentials": "user@example.com|password|OLDSECRET",
            },
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )

        self.assertEqual(retry.status_code, 409, retry.get_json())
        self.assertIn("đối soát", retry.get_json()["error"])
        run_batch.assert_called_once()

    @patch("webui.twofa_change_progress.threading.Thread")
    def test_change_twofa_manual_retry_requires_failed_row(self, thread):
        response = self.client.post(
            "/api/accounts/change-twofa",
            json={"credentials": "user@example.com|password|OLDSECRET"},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )
        self.assertEqual(response.status_code, 202, response.get_json())
        batch_id = response.get_json()["batch_id"]

        retry = self.client.post(
            "/api/accounts/change-twofa-retry",
            json={
                "batch_id": batch_id,
                "index": 0,
                "credentials": "user@example.com|password|OLDSECRET",
            },
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )

        self.assertEqual(retry.status_code, 409, retry.get_json())
        self.assertIn("đang xử lý", retry.get_json()["error"])

    @patch("webui.email_change_api.db.get_personal_info_change_export_snapshot")
    @patch("webui.email_change_api.db.get_personal_info_change_batch")
    def test_personal_info_export_alias_exports_db_backed_twofa_batch(self, get_batch, get_snapshot):
        get_batch.return_value = {
            "batch_id": "batch-2", "mode": "twofa", "exportable_count": 1,
            "export_revision": "frozen-twofa-revision",
        }
        get_snapshot.return_value = (1, "user@example.com | password | NEWSECRET\n")

        response = self.client.post(
            "/api/accounts/personal-info/export",
            json={"batch_id": "batch-2"},
            headers={"Origin": "http://localhost", "X-Auth-Code": "test-auth"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_data(as_text=True), "user@example.com | password | NEWSECRET\n")
        self.assertIn("personal-info-updated-accounts.txt", response.headers["Content-Disposition"])
        get_batch.assert_called_once_with("batch-2")
        get_snapshot.assert_called_once_with("batch-2", expected_revision="frozen-twofa-revision")


if __name__ == "__main__":
    unittest.main()

"""Offline protocol-registration TOTP ownership contracts in isolated databases."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

_TEST_FILE = Path(__file__).resolve()
if str(_TEST_FILE.parent) not in sys.path:
    sys.path.insert(0, str(_TEST_FILE.parent))
import twofa_concurrency_sandbox as sandbox

_EMAIL = "protocol@example.invalid"
_TOKEN = "synthetic-token"
_SECRET = "JBSWY3DPEHPK3PXP"
_IS_CHILD = len(sys.argv) > 1 and sys.argv[1] == "--contract"
_db = None
_violations = None


class ProtocolTwofaOwnershipTests(unittest.TestCase):
    def test_isolated_contracts(self):
        for method in (
            "test_success_uses_owned_commit_and_archive",
            "test_stale_snapshot_does_not_enroll",
            "test_pre_enrollment_failure_releases_claim",
            "test_uncertain_activation_retains_claim",
            "test_failed_persistence_retains_claim",
            "test_failed_archive_retains_claim",
            "test_failed_finalize_retains_claim",
            "test_failed_release_is_reported",
        ):
            with self.subTest(contract=method), tempfile.TemporaryDirectory(prefix="protocol-twofa-") as directory:
                root = Path(directory).resolve()
                (root / "empty.env").write_text("", encoding="utf-8")
                process = sandbox.launch(_TEST_FILE, root, "--contract", method)
                stdout, stderr = process.communicate(timeout=3 * sandbox.WORKER_TIMEOUT)
                self.assertEqual(process.returncode, 0, f"{method}\n{stdout}\n{stderr}")


class _ProtocolContracts(unittest.TestCase if _IS_CHILD else object):
    def setUp(self):
        import main

        self.main = main
        self.root = Path(os.environ[sandbox.ROOT_VARIABLE]).resolve()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.addCleanup(lambda: self.assertEqual(_violations, []))
        session = Mock(
            proxy=None, exit_geo={"ip": "203.0.113.5"}, device_id="device",
            auth_session_logging_id="session", sentinel_sid="sid", browser_profile=None,
        )
        for name, value in (
            ("BrowserSession", session), ("network_preflight", None), ("human_delay", None),
            ("get_providers", []), ("get_csrf_token", "csrf"),
            ("signin_openai", "https://auth.example.invalid"), ("follow_authorize", None),
            ("validate_email_otp", {"page": {"type": "external_url"},
                                    "external_url": "https://chatgpt.com/api/auth/callback?code=fixture"}),
            ("_finalize_registration_session", ({"user": {"id": "user"},
                                                  "account": {"planType": "free"}}, _TOKEN)),
        ):
            self.stack.enter_context(patch.object(main, name, return_value=value))
        self.stack.enter_context(patch.object(main._twofa_cfg, "ENABLE_2FA", True))
        self.stack.enter_context(patch.object(main._protocol_cfg, "CHATGPT_ANON_BOOTSTRAP_ENABLED", False))
        self.stack.enter_context(patch.object(main._protocol_cfg, "CHATGPT_AUTH_BOOTSTRAP_ENABLED", False))
        self.stack.enter_context(patch.object(main._protocol_cfg, "SEND_SENTINEL_ON_EMAIL_OTP_VALIDATE", False))
        self.stack.enter_context(patch("core.email_provider.resolve_email_source", return_value="outlook"))
        self.consume = self.stack.enter_context(patch("core.email_provider.mark_email_consumed", return_value=False))
        self.stack.enter_context(patch("core.registration_auto_codex.run_registration_auto_codex", return_value={
            "codex": {"status": "skipped", "ok": True, "message": "disabled"},
        }))
        self.stack.enter_context(patch("core.flow_trigger.trigger_flow", return_value={"status": "skipped"}))
        self.enroll = self.stack.enter_context(patch.object(main, "setup_2fa", return_value=_SECRET))

    def _run(self):
        return self.main._run_protocol_registration(
            email=_EMAIL, name="Test", birthday="1990-01-01", otp_code="123456", batch_dir=self.root / "batch",
        )

    def _account(self):
        return _db.get_account_by_email(_EMAIL)

    def test_success_uses_owned_commit_and_archive(self):
        events = []
        real_claim = _db.claim_twofa_change
        real_finish = _db.finish_twofa_setup
        real_finalize = _db.finalize_twofa_setup

        def claim(**kwargs):
            events.append("claim")
            self.assertEqual(kwargs["expected_totp_secret"], "")
            self.assertIsNone(kwargs["expected_generation"])
            self.assertEqual(kwargs["registration_password"], "")
            self.assertEqual(kwargs["purpose"], "setup")
            return real_claim(**kwargs)

        def enroll(*args, **kwargs):
            events.append("enroll")
            self.assertTrue(self._account()["twofa_change_in_flight"])
            self.assertFalse(kwargs["retry_enroll"])
            kwargs["_on_enrollment_start"]()
            return _SECRET

        def finish(*args, **kwargs):
            events.append("finish")
            self.assertEqual(kwargs["expected_totp_secret"], "")
            return real_finish(*args, **kwargs)

        def finalize(*args, **kwargs):
            events.append("finalize")
            self.assertTrue((self.root / "batch" / "注册成功账号.json").exists())
            self.assertEqual(kwargs["expected_totp_secret"], _SECRET)
            return real_finalize(*args, **kwargs)

        self.enroll.side_effect = enroll
        with patch.object(_db, "claim_twofa_change", side_effect=claim), patch.object(
            _db, "finish_twofa_setup", side_effect=finish,
        ), patch.object(_db, "finalize_twofa_setup", side_effect=finalize):
            result = self._run()
        self.assertTrue(result["success"], result)
        self.assertEqual(events, ["claim", "enroll", "finish", "finalize"])
        account = self._account()
        self.assertEqual(account["registration_password"], "")
        self.assertEqual(account["registration_driver"], "protocol")
        self.assertEqual(account["totp_secret"], _SECRET)
        self.assertNotIn("twofa_change_in_flight", account)
        archive = json.loads((self.root / "batch" / "注册成功账号.json").read_text(encoding="utf-8"))
        self.assertEqual(archive[0]["totp_secret"], _SECRET)
        self.consume.assert_called_once_with(_EMAIL)

    def test_stale_snapshot_does_not_enroll(self):
        with patch.object(_db, "claim_twofa_change", return_value=None):
            result = self._run()
        self.assertFalse(result["success"])
        self.assertEqual(result["account_id"], self._account()["id"])
        self.enroll.assert_not_called()

    def test_pre_enrollment_failure_releases_claim(self):
        self.enroll.side_effect = RuntimeError("before enrollment")
        result = self._run()
        self.assertFalse(result["success"])
        account = self._account()
        self.assertEqual(account["twofa_status"], "failed")
        self.assertNotIn("twofa_change_in_flight", account)
        self.assertFalse(account.get("totp_secret"))

    def test_uncertain_activation_retains_claim(self):
        def uncertain(*_args, **kwargs):
            kwargs["_on_enrollment_start"]()
            raise RuntimeError("activation timed out")
        self.enroll.side_effect = uncertain
        result = self._run()
        self.assertFalse(result["success"])
        account = self._account()
        self.assertTrue(account["twofa_change_in_flight"])
        self.assertEqual(account["twofa_change_purpose"], "setup")
        self.assertFalse(account.get("totp_secret"))
        self.enroll.assert_called_once()
        self.assertIsNone(_db.claim_twofa_change(
            email=_EMAIL, owner_id="competitor", expected_account_id=account["id"],
            expected_totp_secret="", expected_generation=account["twofa_generation"],
            registration_password="", purpose="setup",
        ))

    def test_failed_persistence_retains_claim(self):
        with patch.object(_db, "finish_twofa_setup", return_value=False):
            result = self._run()
        self.assertFalse(result["success"])
        self.assertTrue(self._account()["twofa_change_in_flight"])
        self.assertFalse(self._account().get("totp_secret"))
        self.consume.assert_not_called()

    def test_failed_archive_retains_claim(self):
        with patch("core.account_archive._append_batch_archive", side_effect=RuntimeError("archive unavailable")):
            result = self._run()
        self.assertFalse(result["success"])
        self.assertTrue(self._account()["twofa_change_in_flight"])
        self.assertEqual(self._account()["totp_secret"], _SECRET)

    def test_failed_finalize_retains_claim(self):
        with patch.object(_db, "finalize_twofa_setup", return_value=False):
            result = self._run()
        self.assertFalse(result["success"])
        self.assertTrue(self._account()["twofa_change_in_flight"])
        self.assertEqual(self._account()["totp_secret"], _SECRET)

    def test_failed_release_is_reported(self):
        self.enroll.side_effect = RuntimeError("before enrollment")
        with patch.object(_db, "release_twofa_change", return_value=False):
            result = self._run()
        self.assertFalse(result["success"])
        self.assertIn("giải phóng quyền giữ chỗ", result["twofa_error"])
        self.assertTrue(self._account()["twofa_change_in_flight"])


if __name__ == "__main__" and _IS_CHILD:
    _db, _app_state, _violations = sandbox.bootstrap(_TEST_FILE)
    unittest.main(argv=[sys.argv[0], f"_ProtocolContracts.{sys.argv[2]}"], verbosity=2)
elif __name__ == "__main__":
    unittest.main()

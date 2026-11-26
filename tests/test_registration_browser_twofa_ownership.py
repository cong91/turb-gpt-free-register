"""Isolated registration-driver ownership contracts; no browser or network access."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

_TEST_FILE = Path(__file__).resolve()
if str(_TEST_FILE.parent) not in sys.path:
    sys.path.insert(0, str(_TEST_FILE.parent))
import twofa_concurrency_sandbox as sandbox

_EMAIL = "browser@example.invalid"
_PASSWORD = "synthetic-password"
_TOKEN = "synthetic-token"
_SECRET = "JBSWY3DPEHPK3PXP"
_IS_CHILD = len(sys.argv) > 1 and sys.argv[1] == "--contract"
_db = None
_violations = None


class BrowserRegistrationTwofaOwnershipTests(unittest.TestCase):
    def test_isolated_driver_contracts(self):
        for driver in ("browser_use", "skyvern", "cloak", "roxy"):
            for scenario in ("success", "safe", "uncertain", "claim", "finish", "archive", "finalize"):
                with self.subTest(driver=driver, scenario=scenario), tempfile.TemporaryDirectory(prefix="reg-twofa-") as directory:
                    root = Path(directory).resolve()
                    (root / "empty.env").write_text("", encoding="utf-8")
                    process = sandbox.launch(_TEST_FILE, root, "--contract", driver, scenario)
                    stdout, stderr = process.communicate(timeout=3 * sandbox.WORKER_TIMEOUT)
                    self.assertEqual(process.returncode, 0, f"{driver}/{scenario}\n{stdout}\n{stderr}")


class _BrowserContracts(unittest.TestCase if _IS_CHILD else object):
    def runTest(self):
        from core import (
            account_archive,
            browser_use_registration,
            cloakbrowser_registration,
            roxy_registration,
            twofa_setup,
        )

        driver_name, scenario = sys.argv[2:4]
        root = Path(os.environ[sandbox.ROOT_VARIABLE]).resolve()
        driver = Mock()
        driver.context = object()
        driver.page = object()
        driver.browser = object()
        driver.device_id = "device-fixture"
        opened = SimpleNamespace(profile_id="profile-fixture", raw={"locale": {"geo": {"ip": "203.0.113.2"}}},
                                 debugger_address="127.0.0.1:1")
        profile = SimpleNamespace(driver=driver, close=Mock(), cleanup=Mock())
        session = {"user": {"id": "user"}, "account": {"planType": "free"}, "expires": "2029-01-01"}
        account_id = _db.insert_account(
            email=_EMAIL, access_token=_TOKEN, registration_password=_PASSWORD,
            twofa_status="pending", extra={"registration_password": _PASSWORD,
                                           "registration_driver": driver_name, "checkpoint": "retained"},
        )
        initial_generation = _db.get_account(account_id)["credential_generation"]
        flow = {"success": True, "email": _EMAIL, "account_id": account_id, "access_token": _TOKEN,
                "session_info": session, "openai_password": _PASSWORD, "create_acknowledged": True}
        events = []

        def enroll(*_args, **kwargs):
            events.append("enroll")
            self.assertIs(kwargs["reauth"], True)
            self.assertIs(kwargs["retry_enroll"], False)
            self.assertTrue(_db.get_account(account_id)["twofa_change_in_flight"])
            if scenario == "safe":
                raise RuntimeError("before enrollment")
            kwargs["_on_enrollment_start"]()
            if scenario == "uncertain":
                raise RuntimeError("activation timeout")
            return _SECRET

        real_claim, real_finish, real_finalize = (
            _db.claim_twofa_change, _db.finish_twofa_setup, _db.finalize_twofa_setup,
        )

        def claim(**kwargs):
            events.append("claim")
            self.assertEqual(kwargs["purpose"], "setup")
            self.assertEqual(kwargs["expected_account_id"], account_id)
            self.assertEqual(kwargs["expected_totp_secret"], "")
            self.assertIsNone(kwargs["expected_generation"])
            self.assertEqual(kwargs["registration_password"], _PASSWORD)
            return None if scenario == "claim" else real_claim(**kwargs)

        def finish(*args, **kwargs):
            events.append("finish")
            self.assertEqual(kwargs["expected_totp_secret"], "")
            return False if scenario == "finish" else real_finish(*args, **kwargs)

        def finalize(*args, **kwargs):
            events.append("finalize")
            self.assertEqual(kwargs["expected_totp_secret"], _SECRET)
            self.assertTrue((root / "batch" / "注册成功账号.json").exists())
            return False if scenario == "finalize" else real_finalize(*args, **kwargs)

        with ExitStack() as stack:
            stack.enter_context(patch("config.twofa.ENABLE_2FA", True))
            for name in ("config.codex.ENABLE_CODEX_AUTO", "config.register.AUTO_PLAN_CHECK_AFTER_REGISTER",
                         "config.register.AUTO_CODEX_FOR_FREE_AFTER_REGISTER",
                         "config.register.AUTO_PAY153_FOR_FREE_TRIAL_AFTER_REGISTER"):
                stack.enter_context(patch(name, False))
            stack.enter_context(patch("core.email_provider.resolve_email_source", return_value="outlook"))
            stack.enter_context(patch("core.email_provider.mark_email_consumed", return_value=False))
            stack.enter_context(patch.object(_db, "claim_twofa_change", side_effect=claim))
            stack.enter_context(patch.object(_db, "finish_twofa_setup", side_effect=finish))
            stack.enter_context(patch.object(_db, "finalize_twofa_setup", side_effect=finalize))
            setup = stack.enter_context(patch.object(twofa_setup, "setup_2fa", side_effect=enroll))
            stack.enter_context(patch("core.registration_flow.run_registration_page_flow", return_value=dict(flow)))
            if scenario == "archive":
                stack.enter_context(patch.object(account_archive, "_append_batch_archive", side_effect=OSError("archive")))
            if driver_name in {"browser_use", "skyvern"}:
                stack.enter_context(patch("core.browser_registry.resolve_profile_opener", return_value=Mock(return_value=profile)))
                result = browser_use_registration.run_browser_use_registration(
                    _EMAIL, "Test", "1990-01-01", batch_dir=root / "batch", cloud_provider=driver_name,
                )
            elif driver_name == "cloak":
                stack.enter_context(patch.object(cloakbrowser_registration, "run_registration_page_flow", return_value=dict(flow)))
                stack.enter_context(patch.object(cloakbrowser_registration, "build_cloak_driver", return_value=(driver, opened)))
                cloak_traffic = Mock()
                cloak_traffic.stop.return_value = {}
                stack.enter_context(patch.object(cloakbrowser_registration, "SeleniumTrafficTracker", return_value=cloak_traffic))
                stack.enter_context(patch.object(cloakbrowser_registration, "snapshot_verification_code", return_value=None))
                stack.enter_context(patch.object(cloakbrowser_registration, "resolve_email_source", return_value="outlook"))
                stack.enter_context(patch.object(cloakbrowser_registration, "human_delay"))
                stack.enter_context(patch.object(cloakbrowser_registration, "post_register_dwell"))
                stack.enter_context(patch.object(cloakbrowser_registration._cfg, "CLOAK_KEEP_BROWSER_OPEN", True))
                result = cloakbrowser_registration.run_cloak_registration(
                    _EMAIL, "Test", "1990-01-01", batch_dir=root / "batch",
                )
            else:
                client = Mock()
                client.open_profile.return_value = opened
                stack.enter_context(patch.object(roxy_registration, "run_registration_page_flow", return_value=dict(flow)))
                stack.enter_context(patch.object(roxy_registration, "RoxyBrowserClient", return_value=client))
                stack.enter_context(patch.object(roxy_registration, "_build_driver", return_value=driver))
                stack.enter_context(patch.object(roxy_registration, "RoxyLocalAssetCache", side_effect=RuntimeError("disabled")))
                roxy_traffic = Mock()
                roxy_traffic.stop.return_value = {}
                stack.enter_context(patch.object(roxy_registration, "SeleniumTrafficTracker", return_value=roxy_traffic))
                stack.enter_context(patch.object(roxy_registration, "snapshot_verification_code", return_value=None))
                stack.enter_context(patch.object(roxy_registration, "resolve_email_source", return_value="outlook"))
                stack.enter_context(patch.object(roxy_registration, "human_delay"))
                stack.enter_context(patch.object(roxy_registration, "post_register_dwell"))
                stack.enter_context(patch.object(roxy_registration, "_center_browser_window"))
                stack.enter_context(patch.object(roxy_registration, "_check_manual_stop"))
                stack.enter_context(patch.object(roxy_registration._cfg, "ROXY_KEEP_BROWSER_OPEN", True))
                stack.enter_context(patch("core.registration_network_identity.probe_browser_geo", return_value={"ip": "203.0.113.2"}))
                result = roxy_registration.run_roxy_registration(
                    _EMAIL, "Test", "1990-01-01", batch_dir=root / "batch",
                )

        account = _db.get_account(account_id)
        self.assertEqual(_violations, [])
        self.assertEqual(account["credential_generation"], initial_generation)
        if scenario == "success":
            self.assertTrue(result["success"], result)
            self.assertEqual(events, ["claim", "enroll", "finish", "finalize"])
            self.assertEqual(account["registration_driver"], driver_name)
            self.assertEqual(account["registration_password"], _PASSWORD)
            self.assertEqual(account["totp_secret"], _SECRET)
            self.assertNotIn("twofa_change_in_flight", account)
            extra = json.loads(account["extra_json"])
            self.assertEqual(extra["registration_driver"], driver_name)
            self.assertIn("cloud_provider" if driver_name in {"browser_use", "skyvern"} else
                          "cloakbrowser" if driver_name == "cloak" else "roxybrowser", extra)
        else:
            self.assertFalse(result["success"], result)
            if scenario == "claim":
                setup.assert_not_called()
            else:
                setup.assert_called_once()
            if scenario in {"safe", "claim"}:
                self.assertNotIn("twofa_change_in_flight", account)
            else:
                self.assertTrue(account["twofa_change_in_flight"])
            if scenario in {"archive", "finalize"}:
                self.assertEqual(account["totp_secret"], _SECRET)
                self.assertTrue(result["partial_success"])
            else:
                self.assertFalse(account.get("totp_secret"))


if __name__ == "__main__" and _IS_CHILD:
    _db, _app_state, _violations = sandbox.bootstrap(_TEST_FILE)
    unittest.main(argv=[sys.argv[0], "_BrowserContracts"], verbosity=2)
elif __name__ == "__main__":
    unittest.main()

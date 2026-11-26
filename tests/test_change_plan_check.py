"""Regression tests: post-change plan check reuses the live browser session."""
import unittest
from contextlib import contextmanager
from unittest.mock import Mock, patch

from core.account_security import TwofaChangeInput
from core.browser_password_change import run_password_change
from core.browser_twofa_change import run_twofa_change
from core.password_change import PasswordChangeInput


def _twofa_item() -> TwofaChangeInput:
    return TwofaChangeInput(
        email="user@example.com",
        password="password",
        current_totp_secret="OLDTOTPSECRET",
    )


def _password_item() -> PasswordChangeInput:
    return PasswordChangeInput(
        email="user@example.com",
        current_password="cur-pw",
        new_password="NEWPW-123",
        mode="post_login_password_reset",
    )


class TwofaChangeLivePlanCheckTests(unittest.TestCase):
    def setUp(self):
        cleanup = patch(
            "core.browser_twofa_change.twofa_change_cleanup.run_cleanup",
            return_value={
                "status": "complete", "passkeys_removed": True,
                "logout_all_confirmed": True, "removed_count": 0,
                "error": None, "retryable": False,
            },
        )
        cleanup.start()
        self.addCleanup(cleanup.stop)
        marker = patch("core.browser_twofa_change.db.claim_twofa_change", return_value={
            "account_id": 7, "created": False, "generation": "plan-check-generation", "access_token": "old-token",
        })
        marker.start()
        self.addCleanup(marker.stop)

    def test_success_runs_plan_check_inside_open_browser_before_cleanup(self):
        events = []
        profile = Mock(provider="roxy")
        profile.driver = Mock()
        profile.close.side_effect = lambda: events.append("close")
        profile.cleanup.side_effect = lambda: events.append("cleanup")

        @contextmanager
        def proxy_context(*_args, **_kwargs):
            yield "http://proxy.example:8080", "rotating_proxy"

        def fake_plan_check(**_kwargs):
            events.append("plan_check")
            return {
                "accepted": True,
                "ok": True,
                "current_plan_type": "free",
                "plus_trial_eligible": False,
            }

        with (
            patch(
                "core.browser_twofa_change.db.get_account_by_email",
                return_value={"id": 7, "access_token": "old-token"},
            ),
            patch(
                "core.browser_twofa_change.preferred_account_proxy",
                side_effect=proxy_context,
            ),
            patch(
                "core.browser_twofa_change.open_browser_profile",
                return_value=profile,
            ),
            patch(
                "core.browser_twofa_change.change_twofa_in_browser",
                return_value={
                    "ok": True,
                    "email": "user@example.com",
                    "new_totp_secret": "NEWSERTOTSECRET",
                    "remote_disabled": True,
                    "access_token": "new-token",
                },
            ) as change_twofa,
            patch("core.browser_twofa_change.db.update_account_access_token", return_value=True),
            patch("core.browser_twofa_change.db.update_account_2fa", return_value=True),
            patch(
                "core.plan_check_service.run_sync_plan_check",
                side_effect=fake_plan_check,
            ) as plan_check,
            patch(
                "core.plan_check_service.enqueue_account_plan_check"
            ) as enqueue_plan,
        ):
            result = run_twofa_change(_twofa_item())

        self.assertTrue(result["ok"])
        self.assertTrue(result["plan_check"]["ok"])
        self.assertEqual(result["plan_check"]["current_plan_type"], "free")
        change_twofa.assert_called_once()
        self.assertTrue(change_twofa.call_args.kwargs["keep_session"])
        plan_check.assert_called_once()
        plan_kwargs = plan_check.call_args.kwargs
        self.assertEqual(plan_kwargs["account_id"], 7)
        self.assertEqual(plan_kwargs["trigger"], "twofa_change")
        self.assertIsNotNone(plan_kwargs["browser_transport"])
        enqueue_plan.assert_not_called()
        # Plan check must run while the browser is still open.
        self.assertEqual(events, ["plan_check", "close", "cleanup"])

    def test_failure_skips_plan_check_and_closes_browser_immediately(self):
        profile = Mock(provider="roxy")
        profile.driver = Mock()

        @contextmanager
        def proxy_context(*_args, **_kwargs):
            yield None, "direct"

        with (
            patch(
                "core.browser_twofa_change.db.get_account_by_email",
                return_value={"id": 7, "access_token": "old-token"},
            ),
            patch(
                "core.browser_twofa_change.preferred_account_proxy",
                side_effect=proxy_context,
            ),
            patch(
                "core.browser_twofa_change.open_browser_profile",
                return_value=profile,
            ),
            patch(
                "core.browser_twofa_change.change_twofa_in_browser",
                return_value={
                    "ok": False,
                    "email": "user@example.com",
                    "error": "login failed",
                },
            ),
            patch(
                "core.plan_check_service.run_sync_plan_check",
            ) as plan_check,
        ):
            result = run_twofa_change(_twofa_item())

        self.assertFalse(result["ok"])
        self.assertNotIn("plan_check", result)
        plan_check.assert_not_called()
        # An ambiguous failure cannot start another remote change attempt.
        self.assertEqual(profile.close.call_count, 1)
        self.assertEqual(profile.cleanup.call_count, 1)

    def test_plan_check_failure_keeps_twofa_success(self):
        profile = Mock(provider="roxy")
        profile.driver = Mock()

        @contextmanager
        def proxy_context(*_args, **_kwargs):
            yield None, "direct"

        with (
            patch(
                "core.browser_twofa_change.db.get_account_by_email",
                return_value={"id": 7, "access_token": "old-token"},
            ),
            patch(
                "core.browser_twofa_change.preferred_account_proxy",
                side_effect=proxy_context,
            ),
            patch(
                "core.browser_twofa_change.open_browser_profile",
                return_value=profile,
            ),
            patch(
                "core.browser_twofa_change.change_twofa_in_browser",
                return_value={
                    "ok": True,
                    "email": "user@example.com",
                    "new_totp_secret": "NEWSERTOTSECRET",
                    "remote_disabled": True,
                    "access_token": "new-token",
                },
            ),
            patch("core.browser_twofa_change.db.update_account_access_token", return_value=True),
            patch("core.browser_twofa_change.db.update_account_2fa", return_value=True),
            patch(
                "core.plan_check_service.run_sync_plan_check",
                return_value={"accepted": False, "ok": False, "error": "boom"},
            ),
        ):
            result = run_twofa_change(_twofa_item())

        self.assertTrue(result["ok"])
        self.assertTrue(result["persisted"])
        self.assertFalse(result["plan_check"]["ok"])
        self.assertEqual(result["plan_check"]["error"], "boom")


class PasswordChangeLivePlanCheckTests(unittest.TestCase):
    def setUp(self):
        for target in (
            "core.browser_password_change.password_change_recovery.stage",
            "core.browser_password_change.password_change_recovery.discard",
        ):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _patches(self, profile, change_result):
        return (
            patch(
                "core.browser_password_change.db.get_account_by_email",
                return_value={"id": 7, "access_token": "old-token"},
            ),
            patch(
                "core.browser_password_change.preferred_account_proxy",
                side_effect=self._proxy_context(),
            ),
            patch(
                "core.browser_password_change.open_browser_profile",
                return_value=profile,
            ),
            patch(
                "core.browser_password_change.change_password_in_browser",
                return_value=change_result,
            ),
        )

    @staticmethod
    def _proxy_context():
        @contextmanager
        def proxy_context(*_args, **_kwargs):
            yield "http://proxy.example:8080", "rotating_proxy"

        return proxy_context

    def test_success_runs_plan_check_inside_open_browser_before_cleanup(self):
        events = []
        profile = Mock(provider="roxy")
        profile.driver = Mock()
        profile.close.side_effect = lambda: events.append("close")
        profile.cleanup.side_effect = lambda: events.append("cleanup")

        def fake_plan_check(**_kwargs):
            events.append("plan_check")
            return {
                "accepted": True,
                "ok": True,
                "current_plan_type": "plus",
                "plus_trial_eligible": None,
            }

        patches = self._patches(
            profile,
            {
                "ok": True,
                "email": "user@example.com",
                "mode": "post_login_password_reset",
                "access_token": "new-token",
            },
        )
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patch("core.browser_password_change.db.update_account_access_token", return_value=True),
            patch("core.browser_password_change.db.update_account_password", return_value=True),
            patch(
                "core.plan_check_service.run_sync_plan_check",
                side_effect=fake_plan_check,
            ) as plan_check,
        ):
            result = run_password_change(_password_item())

        self.assertTrue(result["ok"])
        self.assertTrue(result["plan_check"]["ok"])
        plan_check.assert_called_once()
        plan_kwargs = plan_check.call_args.kwargs
        self.assertEqual(plan_kwargs["trigger"], "password_change")
        self.assertIsNotNone(plan_kwargs["browser_transport"])
        self.assertEqual(events, ["plan_check", "close", "cleanup"])

    def test_failed_password_change_keeps_existing_codex_status(self):
        profile = Mock(provider="roxy")
        profile.driver = Mock()
        item = _password_item()
        patches = self._patches(profile, {"ok": False, "email": item.email, "error": "change failed"})
        with (
            patches[0], patches[1], patches[2], patches[3],
            patch("core.browser_password_change._PASSWORD_CHANGE_BROWSER_RESTART_ATTEMPTS", 1),
            patch("core.db.update_account_codex_status") as update,
        ):
            result = run_password_change(item, login_codex_after_change=True)

        self.assertFalse(result["ok"])
        self.assertEqual(result["codex"]["status"], "skipped")
        update.assert_not_called()

    def test_password_codex_progress_stays_running_until_follow_up_returns(self):
        profile = Mock(provider="roxy")
        profile.driver = Mock()
        updates = []
        patches = self._patches(profile, {
            "ok": True, "email": "user@example.com", "access_token": "new-token",
        })
        with (
            patches[0], patches[1], patches[2], patches[3],
            patch("core.browser_password_change.db.update_account_access_token", return_value=True),
            patch("core.browser_password_change.db.update_account_password", return_value=True),
            patch("core.plan_check_service.run_sync_plan_check", return_value={"accepted": True, "ok": True}),
            patch("core.personal_info_codex.run_personal_info_codex_and_record", return_value={"status": "success", "ok": True}),
        ):
            run_password_change(
                _password_item(), login_codex_after_change=True,
                progress_callback=lambda _index, update: updates.append(update), progress_index=0,
            )
        codex_update = next(update for update in updates if update.get("codex"))
        self.assertEqual(codex_update["status"], "running")
        self.assertEqual(codex_update["codex"]["status"], "running")

    def test_codex_exception_preserves_password_success_and_non_retryable_result(self):
        profile = Mock(provider="roxy")
        profile.driver = Mock()
        item = _password_item()
        patches = self._patches(profile, {"ok": True, "email": item.email})
        with (
            patches[0], patches[1], patches[2], patches[3] as change,
            patch("core.browser_password_change.db.update_account_password", return_value=True),
            patch("core.personal_info_codex.run_personal_info_codex_and_record", side_effect=RuntimeError("NEWPW-123")),
            patch("core.personal_info_codex.record_personal_info_codex") as record,
            patch("core.browser_password_change.password_change_recovery.discard") as discard,
        ):
            result = run_password_change(item, login_codex_after_change=True)

        self.assertTrue(result["ok"])
        self.assertTrue(result["persisted"])
        self.assertFalse(result["retryable"])
        self.assertEqual(result["codex"]["status"], "failed")
        self.assertNotIn(item.new_password, str(result))
        change.assert_called_once()
        discard.assert_called_once_with(7)
        record.assert_called_once_with(item.email, result["codex"])
        profile.close.assert_called_once()

    def test_failed_persistence_keeps_recovery_and_skips_codex(self):
        profile = Mock(provider="roxy")
        profile.driver = Mock()
        item = _password_item()
        patches = self._patches(profile, {"ok": True, "email": item.email})
        with (
            patches[0], patches[1], patches[2], patches[3],
            patch("core.browser_password_change.db.update_account_password", side_effect=RuntimeError("NEWPW-123")),
            patch("core.personal_info_codex.run_personal_info_codex_and_record") as codex,
            patch("core.browser_password_change.password_change_recovery.discard") as discard,
        ):
            result = run_password_change(item, login_codex_after_change=True)

        self.assertTrue(result["ok"])
        self.assertFalse(result["persisted"])
        self.assertFalse(result["retryable"])
        self.assertEqual(result["codex"]["status"], "skipped")
        self.assertNotIn(item.new_password, str(result))
        discard.assert_not_called()
        codex.assert_not_called()

    def test_token_persistence_exception_redacts_access_token(self):
        profile = Mock(provider="roxy")
        profile.driver = Mock()
        patches = self._patches(profile, {
            "ok": True, "email": "user@example.com", "access_token": "TOKENVALUE",
        })
        with (
            patches[0], patches[1], patches[2], patches[3],
            patch("core.browser_password_change.db.update_account_access_token", side_effect=RuntimeError("cannot save TOKENVALUE")),
            patch("core.browser_password_change.db.update_account_password", return_value=True),
            patch("core.plan_check_service.run_sync_plan_check", return_value={"accepted": True, "ok": True}),
        ):
            result = run_password_change(_password_item())
        self.assertNotIn("TOKENVALUE", str(result))

    def test_failure_skips_plan_check_and_closes_browser_immediately(self):
        profile = Mock(provider="roxy")
        profile.driver = Mock()

        patches = self._patches(
            profile,
            {
                "ok": False,
                "email": "user@example.com",
                "mode": "post_login_password_reset",
                "error": "challenge failed",
            },
        )
        with (
            patches[0],
            patches[1],
            patches[2],
            patches[3],
            patch(
                "core.plan_check_service.run_sync_plan_check",
            ) as plan_check,
        ):
            result = run_password_change(_password_item())

        self.assertFalse(result["ok"])
        self.assertNotIn("plan_check", result)
        plan_check.assert_not_called()
        # Mỗi attempt thất bại phải tự dọn browser ngay, không giữ để check plan.
        self.assertEqual(profile.close.call_count, 3)
        self.assertEqual(profile.cleanup.call_count, 3)


if __name__ == "__main__":
    unittest.main()

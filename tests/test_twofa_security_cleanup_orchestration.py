"""Offline orchestration contracts for mandatory post-2FA browser cleanup."""
from __future__ import annotations

import socket
import unittest
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import twofa_change_cleanup
from core.account_security import TwofaChangeInput
from core.browser_twofa_change import run_twofa_change
from webui.personal_info_results import _result_succeeded


class TwofaCleanupOrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.claim_owner_id = None
        self.item = TwofaChangeInput("owner@example.invalid", "password", "OLDTOTP")
        self.driver = Mock()
        self.profile = SimpleNamespace(
            provider="roxy",
            driver=self.driver,
            close=Mock(side_effect=lambda: self.events.append("close")),
            cleanup=Mock(side_effect=lambda: self.events.append("profile_cleanup")),
        )
        network = patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network"))
        self.network = network.start()
        self.addCleanup(network.stop)
        self.addCleanup(self.network.assert_not_called)

    @contextmanager
    def _proxy(self, *_args, **_kwargs):
        try:
            yield None, "direct"
        finally:
            self.events.append("proxy_release")

    def _run(self, *, account=None, cleanup_result=None, cleanup_effect=None,
             persist_twofa=True, persist_token=True, with_codex=True):
        account = account or {"id": 7, "email": self.item.email, "access_token": "old-token"}
        cleanup_result = cleanup_result or {
            "status": "complete", "passkeys_removed": True,
            "logout_all_confirmed": True, "removed_count": 1,
            "error": None, "retryable": False,
        }

        def rotate(*_args, **_kwargs):
            self.events.append("rotate")
            return {"ok": True, "remote_disabled": True, "new_totp_secret": "NEWTOTP",
                    "access_token": "fresh-token" if persist_token else "", "email": self.item.email}

        def persist(*_args, **kwargs):
            self.events.append("persist")
            self.assertEqual(kwargs.get("totp_secret"), "NEWTOTP")
            self.assertEqual(kwargs.get("security_cleanup", {}).get("status"), "pending")
            owner = kwargs.get("claim_owner_id")
            self.assertIsInstance(owner, str)
            self.assertEqual(uuid.UUID(owner).hex, owner)
            self.claim_owner_id = owner
            return persist_twofa and bool(kwargs.get("access_token"))

        def post_auth(**_kwargs):
            self.events.append("post_auth")

        def clean(*args, **kwargs):
            self.events.append("security_cleanup")
            self.assertIs(args[0], self.driver)
            self.assertEqual(kwargs["expected_email"], self.item.email)
            self.assertEqual(kwargs["totp_secret"], "NEWTOTP")
            if cleanup_effect:
                return cleanup_effect(*args, **kwargs)
            if cleanup_result.get("status") in {"complete", "uncertain"}:
                facts = {"passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 0}
                for count in range(cleanup_result.get("removed_count", 0)):
                    kwargs["checkpoint"]("passkey_submitted", {**facts, "removed_count": count})
                    kwargs["checkpoint"]("pending", {**facts, "removed_count": count + 1})
                facts = {**facts, "passkeys_removed": True, "removed_count": cleanup_result["removed_count"]}
                kwargs["checkpoint"]("passkeys_removed", facts)
                kwargs["checkpoint"]("logout_submitted", facts)
                if cleanup_result["status"] == "complete":
                    kwargs["checkpoint"]("complete", cleanup_result)
            return dict(cleanup_result)

        patches = (
            patch("core.browser_twofa_change.db.get_account_by_email", return_value=account),
            patch("core.browser_twofa_change.preferred_account_proxy", side_effect=self._proxy),
            patch("core.browser_twofa_change.configured_browser_profile_provider", return_value="roxy"),
            patch("core.browser_twofa_change.open_browser_profile", return_value=self.profile),
            patch("core.browser_twofa_change.change_twofa_in_browser", side_effect=rotate),
            patch("core.browser_twofa_change.db.update_account_access_token", return_value=persist_token),
            patch("core.browser_twofa_change.db.update_account_2fa", side_effect=persist),
            patch("core.twofa_change_post_auth.run_twofa_post_auth", side_effect=post_auth),
            patch("core.browser_twofa_change.security_cleanup"),
            patch("core.twofa_change_cleanup.db.update_twofa_security_cleanup", return_value=True),
            patch("core.twofa_change_cleanup.db.complete_twofa_security_cleanup", return_value=True),
            patch("core.personal_info_codex.verify_live_identity", return_value=None),
            patch("core.twofa_change_cleanup.ensure_browser_identity", return_value="fresh-token"),
            patch("core.browser_twofa_change.db.claim_twofa_change", return_value={
                "account_id": 7, "created": False, "generation": "rotation-generation",
                "access_token": "old-token",
            }),
            patch("core.twofa_change_cleanup.db.release_twofa_security_cleanup_claim", return_value=True),
            patch("core.twofa_change_cleanup.db.claim_twofa_security_cleanup", side_effect=AssertionError(
                "run_cleanup must use the caller's existing claim"
            )),
            patch("core.twofa_change_cleanup.db.owns_twofa_security_cleanup_claim", return_value=True),
        )
        from contextlib import ExitStack
        with ExitStack() as stack:
            mocks = [stack.enter_context(p) for p in patches]
            mocks[8].run_twofa_security_cleanup.side_effect = clean
            result = run_twofa_change(self.item, login_codex_after_change=with_codex)
        return result, mocks

    def test_cleanup_is_mandatory_and_runs_after_post_auth_before_profile_close(self):
        result, mocks = self._run()
        self.assertTrue(result["ok"])
        self.assertTrue(result["security_cleanup_required"])
        mocks[15].assert_not_called()
        mocks[16].assert_called_once_with(
            7, owner_id=self.claim_owner_id, stage="pending", email=self.item.email,
            totp_secret="NEWTOTP", generation="rotation-generation", removed_count=0,
        )
        for call in mocks[9].call_args_list + mocks[10].call_args_list:
            self.assertEqual(call.kwargs["claim_owner_id"], self.claim_owner_id)
        self.assertTrue(result["security_cleanup"]["passkeys_removed"])
        self.assertTrue(result["security_cleanup"]["logout_all_confirmed"])
        self.assertEqual(self.events, ["rotate", "persist", "post_auth", "security_cleanup", "close", "profile_cleanup", "proxy_release"])

    def test_unsaved_new_token_defers_logout_and_remains_retryable(self):
        result, mocks = self._run(persist_token=False)
        self.assertFalse(result["ok"])
        self.assertFalse(result["access_token_saved"])
        self.assertFalse(result["retryable"])
        self.assertNotIn("security_cleanup", result)
        mocks[10].assert_not_called()
        self.assertNotIn("security_cleanup", self.events)

    def test_cleanup_failure_keeps_saved_totp_and_is_partial_not_success(self):
        result, _ = self._run(cleanup_result={
            "status": "failed", "passkeys_removed": False, "logout_all_confirmed": False,
            "removed_count": 0, "error": "Không thể xóa passkey", "retryable": True,
        })
        self.assertFalse(result["ok"])
        self.assertTrue(result["persisted"])
        self.assertTrue(result["twofa_updated"])
        self.assertEqual(result["security_cleanup"]["status"], "failed")
        self.assertTrue(result["retryable"])

    def test_uncertain_cleanup_cannot_retry_the_totp_change(self):
        result, _ = self._run(cleanup_result={
            "status": "uncertain", "passkeys_removed": True, "logout_all_confirmed": False,
            "removed_count": 1, "error": "Không rõ kết quả đăng xuất", "retryable": False,
        })
        self.assertFalse(result["ok"])
        self.assertFalse(result["retryable"])
        self.assertEqual(result["security_cleanup"]["status"], "uncertain")

    def test_missing_totp_persistence_stops_post_auth_and_security_cleanup(self):
        result, _ = self._run(persist_twofa=False)
        self.assertFalse(result["ok"])
        self.assertFalse(result["retryable"])
        self.assertNotIn("post_auth", self.events)
        self.assertNotIn("security_cleanup", self.events)

    def test_completed_cleanup_only_result_still_marks_rotation_skipped(self):
        account = {
            "id": 7, "email": self.item.email,
            "twofa_status": "active", "totp_secret": "NEWTOTP",
            "twofa_security_cleanup": {
                "status": "complete", "passkeys_removed": True,
                "logout_all_confirmed": True, "access_token_saved": True,
                "removed_count": 0,
            },
        }
        with (
            patch("core.browser_twofa_change.db.get_account_by_email", return_value=account),
            patch("core.browser_twofa_change.change_twofa_in_browser") as rotate,
            patch("core.browser_twofa_change.open_browser_profile") as open_profile,
        ):
            result = run_twofa_change(self.item, cleanup_only=True)

        self.assertTrue(result["ok"])
        self.assertIs(result["rotation_skipped"], True)
        rotate.assert_not_called()
        open_profile.assert_not_called()

    def test_resume_cleanup_uses_saved_new_totp_without_rotation_or_codex(self):
        account = {
            "id": 7, "email": self.item.email, "access_token": "old-token",
            "twofa_status": "active", "totp_secret": "NEWTOTP",
            "registration_password": "password",
            "twofa_generation": "rotation-generation",
            "twofa_security_cleanup": {"status": "pending", "removed_count": 0, "access_token_saved": True},
        }
        def claim(_account_id, *, stage, owner_id, expected_email, expected_totp_secret,
                  expected_generation, expected_removed_count):
            self.events.append("claim")
            self.assertEqual(stage, "pending")
            self.assertEqual(expected_email, self.item.email)
            self.assertEqual(expected_totp_secret, "NEWTOTP")
            self.assertEqual(expected_generation, "rotation-generation")
            self.assertEqual(expected_removed_count, 0)
            self.claim_owner_id = owner_id
            return self.claim_owner_id

        def open_profile(**_kwargs):
            self.events.append("open")
            return self.profile

        with (
            patch("core.browser_twofa_change.db.get_account_by_email", return_value=account),
            patch("core.browser_twofa_change.preferred_account_proxy", side_effect=self._proxy),
            patch("core.browser_twofa_change.configured_browser_profile_provider", return_value="roxy"),
            patch("core.browser_twofa_change.open_browser_profile", side_effect=open_profile),
            patch("core.browser_twofa_change.change_twofa_in_browser") as rotate,
            patch("core.browser_twofa_login._login_existing_account", return_value={"accessToken": "new-session", "user": {"email": self.item.email}}) as login,
            patch("core.personal_info_codex.verify_live_identity", return_value=None),
            patch("core.twofa_change_post_auth.run_twofa_post_auth") as post,
            patch("core.browser_twofa_change.security_cleanup") as cleanup_module,
            patch("core.twofa_change_cleanup.db.claim_twofa_security_cleanup", side_effect=claim) as acquire,
            patch("core.twofa_change_cleanup.db.owns_twofa_security_cleanup_claim", return_value=True) as owns,
            patch("core.twofa_change_cleanup.db.update_twofa_security_cleanup", return_value=True) as update,
            patch("core.twofa_change_cleanup.db.complete_twofa_security_cleanup", return_value=True) as complete,
            patch("core.twofa_change_cleanup.ensure_browser_identity", return_value="old-token"),
        ):
            clean = cleanup_module.run_twofa_security_cleanup
            def complete_cleanup(_driver, **kwargs):
                outcome = {
                    "status": "complete", "passkeys_removed": True, "logout_all_confirmed": True,
                    "removed_count": 0, "error": None, "retryable": False,
                }
                kwargs["checkpoint"]("passkeys_removed", {**outcome, "logout_all_confirmed": False})
                kwargs["checkpoint"]("logout_submitted", {**outcome, "logout_all_confirmed": False})
                kwargs["checkpoint"]("complete", outcome)
                return outcome
            clean.side_effect = complete_cleanup
            result = run_twofa_change(self.item, login_codex_after_change=True)
        self.assertTrue(result["ok"])
        self.assertIs(result["rotation_skipped"], True)
        rotate.assert_not_called()
        post.assert_not_called()
        login.assert_not_called()
        acquire.assert_called_once()
        owns.assert_called_once_with(
            7, owner_id=self.claim_owner_id, stage="pending", email=self.item.email,
            totp_secret="NEWTOTP", generation="rotation-generation", removed_count=0,
        )
        self.assertLess(self.events.index("claim"), self.events.index("open"))
        for call in update.call_args_list + complete.call_args_list:
            self.assertEqual(call.kwargs["claim_owner_id"], self.claim_owner_id)
        self.assertEqual(clean.call_args.kwargs["totp_secret"], "NEWTOTP")

    def test_resume_does_not_open_profile_when_claim_is_denied(self):
        open_profile = Mock()
        with (
            patch("core.twofa_change_cleanup.db.claim_twofa_security_cleanup", return_value=None) as claim,
            patch("core.twofa_change_cleanup.ensure_browser_identity") as identity,
        ):
            result = twofa_change_cleanup.resume_cleanup(
                account_id=7, item=self.item, totp_secret="NEWTOTP", access_token="old-token",
                stage="pending", previous={"status": "pending", "removed_count": 0},
                claim_owner_id=uuid.uuid4().hex, generation="rotation-generation",
                proxy_lane_id=None, progress_callback=None, progress_index=None,
                preferred_proxy=self._proxy, configured_provider=lambda: "roxy",
                open_profile=open_profile, cleanup_runner=Mock(),
            )
        claim.assert_called_once()
        open_profile.assert_not_called()
        identity.assert_not_called()
        self.assertFalse(result["ok"])

    def test_resume_never_claims_an_unsaved_token_was_saved(self):
        for saved in (False, None, True):
            with self.subTest(saved=saved):
                previous = {"status": "passkeys_removed", "removed_count": 2}
                if saved is not None:
                    previous["access_token_saved"] = saved

                def cleanup_runner(_driver, **kwargs):
                    outcome = {
                        "status": "complete", "passkeys_removed": True,
                        "logout_all_confirmed": True, "removed_count": 0,
                    }
                    kwargs["checkpoint"]("logout_submitted", {**outcome, "logout_all_confirmed": False})
                    kwargs["checkpoint"]("complete", outcome)
                    return outcome

                owner = uuid.uuid4().hex
                with (
                    patch("core.twofa_change_cleanup.ensure_browser_identity", return_value="old-token" if saved else "new-token"),
                    patch("core.twofa_change_cleanup.db.claim_twofa_security_cleanup", return_value=owner) as claim,
                    patch("core.twofa_change_cleanup.db.owns_twofa_security_cleanup_claim", return_value=True) as owns,
                    patch("core.twofa_change_cleanup.db.release_twofa_security_cleanup_claim", return_value=True),
                    patch("core.twofa_change_cleanup.db.update_twofa_security_cleanup", return_value=True),
                    patch("core.twofa_change_cleanup.db.complete_twofa_security_cleanup", return_value=True),
                    patch("core.twofa_change_cleanup.db.save_twofa_cleanup_access_token", return_value=False) as save_token,
                ):
                    result = twofa_change_cleanup.resume_cleanup(
                        account_id=7, item=self.item, totp_secret="NEWTOTP", access_token="old-token",
                        stage="passkeys_removed", previous=previous, claim_owner_id=owner,
                        generation="rotation-generation", proxy_lane_id=None,
                        progress_callback=None, progress_index=None, preferred_proxy=self._proxy,
                        configured_provider=lambda: "roxy", open_profile=lambda: self.profile,
                        cleanup_runner=cleanup_runner,
                    )
                claim.assert_called_once()
                owns.assert_called_once_with(
                    7, owner_id=owner, stage="passkeys_removed", email=self.item.email,
                    totp_secret="NEWTOTP", generation="rotation-generation", removed_count=2,
                )
                if saved is not True:
                    save_token.assert_called_once_with(
                        7, access_token="new-token", expected_access_token="old-token", claim_owner_id=owner,
                        expected_email=self.item.email, expected_totp_secret="NEWTOTP",
                        expected_generation="rotation-generation",
                    )
                else:
                    save_token.assert_not_called()
                self.assertIs(result["access_token_saved"], saved is True)
                self.assertIs(result["ok"], saved is True)
                self.assertIs(_result_succeeded(result), saved is True)
                self.assertEqual(result["security_cleanup"]["removed_count"], 2)

    def test_cleanup_count_tracks_durable_progress_across_resume(self):
        checkpoints = []

        def save_checkpoint(_account_id, *, status, **facts):
            checkpoints.append((status, facts))
            return True

        def cleanup_runner(_driver, **kwargs):
            kwargs["checkpoint"]("passkey_submitted", {
                "passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 0,
            })
            kwargs["checkpoint"]("pending", {
                "passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 1,
            })
            return {
                "status": "failed", "passkeys_removed": False, "logout_all_confirmed": False,
                "removed_count": 0, "retryable": True,
            }

        owner = uuid.uuid4().hex
        with (
            patch("core.twofa_change_cleanup.ensure_browser_identity", return_value="old-token"),
            patch("core.twofa_change_cleanup.db.claim_twofa_security_cleanup") as claim,
            patch("core.twofa_change_cleanup.db.owns_twofa_security_cleanup_claim", return_value=True) as owns,
            patch("core.twofa_change_cleanup.db.release_twofa_security_cleanup_claim", return_value=True) as release,
            patch("core.twofa_change_cleanup.db.update_twofa_security_cleanup", side_effect=save_checkpoint),
        ):
            result = twofa_change_cleanup.run_cleanup(
                self.driver, account_id=7, email=self.item.email, password=self.item.password,
                totp_secret="NEWTOTP", access_token="old-token", stage="pending", removed_count=2,
                claim_owner_id=owner, generation="rotation-generation", cleanup_runner=cleanup_runner,
            )
        claim.assert_not_called()
        owns.assert_called_once_with(
            7, owner_id=owner, stage="pending", email=self.item.email,
            totp_secret="NEWTOTP", generation="rotation-generation", removed_count=2,
        )
        release.assert_called_once_with(
            7, owner_id=owner, expected_email=self.item.email,
            expected_totp_secret="NEWTOTP", expected_generation="rotation-generation",
        )
        self.assertEqual([stage for stage, _ in checkpoints], ["passkey_submitted", "pending"])
        self.assertTrue(all(facts["claim_owner_id"] == owner for _, facts in checkpoints))
        self.assertEqual(checkpoints[-1][1]["removed_count"], 3)
        self.assertEqual(result["removed_count"], 3)

    def test_submitted_checkpoint_on_restart_never_repeats_sensitive_work(self):
        account = {
            "id": 7, "email": self.item.email, "twofa_status": "active", "totp_secret": "NEWTOTP",
            "twofa_security_cleanup": {"status": "logout_submitted", "passkeys_removed": True},
        }
        with (
            patch("core.browser_twofa_change.db.get_account_by_email", return_value=account),
            patch("core.browser_twofa_change.open_browser_profile") as open_profile,
            patch("core.browser_twofa_change.change_twofa_in_browser") as rotate,
            patch("core.browser_twofa_change.preferred_account_proxy", side_effect=AssertionError("unexpected proxy")),
        ):
            result = run_twofa_change(self.item)
        self.assertFalse(result["ok"])
        self.assertFalse(result["retryable"])
        self.assertEqual(result["security_cleanup"]["status"], "uncertain")
        open_profile.assert_not_called()
        rotate.assert_not_called()


if __name__ == "__main__":
    unittest.main()

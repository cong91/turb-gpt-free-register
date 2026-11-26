"""Durable cleanup orchestration contracts in guarded child processes."""
from __future__ import annotations

import logging
from contextlib import ExitStack, contextmanager, nullcontext
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_twofa_cleanup_claim_durable import (
    _EMAIL,
    _NEW_SECRET,
    _NEW_TOKEN,
    _OLD_SECRET,
    _OLD_TOKEN,
    TwofaCleanupClaimDurableTests,
    _DurableClaimContracts,
    _isolated_contract,
    db,
)


_SENTINEL = "PRIVATE-DETAIL"


class _DurableClaimOrchestrationContracts(_DurableClaimContracts):
    """Executed by the harness only after its isolation guards are active."""

    def _load_orchestration(self):
        from core import browser_twofa_change, twofa_change_cleanup
        from core.account_security import TwofaChangeInput

        self.browser_twofa_change = browser_twofa_change
        self.cleanup = twofa_change_cleanup
        self.twofa_input = TwofaChangeInput

    def _run_cleanup(self, runner, *, owner: str = "owner", stage: str = "pending"):
        account = db.get_account(self.account_id)
        generation = self._generations[self.account_id]
        previous = account["twofa_security_cleanup"]
        self.assertEqual(db.claim_twofa_security_cleanup(
            self.account_id,
            stage=stage,
            owner_id=owner,
            expected_email=account["email"],
            expected_totp_secret=_NEW_SECRET,
            expected_generation=generation,
            expected_removed_count=previous["removed_count"],
        ), owner)
        return self.cleanup.run_cleanup(
            None,
            account_id=self.account_id,
            email=_EMAIL,
            password="synthetic-password",
            totp_secret=_NEW_SECRET,
            access_token=_OLD_TOKEN,
            stage=stage,
            claim_owner_id=owner,
            generation=generation,
            cleanup_runner=runner,
        )

    def _assert_uncertain_submission_blocks_retry(self, submitted_stage: str):
        self._load_orchestration()
        calls = []

        def submitted_then_failed(_driver, *, checkpoint, **_kwargs):
            removed = submitted_stage == "logout_submitted"
            facts = {"passkeys_removed": removed, "logout_all_confirmed": False, "removed_count": 0}
            if removed:
                checkpoint("passkeys_removed", facts)
            calls.append("submit")
            checkpoint(submitted_stage, facts)
            raise RuntimeError("synthetic confirmation lost")

        with (
            patch.object(self.cleanup, "ensure_browser_identity", return_value=_OLD_TOKEN),
            patch.object(self.browser_twofa_change, "preferred_account_proxy") as preferred_proxy,
            patch.object(self.browser_twofa_change, "open_browser_profile") as open_profile,
            patch.object(self.browser_twofa_change, "change_twofa_in_browser") as rotate,
            patch.object(self.browser_twofa_change.security_cleanup, "run_twofa_security_cleanup") as retry_runner,
        ):
            first = self._run_cleanup(submitted_then_failed)
            retry = self.browser_twofa_change.run_twofa_change(
                self.twofa_input(_EMAIL, "synthetic-password", _OLD_SECRET)
            )
        self.assertEqual(calls, ["submit"])
        self.assertEqual(first["status"], "uncertain")
        self.assertFalse(first["retryable"])
        self.assertFalse(retry["ok"])
        self.assertTrue(retry["rotation_skipped"])
        self.assertEqual(retry["security_cleanup"]["status"], "uncertain")
        self.assertFalse(retry["retryable"])
        preferred_proxy.assert_not_called()
        open_profile.assert_not_called()
        rotate.assert_not_called()
        retry_runner.assert_not_called()
        row, claim = self._state()
        self.assertIn(row["twofa_security_cleanup"]["status"], {submitted_stage, "uncertain"})
        self.assertEqual(row["totp_secret"], _NEW_SECRET)
        self.assertEqual(row["access_token"], "" if submitted_stage == "logout_submitted" else _OLD_TOKEN)
        if submitted_stage == "logout_submitted":
            self.assertTrue(row["token_expired"])
        self.assertTrue(claim)
        self.assertFalse(self._release_claim(owner="different-owner"))
        self.assertFalse(self._release_claim(owner="owner"))
        self.assertEqual(self._state(), (row, claim))

    def test_uncertain_passkey_submission_never_retries_destructive_work(self):
        self._assert_uncertain_submission_blocks_retry("passkey_submitted")

    def test_uncertain_logout_submission_never_retries_destructive_work(self):
        self._assert_uncertain_submission_blocks_retry("logout_submitted")

    def test_confirmed_cleanup_completes_and_clears_its_claim(self):
        self._load_orchestration()

        def completed_cleanup(_driver, *, checkpoint, **_kwargs):
            facts = {"passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 0}
            checkpoint("passkey_submitted", facts)
            facts = {**facts, "removed_count": 1}
            checkpoint("pending", facts)
            facts = {**facts, "passkeys_removed": True}
            checkpoint("passkeys_removed", facts)
            checkpoint("logout_submitted", facts)
            facts = {**facts, "logout_all_confirmed": True}
            checkpoint("complete", facts)
            return {"status": "complete", **facts, "retryable": False}

        with patch.object(self.cleanup, "ensure_browser_identity", return_value=_OLD_TOKEN):
            result = self._run_cleanup(completed_cleanup)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["removed_count"], 1)
        self.assertFalse(result["retryable"])
        row, claimed = self._state()
        self.assertFalse(claimed)
        self.assertEqual(row["twofa_security_cleanup"]["status"], "complete")
        self.assertEqual(row["twofa_security_cleanup"]["removed_count"], 1)
        self.assertEqual(row["access_token"], "")

    def test_non_owner_cannot_enter_cleanup_while_another_claim_is_active(self):
        self._load_orchestration()
        self._claim(owner="active-owner")
        before = self._state()
        runner = Mock(return_value={
            "status": "failed", "passkeys_removed": False, "logout_all_confirmed": False,
            "removed_count": 0, "retryable": True,
        })
        with patch.object(self.cleanup, "ensure_browser_identity", return_value=_OLD_TOKEN) as identify:
            result = self.cleanup.run_cleanup(
                None, account_id=self.account_id, email=_EMAIL, password="synthetic-password",
                totp_secret=_NEW_SECRET, access_token=_OLD_TOKEN, stage="pending",
                claim_owner_id="different-owner", generation=self._generations[self.account_id],
                cleanup_runner=runner,
            )
        self.assertNotEqual(result["status"], "complete")
        identify.assert_not_called()
        runner.assert_not_called()
        self.assertEqual(self._state(), before)

    def test_active_cleanup_blocks_a_retry_before_it_opens_a_browser(self):
        self._load_orchestration()
        observed = {}
        retry_runner = Mock(side_effect=AssertionError("competing cleanup must not start"))
        retry_profile = Mock(side_effect=AssertionError("competing browser must not open"))
        item = self.twofa_input(_EMAIL, "synthetic-password", _OLD_SECRET)

        def held_runner(_driver, **_kwargs):
            observed["retry"] = self.cleanup.resume_cleanup(
                account_id=self.account_id, item=item, totp_secret=_NEW_SECRET, access_token=_OLD_TOKEN,
                stage="pending", previous=db.get_account(self.account_id)["twofa_security_cleanup"],
                proxy_lane_id=None, progress_callback=None, progress_index=None,
                preferred_proxy=lambda *_args, **_kwargs: nullcontext((None, "direct")),
                configured_provider=lambda: "fixture", open_profile=retry_profile,
                cleanup_runner=retry_runner, claim_owner_id="competing-retry",
                generation=self._generations[self.account_id],
            )
            return {
                "status": "failed", "passkeys_removed": False, "logout_all_confirmed": False,
                "removed_count": 0, "retryable": True,
            }

        with patch.object(self.cleanup, "ensure_browser_identity", return_value=_OLD_TOKEN):
            result = self._run_cleanup(held_runner, owner="active-worker")
        self.assertEqual(result["status"], "failed")
        self.assertFalse(observed["retry"]["ok"])
        self.assertFalse(observed["retry"]["retryable"])
        retry_profile.assert_not_called()
        retry_runner.assert_not_called()

    def _assert_pre_cleanup_failure_contract(self, failure: str, *, release_fails: bool = False):
        self._load_orchestration()
        sensitive_url = "https://fixture.invalid/private?token=synthetic-url-secret"
        error = RuntimeError(f"{_SENTINEL} {_NEW_SECRET} {sensitive_url}")
        identify = Mock(side_effect=error) if failure == "identity" else Mock(return_value=_NEW_TOKEN)
        save_token = Mock(side_effect=error) if failure == "save_raises" else Mock(return_value=False)
        runner = Mock(side_effect=AssertionError("cleanup must not start"))
        profile = SimpleNamespace(provider="fixture", driver=object(), close=Mock(), cleanup=Mock())
        item = self.twofa_input(_EMAIL, "synthetic-password", _OLD_SECRET)
        before, _ = self._state()
        logs = StringIO()

        with (
            patch.object(self.cleanup, "ensure_browser_identity", identify),
            patch.object(self.cleanup.db, "save_twofa_cleanup_access_token", save_token),
            patch.object(self.cleanup.db, "release_twofa_security_cleanup_claim", return_value=False)
            if release_fails else nullcontext(),
            patch.object(self.browser_twofa_change, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
            patch.object(self.browser_twofa_change, "open_browser_profile", return_value=profile),
            patch.object(self.browser_twofa_change, "change_twofa_in_browser") as rotate,
            patch.object(self.browser_twofa_change.security_cleanup, "run_twofa_security_cleanup", runner),
            patch.object(logging.getLogger(), "handlers", [logging.StreamHandler(logs)]),
            patch.object(logging.getLogger(), "level", logging.DEBUG),
        ):
            result = self._run_cleanup(runner)
            row, claimed = self._state()
            retry = None if release_fails else self.browser_twofa_change.run_twofa_change(item, cleanup_only=True)
            retry_row, retry_claimed = self._state()

        self.assertEqual(identify.call_count, 1 if release_fails else 2)
        if failure == "identity":
            save_token.assert_not_called()
        else:
            self.assertEqual(save_token.call_count, 1 if release_fails else 2)
        runner.assert_not_called()
        rotate.assert_not_called()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["retryable"], not release_fails)
        self.assertEqual(claimed, release_fails)
        self.assertEqual(row["twofa_security_cleanup"], before["twofa_security_cleanup"])
        self.assertEqual(row["totp_secret"], _NEW_SECRET)
        self.assertEqual(row["access_token"], _OLD_TOKEN)
        self.assertEqual(retry_claimed, release_fails)
        self.assertEqual(retry_row["twofa_security_cleanup"], before["twofa_security_cleanup"])
        self.assertEqual(retry_row["totp_secret"], _NEW_SECRET)
        self.assertEqual(retry_row["access_token"], _OLD_TOKEN)
        if release_fails:
            self.assertTrue(db.owns_twofa_security_cleanup_claim(
                self.account_id, owner_id="owner", stage="pending", email=_EMAIL,
                totp_secret=_NEW_SECRET, generation=self._generations[self.account_id], removed_count=0,
            ))
        else:
            self.assertFalse(retry["ok"])
            self.assertTrue(retry["rotation_skipped"])
            self.assertTrue(retry["retryable"])
            self.assertEqual(retry["security_cleanup"]["status"], "failed")
            self.assertTrue(retry["security_cleanup"]["retryable"])
        for secret in (_SENTINEL, sensitive_url, "synthetic-url-secret", "synthetic-password",
                       _OLD_SECRET, _NEW_SECRET, _OLD_TOKEN, _NEW_TOKEN):
            self.assertNotIn(secret, str(result))
            self.assertNotIn(secret, str(retry))
            self.assertNotIn(secret, logs.getvalue())
        diagnostic = "browser_session_verification_failed" if failure == "identity" else "access_token_not_saved"
        self.assertEqual(result["diagnostic_code"], diagnostic)
        if retry is not None:
            self.assertEqual(retry["diagnostic_code"], diagnostic)
            self.assertEqual(retry["security_cleanup"]["diagnostic_code"], diagnostic)

    def test_browser_identity_exception_has_safe_diagnostic_and_releases_claim(self):
        self._assert_pre_cleanup_failure_contract("identity")

    def test_token_save_false_has_safe_diagnostic_and_releases_claim(self):
        self._assert_pre_cleanup_failure_contract("save_false")

    def test_token_save_exception_has_safe_diagnostic_and_releases_claim(self):
        self._assert_pre_cleanup_failure_contract("save_raises")

    def test_browser_identity_failure_is_not_retryable_if_claim_release_fails(self):
        self._assert_pre_cleanup_failure_contract("identity", release_fails=True)

    def test_token_save_failure_is_not_retryable_if_claim_release_fails(self):
        self._assert_pre_cleanup_failure_contract("save_false", release_fails=True)

    def test_safe_failure_releases_claim_for_another_owner(self):
        self._load_orchestration()
        runner = Mock(return_value={
            "status": "failed", "passkeys_removed": False, "logout_all_confirmed": False,
            "removed_count": 0, "retryable": True,
        })
        with patch.object(self.cleanup, "ensure_browser_identity", return_value=_OLD_TOKEN):
            result = self._run_cleanup(runner)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["retryable"])
        self.assertFalse(self._state()[1])
        account = db.get_account(self.account_id)
        self.assertEqual(db.claim_twofa_security_cleanup(
            self.account_id, stage="pending", owner_id="retry",
            expected_email=account["email"], expected_totp_secret=_NEW_SECRET,
            expected_generation=self._generations[self.account_id], expected_removed_count=0,
        ), "retry")

    def test_retry_profile_start_failure_releases_safe_claim(self):
        self._load_orchestration()
        item = self.twofa_input(_EMAIL, "synthetic-password", _OLD_SECRET)
        runner = Mock(side_effect=AssertionError("cleanup must not start"))

        def fail_profile():
            raise RuntimeError("synthetic browser startup failure")

        result = self.cleanup.resume_cleanup(
            account_id=self.account_id, item=item, totp_secret=_NEW_SECRET, access_token=_OLD_TOKEN,
            stage="pending", previous={"status": "pending", "removed_count": 0, "access_token_saved": True},
            proxy_lane_id=None, progress_callback=None, progress_index=None,
            preferred_proxy=lambda *_args, **_kwargs: nullcontext((None, "direct")),
            configured_provider=lambda: "fixture", open_profile=fail_profile,
            cleanup_runner=runner, claim_owner_id="retry-owner",
            generation=self._generations[self.account_id],
        )

        runner.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertTrue(result["rotation_skipped"])
        self.assertTrue(result["retryable"])
        self.assertEqual(result["security_cleanup"]["status"], "failed")
        self.assertTrue(result["security_cleanup"]["retryable"])
        self.assertEqual(result["diagnostic_code"], "browser_profile_open_failed")
        self.assertFalse(self._state()[1])
        account = db.get_account(self.account_id)
        self.assertEqual(db.claim_twofa_security_cleanup(
            self.account_id, stage="pending", owner_id="next",
            expected_email=account["email"], expected_totp_secret=_NEW_SECRET,
            expected_generation=self._generations[self.account_id], expected_removed_count=0,
        ), "next")

    def test_resume_profile_error_is_reported_safely_without_rotation(self):
        self._load_orchestration()
        from core.roxybrowser_client import RoxyOpenError

        item = self.twofa_input(_EMAIL, "synthetic-password", _OLD_SECRET)
        runner = Mock(side_effect=AssertionError("cleanup must not start"))
        rotate = Mock(side_effect=AssertionError("rotation must not start"))
        profile_error = RoxyOpenError("api_rejected", api_code=101, retryable=False)
        profile_error.args = (f"api rejected {_SENTINEL}",)

        with (
            patch.object(self.browser_twofa_change, "preferred_account_proxy", return_value=nullcontext((None, "direct"))),
            patch.object(self.browser_twofa_change, "open_browser_profile", side_effect=profile_error),
            patch.object(self.browser_twofa_change, "change_twofa_in_browser", side_effect=rotate),
            patch.object(self.browser_twofa_change.security_cleanup, "run_twofa_security_cleanup", side_effect=runner),
            self.assertLogs(level="WARNING") as logs,
        ):
            result = self.browser_twofa_change.run_twofa_change(item, cleanup_only=True)

        rotate.assert_not_called()
        runner.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertTrue(result["rotation_skipped"])
        self.assertTrue(result["retryable"])
        self.assertEqual(result["security_cleanup"]["status"], "failed")
        self.assertTrue(result["security_cleanup"]["retryable"])
        self.assertEqual(result["diagnostic_code"], "browser_profile_open_failed")
        self.assertEqual(result["security_cleanup"]["diagnostic_code"], "browser_profile_open_failed")
        self.assertNotIn(_SENTINEL, str(result))
        self.assertNotIn(_SENTINEL, " ".join(logs.output))
        self.assertFalse(self._state()[1])

    def test_nonretryable_roxy_error_without_code_101_is_retryable_after_release(self):
        self._load_orchestration()
        from core.roxybrowser_client import RoxyOpenError

        item = self.twofa_input(_EMAIL, "synthetic-password", _OLD_SECRET)
        runner = Mock(side_effect=AssertionError("cleanup must not start"))
        profile_error = RoxyOpenError("api_rejected", api_code=403, retryable=False)
        profile_error.args = (f"api rejected {_SENTINEL}",)
        with self.assertLogs(level="WARNING") as logs:
            result = self.cleanup.resume_cleanup(
                account_id=self.account_id, item=item, totp_secret=_NEW_SECRET, access_token=_OLD_TOKEN,
                stage="pending", previous=db.get_account(self.account_id)["twofa_security_cleanup"],
                proxy_lane_id=None, progress_callback=None, progress_index=None,
                preferred_proxy=lambda *_args, **_kwargs: nullcontext((None, "direct")),
                configured_provider=lambda: "roxy", open_profile=Mock(side_effect=profile_error),
                cleanup_runner=runner, claim_owner_id="retry-owner",
                generation=self._generations[self.account_id],
            )

        runner.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertTrue(result["rotation_skipped"])
        self.assertEqual(result["security_cleanup"]["status"], "failed")
        self.assertTrue(result["security_cleanup"]["retryable"])
        self.assertTrue(result["retryable"])
        self.assertEqual(result["diagnostic_code"], "browser_profile_open_failed")
        self.assertNotIn(_SENTINEL, str(result))
        self.assertNotIn(_SENTINEL, " ".join(logs.output))
        self.assertFalse(self._state()[1])

    def test_retryable_roxy_profile_error_releases_claim_and_remains_retryable(self):
        self._load_orchestration()
        from core.roxybrowser_client import RoxyOpenError

        item = self.twofa_input(_EMAIL, "synthetic-password", _OLD_SECRET)
        runner = Mock(side_effect=AssertionError("cleanup must not start"))
        profile_error = RoxyOpenError("api_rejected", api_code=101, retryable=True)
        result = self.cleanup.resume_cleanup(
            account_id=self.account_id, item=item, totp_secret=_NEW_SECRET, access_token=_OLD_TOKEN,
            stage="pending", previous={"status": "pending", "removed_count": 0, "access_token_saved": True},
            proxy_lane_id=None, progress_callback=None, progress_index=None,
            preferred_proxy=lambda *_args, **_kwargs: nullcontext((None, "direct")),
            configured_provider=lambda: "fixture", open_profile=Mock(side_effect=profile_error),
            cleanup_runner=runner, claim_owner_id="retry-owner",
            generation=self._generations[self.account_id],
        )

        runner.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertTrue(result["retryable"])
        self.assertEqual(result["security_cleanup"]["status"], "failed")
        self.assertFalse(self._state()[1])

    def _assert_startup_exception_release_contract(
        self, failure_stage: str, release_failure: str | None, *, stage: str = "pending",
    ):
        self._load_orchestration()
        if stage == "passkeys_removed":
            self._claim(owner="prior-owner")
            self.assertTrue(self._checkpoint(stage, owner="prior-owner", removed=True))
            self.assertTrue(self._release_claim(owner="prior-owner"))
        item = self.twofa_input(_EMAIL, "synthetic-password", _OLD_SECRET)
        before, _ = self._state()
        runner = Mock(side_effect=AssertionError("cleanup must not start"))
        rotate = Mock(side_effect=AssertionError("rotation must not start"))
        open_profile = Mock(side_effect=ValueError(f"profile failure {_SENTINEL}"))
        proxy = "http://fixture-user:fixture-password@proxy.invalid:8080"
        release_observations = []
        real_release = db.release_twofa_security_cleanup_claim

        @contextmanager
        def fail_proxy(*_args, **_kwargs):
            raise RuntimeError(f"proxy failure {_SENTINEL}")
            yield

        def release_claim(account_id, **kwargs):
            owner = kwargs["owner_id"]
            owned = db.owns_twofa_security_cleanup_claim(
                account_id, owner_id=owner, stage=stage, email=_EMAIL,
                totp_secret=_NEW_SECRET, generation=self._generations[self.account_id], removed_count=0,
            )
            release_observations.append((
                account_id, owner, kwargs["expected_email"],
                kwargs["expected_totp_secret"], kwargs["expected_generation"], owned,
            ))
            if release_failure == "returns_false":
                return False
            if release_failure == "raises":
                raise RuntimeError(f"release failure {_SENTINEL}")
            return real_release(account_id, **kwargs)

        preferred_proxy = (
            Mock(side_effect=fail_proxy) if failure_stage == "proxy"
            else Mock(return_value=nullcontext((proxy, "fixture")))
        )
        with (
            patch.object(self.cleanup.db, "release_twofa_security_cleanup_claim", side_effect=release_claim),
            patch.object(self.browser_twofa_change, "preferred_account_proxy", preferred_proxy),
            patch.object(self.browser_twofa_change, "configured_browser_profile_provider", return_value="cloak") as provider,
            patch.object(self.browser_twofa_change, "open_browser_profile", open_profile),
            patch.object(self.browser_twofa_change, "change_twofa_in_browser", side_effect=rotate),
            patch.object(self.browser_twofa_change.security_cleanup, "run_twofa_security_cleanup", side_effect=runner),
            self.assertLogs(level="WARNING") as logs,
        ):
            result = self.browser_twofa_change.run_twofa_change(item, cleanup_only=True)

        self.assertEqual(len(release_observations), 1)
        owner = release_observations[0][1]
        self.assertTrue(owner)
        self.assertEqual(release_observations[0], (
            self.account_id, owner, _EMAIL, _NEW_SECRET, self._generations[self.account_id], True,
        ))
        if failure_stage == "proxy":
            provider.assert_not_called()
            open_profile.assert_not_called()
        else:
            provider.assert_called_once_with()
            open_profile.assert_called_once_with(proxy=proxy)
        runner.assert_not_called()
        rotate.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertTrue(result["rotation_skipped"])
        cleanup = result["security_cleanup"]
        self.assertEqual(cleanup["status"], "failed" if release_failure is None else "uncertain")
        self.assertEqual(result["retryable"], release_failure is None)
        self.assertEqual(cleanup["retryable"], release_failure is None)
        self.assertEqual(cleanup["passkeys_removed"], stage == "passkeys_removed")
        self.assertFalse(cleanup["logout_all_confirmed"])
        self.assertEqual(cleanup["removed_count"], before["twofa_security_cleanup"]["removed_count"])
        diagnostic = (
            "resume_requires_reconciliation" if release_failure is not None else
            "account_proxy_unavailable" if failure_stage == "proxy" else "browser_profile_open_failed"
        )
        self.assertEqual(result["diagnostic_code"], diagnostic)
        self.assertEqual(cleanup["diagnostic_code"], diagnostic)
        for secret in (_SENTINEL, "synthetic-password", _OLD_SECRET, _NEW_SECRET, _OLD_TOKEN, proxy):
            self.assertNotIn(secret, str(result))
            self.assertNotIn(secret, " ".join(logs.output))

        row, claimed = self._state()
        self.assertEqual(row["twofa_security_cleanup"], before["twofa_security_cleanup"])
        self.assertEqual(row["totp_secret"], _NEW_SECRET)
        self.assertEqual(row["access_token"], _OLD_TOKEN)
        self.assertEqual(claimed, release_failure is not None)
        if release_failure is not None:
            self.assertFalse(self._release_claim(owner="other-owner"))
            self.assertTrue(db.owns_twofa_security_cleanup_claim(
                self.account_id, owner_id=owner, stage=stage, email=_EMAIL,
                totp_secret=_NEW_SECRET, generation=self._generations[self.account_id], removed_count=0,
            ))
        else:
            self.assertEqual(db.claim_twofa_security_cleanup(
                self.account_id, stage=stage, owner_id="next-owner", expected_email=_EMAIL,
                expected_totp_secret=_NEW_SECRET, expected_generation=self._generations[self.account_id],
                expected_removed_count=0,
            ), "next-owner")
            self.assertFalse(self._release_claim(owner=owner))
            self.assertTrue(db.owns_twofa_security_cleanup_claim(
                self.account_id, owner_id="next-owner", stage=stage, email=_EMAIL,
                totp_secret=_NEW_SECRET, generation=self._generations[self.account_id], removed_count=0,
            ))

    def test_proxy_startup_exception_is_retryable_after_safe_release(self):
        self._assert_startup_exception_release_contract("proxy", None)

    def test_proxy_startup_exception_is_uncertain_when_release_fails(self):
        self._assert_startup_exception_release_contract("proxy", "returns_false")

    def test_non_roxy_profile_exception_is_retryable_after_safe_release(self):
        self._assert_startup_exception_release_contract("profile", None)

    def test_non_roxy_profile_exception_is_uncertain_when_release_raises(self):
        self._assert_startup_exception_release_contract("profile", "raises")

    def test_proxy_exception_after_passkeys_removed_is_retryable_after_safe_release(self):
        self._assert_startup_exception_release_contract("proxy", None, stage="passkeys_removed")

    def test_profile_exception_after_passkeys_removed_is_uncertain_when_release_fails(self):
        self._assert_startup_exception_release_contract("profile", "returns_false", stage="passkeys_removed")

    def test_resume_start_failure_without_claim_release_requires_reconciliation(self):
        self._load_orchestration()
        from core.roxybrowser_client import RoxyOpenError

        item = self.twofa_input(_EMAIL, "synthetic-password", _OLD_SECRET)
        runner = Mock(side_effect=AssertionError("cleanup must not start"))
        profile_error = RoxyOpenError("api_rejected", api_code=101, retryable=True)
        profile_error.args = (f"api rejected {_SENTINEL}",)
        with (
            patch.object(self.cleanup.db, "release_twofa_security_cleanup_claim", return_value=False),
            self.assertLogs(level="WARNING") as logs,
        ):
            result = self.cleanup.resume_cleanup(
                account_id=self.account_id, item=item, totp_secret=_NEW_SECRET, access_token=_OLD_TOKEN,
                stage="pending", previous={"status": "pending", "removed_count": 0},
                proxy_lane_id=None, progress_callback=None, progress_index=None,
                preferred_proxy=lambda *_args, **_kwargs: nullcontext((None, "direct")),
                configured_provider=lambda: "fixture", open_profile=Mock(side_effect=profile_error),
                cleanup_runner=runner, claim_owner_id="retry-owner",
                generation=self._generations[self.account_id],
            )

        runner.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertFalse(result["retryable"])
        self.assertTrue(result["rotation_skipped"])
        self.assertEqual(result["diagnostic_code"], "resume_requires_reconciliation")
        self.assertEqual(result["security_cleanup"]["status"], "uncertain")
        self.assertFalse(result["security_cleanup"]["retryable"])
        self.assertNotIn(_SENTINEL, str(result))
        self.assertNotIn(_SENTINEL, " ".join(logs.output))
        self.assertTrue(self._state()[1])
        self.assertFalse(self._release_claim(owner="different-owner"))
        self.assertTrue(db.owns_twofa_security_cleanup_claim(
            self.account_id, owner_id="retry-owner", stage="pending", email=_EMAIL,
            totp_secret=_NEW_SECRET, generation=self._generations[self.account_id], removed_count=0,
        ))

    def test_fresh_worker_reserves_claim_before_post_auth_and_blocks_retry(self):
        self._load_orchestration()
        fresh_id = self._insert_account("fresh@example.invalid")
        item = self.twofa_input("fresh@example.invalid", "synthetic-password", _OLD_SECRET)
        profile = SimpleNamespace(provider="fixture", driver=object(), close=Mock(), cleanup=Mock())
        observed = {}
        retry_runner = Mock(side_effect=AssertionError("retry must not run cleanup"))
        retry_profile = Mock(side_effect=AssertionError("retry must not open a browser"))

        def post_auth(**_kwargs):
            row = db.get_account(fresh_id)
            observed["secret"] = row["totp_secret"]
            observed["stage"] = row["twofa_security_cleanup"]["status"]
            observed["claim"] = db.has_twofa_security_cleanup_claim(fresh_id)
            observed["retry"] = self.cleanup.resume_cleanup(
                account_id=fresh_id, item=item, totp_secret=_NEW_SECRET, access_token=_NEW_TOKEN,
                stage="pending", previous=row["twofa_security_cleanup"], proxy_lane_id=None,
                progress_callback=None, progress_index=None,
                preferred_proxy=lambda *_args, **_kwargs: nullcontext((None, "direct")),
                configured_provider=lambda: "fixture", open_profile=retry_profile,
                cleanup_runner=retry_runner, claim_owner_id="independent-retry",
                generation=str(row.get("twofa_generation") or ""),
            )

        with ExitStack() as stack:
            stack.enter_context(patch.object(self.browser_twofa_change, "preferred_account_proxy", return_value=nullcontext((None, "direct"))))
            stack.enter_context(patch.object(self.browser_twofa_change, "open_browser_profile", return_value=profile))
            stack.enter_context(patch.object(self.browser_twofa_change, "change_twofa_in_browser", return_value={
                "ok": True, "email": item.email, "remote_disabled": True,
                "new_totp_secret": _NEW_SECRET, "access_token": _NEW_TOKEN,
            }))
            stack.enter_context(patch.object(self.browser_twofa_change.twofa_change_post_auth, "run_twofa_post_auth", side_effect=post_auth))
            stack.enter_context(patch.object(self.cleanup, "ensure_browser_identity", return_value=_NEW_TOKEN))
            stack.enter_context(patch.object(self.browser_twofa_change.security_cleanup, "run_twofa_security_cleanup", return_value={
                "status": "failed", "passkeys_removed": False, "logout_all_confirmed": False,
                "removed_count": 0, "retryable": True,
            }))
            self.browser_twofa_change.run_twofa_change(item)
        self.assertEqual(observed["secret"], _NEW_SECRET)
        self.assertEqual(observed["stage"], "pending")
        self.assertTrue(observed["claim"], "fresh worker did not reserve cleanup before post-auth")
        self.assertFalse(observed["retry"]["ok"])
        retry_profile.assert_not_called()
        retry_runner.assert_not_called()


class TwofaCleanupClaimOrchestrationTests(TwofaCleanupClaimDurableTests):
    """Run the orchestration contracts in isolated interpreters."""


for _method in dir(_DurableClaimOrchestrationContracts):
    if _method.startswith("test_"):
        setattr(
            TwofaCleanupClaimOrchestrationTests,
            _method,
            _isolated_contract(_method, _DurableClaimOrchestrationContracts),
        )

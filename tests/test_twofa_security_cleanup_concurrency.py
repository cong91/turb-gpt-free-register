"""Offline concurrency contracts for TOTP replacement and security cleanup."""
from __future__ import annotations

import copy
import socket
import sqlite3
import threading
import unittest
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import browser_twofa_change
from core.account_security import TwofaChangeInput

_TIMEOUT = 5
_HOLD_TIMEOUT = 2 * _TIMEOUT + 1
_OWNER_EMAIL = "owner@example.invalid"
_OTHER_EMAIL = "other@example.invalid"


class TwofaSecurityCleanupConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for target, name in (
            (socket.socket, "connect"),
            (socket.socket, "connect_ex"),
            (socket, "create_connection"),
            (socket, "getaddrinfo"),
        ):
            blocked = self.stack.enter_context(
                patch.object(target, name, side_effect=AssertionError("unexpected network"))
            )
            self.addCleanup(blocked.assert_not_called)

        blocked_database = self.stack.enter_context(
            patch.object(sqlite3, "connect", side_effect=AssertionError("unexpected database"))
        )
        self.addCleanup(blocked_database.assert_not_called)

        self.account_lock = threading.Lock()
        self.accounts = {
            _OWNER_EMAIL: {
                "id": 1, "email": _OWNER_EMAIL, "access_token": "old-token",
                "twofa_status": "active", "totp_secret": "OLDTOTP",
                "credential_generation": "owner-credentials", "token_generation": "owner-token-epoch",
            },
            _OTHER_EMAIL: {
                "id": 2, "email": _OTHER_EMAIL, "access_token": "other-token",
                "twofa_status": "active", "totp_secret": "OLDTOTP",
                "credential_generation": "other-credentials", "token_generation": "other-token-epoch",
            },
        }
        self.claims = {}
        self.generations = {}
        self.rotation_owners = {}
        self.rotations = []
        self.cleanups = []
        self.token_events = []
        self.first_entered = threading.Event()
        self.contender_started = threading.Event()
        self.contender_finished = threading.Event()
        self.release_first = threading.Event()
        self.timeout_errors = []
        self.hold_phase = "rotation"

        self.stack.enter_context(patch.object(
            browser_twofa_change.db, "get_account_by_email", side_effect=self._get_account,
        ))
        insert_account = self.stack.enter_context(patch.object(
            browser_twofa_change.db, "insert_account",
            side_effect=AssertionError("unexpected account insertion"),
        ))
        self.addCleanup(insert_account.assert_not_called)
        self.stack.enter_context(patch.object(
            browser_twofa_change.db, "update_account_2fa", side_effect=self._save_totp,
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change.db, "update_account_access_token", side_effect=self._save_token,
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change.db, "update_twofa_security_cleanup", side_effect=self._save_cleanup,
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change.db, "claim_twofa_change", side_effect=self._claim_twofa_change,
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change.db, "complete_twofa_security_cleanup", side_effect=self._complete_cleanup,
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change.twofa_change_cleanup.db, "claim_twofa_security_cleanup", side_effect=self._claim_cleanup,
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change.twofa_change_cleanup.db, "owns_twofa_security_cleanup_claim", side_effect=self._owns_cleanup,
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change.twofa_change_cleanup.db, "release_twofa_security_cleanup_claim", side_effect=self._release_cleanup,
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change.twofa_change_cleanup.db, "save_twofa_cleanup_access_token", side_effect=self._save_cleanup_token,
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change, "preferred_account_proxy", side_effect=self._proxy,
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change, "configured_browser_profile_provider", return_value="test",
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change, "open_browser_profile", side_effect=self._profile,
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change, "change_twofa_in_browser", side_effect=self._rotate,
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change.twofa_change_post_auth, "run_twofa_post_auth",
        ))
        self.ensure_identity = self.stack.enter_context(patch.object(
            browser_twofa_change.twofa_change_cleanup, "ensure_browser_identity", return_value="verified-session-token",
        ))
        self.stack.enter_context(patch.object(
            browser_twofa_change.security_cleanup, "run_twofa_security_cleanup",
            side_effect=self._cleanup,
        ))

    def _account_by_id(self, account_id):
        return next(account for account in self.accounts.values() if account["id"] == account_id)

    def _get_account(self, email):
        with self.account_lock:
            account = self.accounts.get(email.casefold())
            return copy.deepcopy(account) if account is not None else None

    def _claim_twofa_change(self, *, email, owner_id, expected_account_id, expected_totp_secret,
                            expected_generation, registration_password, resume_after_remote_disable=False):
        with self.account_lock:
            account = self.accounts.get(email.casefold())
            if (
                not owner_id or account is None or account["id"] != expected_account_id
                or account.get("twofa_change_in_flight") or account["id"] in self.claims
                or account.get("totp_secret", "") != expected_totp_secret
                or account.get("twofa_generation") != expected_generation
                or resume_after_remote_disable
            ):
                return None
            generation = uuid.uuid4().hex
            account["twofa_change_in_flight"] = True
            account["twofa_change_owner"] = owner_id
            account["twofa_generation"] = generation
            account["twofa_change_credential_generation"] = account["credential_generation"]
            account["token_generation"] = uuid.uuid4().hex
            self.rotation_owners[account["id"]] = owner_id
            self.generations[account["id"]] = generation
            return {
                "account_id": account["id"], "created": False, "generation": generation,
                "access_token": account.get("access_token", ""),
            }

    def _cleanup_owned(self, account_id, *, owner_id, email, totp_secret, generation, stage=None):
        account = self._account_by_id(account_id)
        cleanup = account.get("twofa_security_cleanup", {})
        return bool(
            owner_id and generation and self.claims.get(account_id) == owner_id
            and (stage is None or cleanup.get("status") == stage)
            and account["email"].strip().casefold() == email.strip().casefold()
            and account["totp_secret"] == totp_secret and totp_secret
            and account.get("twofa_generation") == generation
            and account.get("twofa_status") == "active"
            and account.get("credential_generation")
            and account.get("twofa_cleanup_credential_generation") == account["credential_generation"]
            and "twofa_change_in_flight" not in account
        )

    def _claim_cleanup(self, account_id, *, stage, owner_id, expected_email, expected_totp_secret,
                       expected_generation, expected_removed_count):
        with self.account_lock:
            account = self._account_by_id(account_id)
            cleanup = account.get("twofa_security_cleanup", {})
            if (
                not owner_id or not expected_generation or stage not in {"pending", "passkeys_removed"}
                or cleanup.get("status") != stage or account_id in self.claims
                or account["email"].casefold() != expected_email.casefold()
                or account["totp_secret"] != expected_totp_secret or not expected_totp_secret
                or account.get("twofa_generation") != expected_generation
                or account.get("twofa_status") != "active"
                or account.get("twofa_cleanup_credential_generation") != account.get("credential_generation")
                or not account.get("credential_generation")
                or "twofa_change_in_flight" in account
                or cleanup.get("removed_count", 0) != expected_removed_count
            ):
                return None
            self.claims[account_id] = owner_id
        return owner_id

    def _owns_cleanup(self, account_id, *, owner_id, stage, email, totp_secret, generation, removed_count):
        with self.account_lock:
            cleanup = self._account_by_id(account_id).get("twofa_security_cleanup", {})
            return (
                stage in {"pending", "passkeys_removed"}
                and self._cleanup_owned(account_id, owner_id=owner_id, email=email, totp_secret=totp_secret,
                                        generation=generation, stage=stage)
                and cleanup.get("removed_count", 0) == removed_count
            )

    def _release_cleanup(self, account_id, *, owner_id, expected_email, expected_totp_secret, expected_generation):
        with self.account_lock:
            cleanup = self._account_by_id(account_id).get("twofa_security_cleanup", {})
            if (
                cleanup.get("status") not in {"pending", "passkeys_removed"}
                or not self._cleanup_owned(account_id, owner_id=owner_id, email=expected_email,
                                           totp_secret=expected_totp_secret, generation=expected_generation)
            ):
                return False
            del self.claims[account_id]
        return True

    def _save_cleanup_token(self, account_id, *, access_token, claim_owner_id, expected_access_token,
                            expected_email, expected_totp_secret, expected_generation):
        with self.account_lock:
            account = self._account_by_id(account_id)
            cleanup = account.get("twofa_security_cleanup", {})
            if (
                not access_token or cleanup.get("status") not in {"pending", "passkeys_removed"}
                or not self._cleanup_owned(account_id, owner_id=claim_owner_id, email=expected_email,
                                           totp_secret=expected_totp_secret, generation=expected_generation)
                or account.get("access_token", "") != expected_access_token
            ):
                return False
            account.update(access_token=access_token, token_expired=False, token_expires_at=None,
                           token_generation=uuid.uuid4().hex)
            cleanup["access_token_saved"] = True
            self.token_events.append((account_id, "verified", access_token, False, account["token_generation"]))
        return True

    def _complete_cleanup(self, account_id, *, expected_access_token, removed_count, claim_owner_id,
                          expected_email, expected_totp_secret, expected_generation):
        with self.account_lock:
            account = self._account_by_id(account_id)
            cleanup = account["twofa_security_cleanup"]
            if (
                not expected_access_token or not self._cleanup_owned(
                    account_id, owner_id=claim_owner_id, email=expected_email, totp_secret=expected_totp_secret,
                    generation=expected_generation, stage="logout_submitted",
                )
                or cleanup.get("passkeys_removed") is not True or cleanup.get("access_token_saved") is not True
                or cleanup.get("removed_count") != removed_count
                or account.get("access_token") or account.get("token_expired") is not True
            ):
                return False
            cleanup.update(status="complete", passkeys_removed=True,
                           logout_all_confirmed=True, removed_count=removed_count)
            account["token_generation"] = uuid.uuid4().hex
            account.pop("twofa_cleanup_credential_generation", None)
            self.token_events.append((account_id, "complete", "", True, account["token_generation"]))
            del self.claims[account_id]
        return True

    def _save_totp(self, account_id, *, status, totp_secret=None, error=None,
                   registration_password=None, security_cleanup=None, claim_owner_id=None,
                   rotation_owner_id=None, expected_email=None, expected_totp_secret=None,
                   expected_generation=None, access_token=None):
        with self.account_lock:
            account = self._account_by_id(account_id)
            if (
                not rotation_owner_id or not expected_generation
                or account.get("email", "").casefold() != str(expected_email or "").casefold()
                or account.get("totp_secret", "") != (expected_totp_secret or "")
                or account.get("twofa_generation") != expected_generation
                or account.get("twofa_change_in_flight") is not True
                or account.get("twofa_change_owner") != rotation_owner_id
                or account.get("twofa_change_credential_generation") != account.get("credential_generation")
            ):
                return False
            if security_cleanup is not None:
                if not claim_owner_id or account_id in self.claims or security_cleanup.get("status") != "pending":
                    return False
                self.claims[account_id] = claim_owner_id
            account.update(twofa_status=status, totp_secret=totp_secret, twofa_error=error)
            if registration_password is not None:
                account["registration_password"] = registration_password
            if access_token:
                account.update(access_token=access_token, token_expired=False, token_expires_at=None,
                               token_generation=uuid.uuid4().hex)
            if security_cleanup is not None:
                account["twofa_security_cleanup"] = copy.deepcopy(security_cleanup)
                account["twofa_security_cleanup"]["access_token_saved"] = bool(access_token)
                account["credential_generation"] = uuid.uuid4().hex
                account["twofa_cleanup_credential_generation"] = account["credential_generation"]
                account.pop("twofa_change_in_flight", None)
                account.pop("twofa_change_owner", None)
                account.pop("twofa_change_credential_generation", None)
        return True

    def _save_token(self, account_id, *, access_token, expected_email, expected_token_generation):
        with self.account_lock:
            account = self._account_by_id(account_id)
            cleanup = account.get("twofa_security_cleanup")
            if (
                not access_token or account["email"].casefold() != expected_email.casefold()
                or account.get("token_generation") != expected_token_generation
                or "twofa_change_in_flight" in account or account_id in self.claims
                or (cleanup is not None and not (
                    cleanup.get("status") == "complete" and cleanup.get("passkeys_removed") is True
                    and cleanup.get("logout_all_confirmed") is True and cleanup.get("access_token_saved") is True
                ))
            ):
                return False
            account.update(access_token=access_token, token_expired=False, token_expires_at=None,
                           token_generation=uuid.uuid4().hex)
        return True

    def _save_cleanup(self, account_id, *, status, claim_owner_id, expected_email, expected_totp_secret,
                      expected_generation, passkeys_removed=False, logout_all_confirmed=False,
                      removed_count=0, error=None):
        with self.account_lock:
            account = self._account_by_id(account_id)
            previous = account.get("twofa_security_cleanup") or {}
            previous_stage = previous.get("status")
            allowed = {
                "pending": {"pending", "passkey_submitted", "passkeys_removed", "uncertain"},
                "passkey_submitted": {"passkey_submitted", "uncertain"},
                "passkeys_removed": {"passkeys_removed", "logout_submitted", "uncertain"},
                "logout_submitted": {"logout_submitted", "uncertain"},
            }
            confirmed_removal = (
                previous_stage == "passkey_submitted" and status == "pending"
                and removed_count == previous.get("removed_count", 0) + 1
            )
            if (
                not self._cleanup_owned(account_id, owner_id=claim_owner_id, email=expected_email,
                                        totp_secret=expected_totp_secret, generation=expected_generation)
                or (status not in allowed.get(previous_stage, set()) and not confirmed_removal)
                or (not confirmed_removal and removed_count != previous.get("removed_count", 0))
            ):
                return False
            account["twofa_security_cleanup"] = {
                "status": status, "passkeys_removed": passkeys_removed,
                "logout_all_confirmed": logout_all_confirmed, "removed_count": removed_count,
                "error": error, "access_token_saved": previous.get("access_token_saved") is True,
            }
            if status == "logout_submitted":
                account.update(access_token="", token_expired=True, token_expires_at=None,
                               token_generation=uuid.uuid4().hex)
                self.token_events.append((account_id, status, "", True, account["token_generation"]))
        return True

    def _proxy(self, proxy, *, rotating_scope, lane_id, lease_owner_id):
        self.assertIsNone(proxy)
        self.assertEqual(rotating_scope, "twofa_change")
        self.assertIsNone(lane_id)
        self.assertIn(lease_owner_id, {"twofa-change:1", "twofa-change:2"})
        return nullcontext((None, "direct"))

    @staticmethod
    def _profile(*, proxy=None):
        if proxy is not None:
            raise AssertionError("unexpected proxy")
        return SimpleNamespace(provider="test", driver=Mock(), close=Mock(), cleanup=Mock())

    def _pause_first(self, phase):
        if threading.current_thread().name == "first-worker" and self.hold_phase == phase:
            self.first_entered.set()
            if not self.release_first.wait(_HOLD_TIMEOUT):
                self.timeout_errors.append(f"first worker timed out during {phase}")

    def _rotate(self, _driver, item, *, proxy, access_token, allow_oauth_fallback, keep_session):
        with self.account_lock:
            account = self.accounts[item.email.casefold()]
            self.assertIsNone(proxy)
            self.assertEqual(access_token, account["access_token"])
            self.assertTrue(allow_oauth_fallback)
            self.assertTrue(keep_session)
            self.assertTrue(account["twofa_change_in_flight"])
            self.assertEqual(account["twofa_change_owner"], self.rotation_owners[account["id"]])
            self.assertEqual(account["twofa_generation"], self.generations[account["id"]])
            self.rotations.append(item.email)
        self._pause_first("rotation")
        return {
            "ok": True, "remote_disabled": True, "email": item.email,
            "new_totp_secret": "NEWTOTP", "access_token": "fresh-token",
        }

    def _cleanup(self, _driver, *, expected_email, password, totp_secret, resume_stage, checkpoint, progress):
        with self.account_lock:
            account = self.accounts[expected_email.casefold()]
            self.assertEqual(password, "test-password")
            self.assertEqual(totp_secret, "NEWTOTP")
            self.assertEqual(resume_stage, "pending")
            self.assertTrue(callable(progress))
            self.assertIn(account["id"], self.claims)
            self.assertEqual(account["twofa_generation"], self.generations[account["id"]])
            self.assertEqual(account["access_token"], "verified-session-token")
            self.cleanups.append(expected_email)
        self._pause_first("cleanup")
        result = {
            "status": "complete", "passkeys_removed": True,
            "logout_all_confirmed": True, "removed_count": 1,
            "error": None, "retryable": False,
        }
        checkpoint("passkey_submitted", {
            "passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 0,
        })
        checkpoint("pending", {
            "passkeys_removed": False, "logout_all_confirmed": False, "removed_count": 1,
        })
        checkpoint("passkeys_removed", {**result, "logout_all_confirmed": False})
        checkpoint("logout_submitted", {**result, "logout_all_confirmed": False})
        checkpoint("complete", result)
        return result

    @contextmanager
    def _concurrent_calls(self, first, contender):
        results = {}
        failures = []

        def invoke(name, item):
            try:
                if name == "contender":
                    self.contender_started.set()
                results[name] = browser_twofa_change.run_twofa_change(item)
            except BaseException as exc:  # noqa: BLE001 - surface worker failures in the test thread.
                failures.append(exc)
            finally:
                if name == "contender":
                    self.contender_finished.set()

        first_thread = threading.Thread(
            target=invoke, args=("first", first), name="first-worker", daemon=True,
        )
        second_thread = threading.Thread(
            target=invoke, args=("contender", contender), name="contender-worker", daemon=True,
        )
        first_thread.start()
        try:
            self.assertTrue(self.first_entered.wait(_TIMEOUT), "first worker did not reach held phase")
            second_thread.start()
            self.assertTrue(self.contender_started.wait(_TIMEOUT), "contender did not start")
            yield results
        finally:
            self.release_first.set()
            first_thread.join(_TIMEOUT)
            if second_thread.ident is not None:
                second_thread.join(_TIMEOUT)
            self.assertFalse(first_thread.is_alive(), "first worker did not finish")
            self.assertFalse(second_thread.is_alive(), "contender did not finish")
            self.assertEqual(failures, [], "worker raised unexpectedly")
            self.assertEqual(self.timeout_errors, [], "worker was not released in time")

    @staticmethod
    def _item(email):
        return TwofaChangeInput(email, "test-password", "OLDTOTP")

    def _assert_token_quarantined(self, account_id):
        with self.account_lock:
            account = copy.deepcopy(self._account_by_id(account_id))
            events = [event for event in self.token_events if event[0] == account_id]
        self.assertEqual([event[1] for event in events], ["verified", "logout_submitted", "complete"])
        self.assertEqual(events[0][2:4], ("verified-session-token", False))
        self.assertEqual(events[1][2:4], ("", True))
        self.assertEqual(events[2][2:4], ("", True))
        self.assertEqual(len({event[4] for event in events}), 3)
        self.assertEqual(account["token_generation"], events[-1][4])
        self.assertEqual(account["access_token"], "")
        self.assertTrue(account["token_expired"])
        self.assertIsNone(account["token_expires_at"])
        self.assertEqual(account["twofa_security_cleanup"]["status"], "complete")

    def test_same_email_cannot_rotate_during_an_existing_rotation(self):
        with self._concurrent_calls(self._item(_OWNER_EMAIL), self._item(_OWNER_EMAIL)) as results:
            self.assertTrue(self.contender_finished.wait(_TIMEOUT), "contender did not return while owner was held")
            with self.account_lock:
                rotations_while_first_held = list(self.rotations)
                cleanups_while_first_held = list(self.cleanups)
            self.assertEqual(
                rotations_while_first_held, [_OWNER_EMAIL],
                "same account entered TOTP rotation in both workers",
            )
            self.assertEqual(cleanups_while_first_held, [])
        self.assertTrue(results["contender"]["busy"])
        self.assertTrue(results["contender"]["retryable"])
        self.assertTrue(results["first"]["ok"])
        self.assertEqual(self.rotations, [_OWNER_EMAIL])
        self.assertEqual(self.cleanups, [_OWNER_EMAIL])
        self._assert_token_quarantined(1)

    def test_case_variant_cannot_resume_cleanup_while_cleanup_is_running(self):
        self.hold_phase = "cleanup"
        with self._concurrent_calls(self._item(_OWNER_EMAIL), self._item(_OWNER_EMAIL.upper())) as results:
            self.assertTrue(self.contender_finished.wait(_TIMEOUT), "contender did not return while owner was held")
            with self.account_lock:
                rotations_while_first_held = list(self.rotations)
                cleanups_while_first_held = list(self.cleanups)
            self.assertEqual(rotations_while_first_held, [_OWNER_EMAIL])
            self.assertEqual(
                cleanups_while_first_held, [_OWNER_EMAIL],
                "same account entered security cleanup in both workers",
            )
            with self.account_lock:
                self.assertEqual(len(self.claims), 1)
                self.assertEqual(uuid.UUID(self.claims[1]).hex, self.claims[1])
        self.assertTrue(results["contender"]["busy"])
        self.assertTrue(results["contender"]["retryable"])
        self.assertTrue(results["first"]["ok"])
        self.assertEqual(self.rotations, [_OWNER_EMAIL])
        self.assertEqual(self.cleanups, [_OWNER_EMAIL])
        self._assert_token_quarantined(1)

    def test_stale_cleanup_identity_or_generation_cannot_enter_browser_work(self):
        self.hold_phase = "cleanup"
        with self._concurrent_calls(self._item(_OWNER_EMAIL), self._item(_OWNER_EMAIL.upper())) as results:
            self.assertTrue(self.contender_finished.wait(_TIMEOUT), "contender did not return while owner was held")
            with self.account_lock:
                owner = self.claims[1]
                generation = self.generations[1]
                before = copy.deepcopy(self.accounts[_OWNER_EMAIL])
            stale_runner = Mock(side_effect=AssertionError("stale cleanup must not start"))
            identity_calls = self.ensure_identity.call_count
            base = {
                "account_id": 1, "email": _OWNER_EMAIL, "password": "test-password",
                "totp_secret": "NEWTOTP", "access_token": "verified-session-token", "stage": "pending",
                "claim_owner_id": owner, "generation": generation, "cleanup_runner": stale_runner,
            }
            for stale in (
                {"claim_owner_id": "another-owner"},
                {"email": _OTHER_EMAIL},
                {"totp_secret": "STALETOTP"},
                {"generation": "stale-generation"},
            ):
                with self.subTest(stale=stale):
                    outcome = browser_twofa_change.twofa_change_cleanup.run_cleanup(None, **{**base, **stale})
                    self.assertEqual(outcome["status"], "uncertain")
                    self.assertFalse(outcome["retryable"])
            self.assertEqual(self.ensure_identity.call_count, identity_calls)
            stale_runner.assert_not_called()
            with self.account_lock:
                self.assertEqual(self.accounts[_OWNER_EMAIL], before)
                self.assertEqual(self.claims[1], owner)
        self.assertTrue(results["contender"]["busy"])
        self.assertTrue(results["first"]["ok"])
        self._assert_token_quarantined(1)

    def test_distinct_emails_can_rotate_and_finish_in_parallel(self):
        with self._concurrent_calls(self._item(_OWNER_EMAIL), self._item(_OTHER_EMAIL)) as results:
            self.assertTrue(
                self.contender_finished.wait(_TIMEOUT),
                "different account did not finish while the first account was held",
            )
            self.assertTrue(results["contender"]["ok"])
            with self.account_lock:
                self.assertCountEqual(self.rotations, [_OWNER_EMAIL, _OTHER_EMAIL])
                self.assertEqual(self.cleanups, [_OTHER_EMAIL])
        self.assertTrue(results["first"]["ok"])
        self.assertCountEqual(self.cleanups, [_OWNER_EMAIL, _OTHER_EMAIL])
        self._assert_token_quarantined(1)
        self._assert_token_quarantined(2)


if __name__ == "__main__":
    unittest.main()

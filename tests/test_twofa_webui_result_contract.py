"""2FA cleanup result and exportability contract tests."""
import copy
import json
import unittest

from webui import twofa_change_progress
from webui.personal_info_results import (
    _is_exportable_result,
    _public_result,
    _result_succeeded,
)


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
        "account_id": 7,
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


class TwofaSecurityCleanupResultTests(unittest.TestCase):
    def test_success_requires_complete_cleanup_and_literal_boolean_flags(self):
        complete = _result()
        self.assertTrue(_result_succeeded(complete))
        cases = [
            None,
            {},
            _cleanup("failed"),
            _cleanup("uncertain"),
            _cleanup(passkeys=False),
            _cleanup(logout=False),
            _cleanup(passkeys=1),
            _cleanup(logout="true"),
        ]
        for cleanup in cases:
            with self.subTest(cleanup=cleanup):
                result = {**complete, "security_cleanup": cleanup}
                self.assertFalse(_result_succeeded(result))
                self.assertEqual(_public_result(result)["change_status"], "partial_failure")
        for field in ("ok", "persisted", "access_token_saved"):
            with self.subTest(field=field):
                self.assertFalse(_result_succeeded({**complete, field: False}))
        for field in ("ok", "persisted", "access_token_saved"):
            with self.subTest(missing=field):
                missing = dict(complete)
                missing.pop(field)
                self.assertFalse(_result_succeeded(missing))
                self.assertEqual(_public_result(missing)["change_status"], "partial_failure")

    def test_explicit_twofa_mode_rejects_unmarked_success_without_changing_other_modes(self):
        bare = {"ok": True, "persisted": True, "account_id": 7}
        self.assertTrue(_result_succeeded(bare))
        self.assertFalse(_result_succeeded(bare, require_cleanup=True))
        self.assertEqual(_public_result(bare)["change_status"], "success")
        public = _public_result({**bare, "password": "SYNTHETIC-SECRET"}, require_cleanup=True)
        self.assertEqual(public["change_status"], "partial_failure")
        self.assertIs(public["ok"], False)
        self.assertIs(public["retryable"], False)
        self.assertEqual(public["security_cleanup"]["status"], "uncertain")
        self.assertFalse(twofa_change_progress._twofa_retry_allowed(public))
        self.assertNotIn("SYNTHETIC-SECRET", json.dumps(public))
        self.assertFalse(_is_exportable_result({**bare, "change_status": "success"}, require_cleanup=True))
        self.assertTrue(_is_exportable_result({**bare, "change_status": "success"}))
        self.assertTrue(_result_succeeded(_result(), require_cleanup=True))
        completed = _public_result(_result(), require_cleanup=True)
        self.assertTrue(_is_exportable_result(completed, require_cleanup=True))
        for field in ("persisted", "access_token_saved", "security_cleanup_required"):
            with self.subTest(field=field):
                self.assertFalse(_is_exportable_result({**completed, field: False}, require_cleanup=True))
                self.assertFalse(_is_exportable_result(
                    {key: value for key, value in completed.items() if key != field}, require_cleanup=True,
                ))

    def test_progress_projection_preserves_cleanup_only_marker(self):
        worker_result = {
            **_result(status="failed", retryable=True),
            "rotation_skipped": True,
            "diagnostic_code": "passkey_state_unknown",
            "error": "passkey_state_unknown",
        }

        public = twofa_change_progress._twofa_public_result(worker_result, "user@example.com")

        self.assertIs(public["rotation_skipped"], True)
        self.assertIs(public["twofa_updated"], True)
        self.assertEqual(public["diagnostic"]["code"], "passkey_state_unknown")
        self.assertEqual(public["security_cleanup"]["status"], "failed")

    def test_marker_and_remote_mutation_cannot_be_used_to_bypass_cleanup(self):
        result = _result()
        for marker in (1, "true", None, False):
            with self.subTest(marker=marker):
                malformed = {**result, "security_cleanup_required": marker}
                self.assertFalse(_result_succeeded(malformed))
                public = _public_result(malformed)
                self.assertEqual(public["change_status"], "partial_failure")
                self.assertFalse(public["retryable"])
        missing_marker = dict(result)
        del missing_marker["security_cleanup_required"]
        self.assertFalse(_result_succeeded(missing_marker))
        self.assertFalse(_public_result(missing_marker)["retryable"])
        for updated in (1, "true", None, {}):
            with self.subTest(twofa_updated=updated):
                malformed = {**_result(), "twofa_updated": updated}
                public = _public_result(malformed)
                self.assertEqual(public["change_status"], "partial_failure")
                self.assertFalse(public["retryable"])
                self.assertEqual(public["security_cleanup"]["status"], "uncertain")

    def test_unmarked_email_and_password_results_keep_existing_success_semantics(self):
        self.assertTrue(_result_succeeded({"ok": True, "old_email": "old@example.com"}))
        self.assertTrue(_result_succeeded({"ok": True, "mode": "password"}))
        self.assertFalse(_result_succeeded({"ok": True, "persisted": False}))
        self.assertEqual(_public_result({"ok": True})["change_status"], "success")
        self.assertEqual(_public_result({"ok": False, "remote_disabled": True})["change_status"], "partial_failure")

    def test_public_summary_allowlists_nested_fields_and_sanitizes_errors(self):
        result = _result(status="failed", retryable=True)
        result.update({
            "access_token": "SECRET_ACCESS",
            "new_totp_secret": "SECRET_TOTP",
            "password": "SECRET_PASSWORD",
            "unknown": {"key": "SECRET_UNKNOWN"},
            "error": "SECRET_ERROR",
            "warning": "SECRET_WARNING",
            "codex": {"status": "failed", "ok": False, "reason": "SECRET_CODEX", "secret": "SECRET_NESTED"},
            "plan_check": {
                "accepted": True, "ok": False, "error": "SECRET_PLAN",
                "current_plan_type": "SECRET_PLAN_TYPE", "extra": "SECRET_PLAN_EXTRA",
            },
        })
        result["security_cleanup"].update({
            "error": "SECRET_CLEANUP",
            "token": "SECRET_CLEANUP_NESTED",
            "nested": {"value": "SECRET_DEEP"},
        })
        original = copy.deepcopy(result)
        public = _public_result(result)
        self.assertEqual(result, original)
        self.assertEqual(public["change_status"], "partial_failure")
        self.assertTrue(public["retryable"])
        summary = public["security_cleanup"]
        self.assertEqual(set(summary), {
            "status", "passkeys_removed", "logout_all_confirmed", "removed_count", "error", "retryable",
        })
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary["removed_count"], 2)
        self.assertIsInstance(summary["error"], str)
        self.assertNotIn("SECRET_", json.dumps(public))

    def test_cleanup_only_marker_is_public_and_does_not_change_success_contract(self):
        result = _result(status="failed", retryable=True)
        result["rotation_skipped"] = True
        result["security_cleanup"].update({
            "diagnostic_code": "passkey_state_unknown",
            "error": "passkey_state_unknown",
        })

        public = _public_result(result, require_cleanup=True)

        self.assertIs(public["rotation_skipped"], True)
        self.assertIs(public["twofa_updated"], True)
        self.assertEqual(public["change_status"], "partial_failure")
        self.assertEqual(public["security_cleanup"]["status"], "failed")
        self.assertEqual(public["diagnostic"]["code"], "passkey_state_unknown")

    def test_public_result_preserves_sanitized_nested_cleanup_diagnostic(self):
        result = _result(status="uncertain")
        result["security_cleanup"].update({
            "diagnostic_code": "passkey_postcondition_unknown",
            "error": "passkey_postcondition_unknown",
        })

        public = _public_result(result)

        expected = {
            "code": "passkey_postcondition_unknown",
            "message": "Đã gửi xóa passkey nhưng chưa xác nhận được passkey đã biến mất.",
        }
        self.assertEqual(public["security_cleanup"]["diagnostic"], expected)
        self.assertEqual(public["diagnostic"], expected)
        self.assertNotIn("passkey_postcondition_unknown", public["security_cleanup"]["error"])

    def test_invalid_summary_and_uncertain_outcomes_are_not_retryable(self):
        for summary in (
            None,
            {"status": "uncertain", "retryable": True},
            {"status": "failed", "retryable": "true"},
            {"status": {"secret": "SECRET_STATUS"}, "retryable": True},
        ):
            with self.subTest(summary=summary):
                result = _result(status="failed", retryable=True)
                result["security_cleanup"] = summary
                public = _public_result(result)
                self.assertFalse(public["retryable"])
                self.assertEqual(public["change_status"], "partial_failure")
                self.assertNotIn("SECRET_", json.dumps(public))



if __name__ == "__main__":
    unittest.main()

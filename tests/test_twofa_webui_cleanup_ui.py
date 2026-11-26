"""2FA cleanup presentation contract tests."""
import json
import subprocess
import unittest
from pathlib import Path


class TwofaSecurityCleanupUiTests(unittest.TestCase):
    def test_render_shows_cleanup_steps_and_disables_ineligible_retry_all(self):
        script_path = Path(__file__).resolve().parents[1] / "webui" / "static" / "email_change.js"
        harness = r"""
const fs = require('fs');
const vm = require('vm');
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    id, textContent: '', innerHTML: '', hidden: false, disabled: false,
    classList: { toggle() {} }, setAttribute() {}, addEventListener() {},
  });
  return elements.get(id);
}
globalThis.document = { getElementById: element, querySelectorAll: () => [] };
const source = fs.readFileSync(process.argv[1], 'utf8').replace(
  '  const showRequestError = (message) => {',
  '  globalThis.renderForTest = renderResults;\n  const showRequestError = (message) => {'
);
vm.runInThisContext(source);
const summary = { status: 'uncertain', passkeys_removed: true, logout_all_confirmed: false, removed_count: 2, retryable: false,
  error: 'Đã gửi xóa passkey nhưng chưa xác nhận được passkey đã biến mất.',
  diagnostic: { code: 'passkey_postcondition_unknown', message: 'Đã gửi xóa passkey nhưng chưa xác nhận được passkey đã biến mất.' } };
renderForTest({ status: 'completed', failed: 1, results: [{ email: 'user@example.com', status: 'partial_failure', retryable: false, security_cleanup_required: true, security_cleanup: summary, diagnostic: summary.diagnostic }] }, 'twofa');
const blocked = { html: element('personalResultBody').innerHTML, disabled: element('personalRetryFailed').disabled };
renderForTest({ status: 'completed', failed: 1, results: [{ email: 'user@example.com', status: 'partial_failure', retryable: true, security_cleanup_required: true, security_cleanup: { ...summary, status: 'failed', retryable: true } }] }, 'twofa');
const eligible = { html: element('personalResultBody').innerHTML, disabled: element('personalRetryFailed').disabled };
renderForTest({ status: 'completed', failed: 1, results: [{ email: 'user@example.com', status: 'partial_failure', retryable: true, security_cleanup_required: true, security_cleanup: summary }] }, 'twofa');
const uncertain = { html: element('personalResultBody').innerHTML, disabled: element('personalRetryFailed').disabled };
renderForTest({ status: 'completed', failed: 0, exportable_count: 1, results: [{ email: 'user@example.com', account_id: 7, status: 'success', ok: true, persisted: true, access_token_saved: true, twofa_updated: true, rotation_skipped: true, security_cleanup_required: true, security_cleanup: { status: 'complete', passkeys_removed: true, logout_all_confirmed: true, removed_count: 2 } }] }, 'twofa');
const cleanupOnly = { html: element('personalResultBody').innerHTML, exportDisabled: element('exportChangedAccounts').disabled };
process.stdout.write(JSON.stringify({ blocked, eligible, uncertain, cleanupOnly }));
"""
        completed = subprocess.run(
            ["node", "-e", harness, str(script_path)], capture_output=True, text=True, encoding="utf-8", check=True,
        )
        output = json.loads(completed.stdout)
        self.assertTrue(output["blocked"]["disabled"])
        self.assertNotIn("data-twofa-retry-index", output["blocked"]["html"])
        self.assertIn("passkey", output["blocked"]["html"].lower())
        self.assertIn("đăng xuất", output["blocked"]["html"].lower())
        self.assertIn("passkey_postcondition_unknown", output["blocked"]["html"])
        self.assertIn("personal-info-result-detail", output["blocked"]["html"])
        self.assertFalse(output["eligible"]["disabled"])
        self.assertIn("data-twofa-retry-index", output["eligible"]["html"])
        self.assertTrue(output["uncertain"]["disabled"])
        self.assertNotIn("data-twofa-retry-index", output["uncertain"]["html"])
        self.assertIn("Lần chạy này chỉ tiếp tục dọn bảo mật; mã 2FA đã lưu không được thay đổi.", output["cleanupOnly"]["html"])
        self.assertIn("Dọn bảo mật hoàn tất", output["cleanupOnly"]["html"])
        self.assertTrue(output["cleanupOnly"]["exportDisabled"])

    def test_template_explains_codex_order_and_cleanup_before_export(self):
        template = (Path(__file__).resolve().parents[1] / "webui" / "templates" / "_email_change_tool.html").read_text(encoding="utf-8")
        self.assertIn("trước khi đăng xuất", template)
        self.assertIn("passkey", template.lower())
        self.assertIn("hoàn tất", template)



if __name__ == "__main__":
    unittest.main()

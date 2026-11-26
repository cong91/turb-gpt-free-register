"""Synthetic DOM tests for passkey confirmation and non-interference."""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest

from core import browser_twofa_security_step_up as step_up

_NODE_FIXTURE = r"""
'use strict';
const Module = require('node:module');
const load = Module._load;
Module._load = function(name, ...args) {
  if (/^(?:node:)?(?:net|http|https|tls|dgram|dns|http2|child_process|cluster)$/.test(name)) {
    throw new Error('network and subprocess modules are blocked');
  }
  return load.call(this, name, ...args);
};
const vm = require('node:vm');
const scripts = JSON.parse(process.argv[1]);
const scenario = process.argv[2];
const texts = {
  mfa: 'Remove Multi-factor authentication?',
  mfa_passkey: 'Remove MFA and passkey?',
  generic: 'Remove this item?',
  missing_target: 'Remove passkey?',
  wrong_target: 'Remove passkey Other Key?',
  missing_origin: 'Remove passkey Fixture Key?',
  passkey: 'Remove passkey Fixture Key?',
  security_key: 'Delete security key Fixture Key?',
};
const targetLabel = 'Fixture Key';
const button = {
  tagName: 'BUTTON', disabled: false, textContent: 'Remove', innerText: 'Remove',
  outerHTML: '<button>Remove</button>',
  getAttribute() { return null; },
  getBoundingClientRect() { return {width: 10, height: 10}; },
  getClientRects() { return [1]; },
};
const heading = {
  textContent: texts[scenario], innerText: texts[scenario],
  getBoundingClientRect() { return {width: 10, height: 10}; },
  getClientRects() { return [1]; },
  closest() { return null; },
};
const dialog = {
  tagName: 'DIV', disabled: false, textContent: texts[scenario], innerText: texts[scenario],
  outerHTML: `<div role="dialog"><h2>${texts[scenario]}</h2><button>Remove</button></div>`,
  getAttribute(name) { return name === 'role' ? 'dialog' : null; },
  getBoundingClientRect() { return {width: 10, height: 10}; },
  getClientRects() { return [1]; },
  querySelectorAll(selector) {
    if (selector.startsWith('button,')) return [button];
    if (selector.startsWith('h1,')) return [heading];
    return [];
  },
  contains(element) { return element === button || element === heading; },
};
const location = {
  origin: 'https://chatgpt.com', pathname: '/settings/security', search: '?view=passkeys',
  href: 'https://chatgpt.com/settings/security?view=passkeys',
};
let dialogVisible = false;
const document = {
  body: {}, documentElement: {},
  querySelectorAll(selector) {
    if (selector.startsWith('dialog,')) return dialogVisible ? [dialog] : [];
    return [];
  },
};
const initial = {
  isConnected: true, ownerDocument: document, parentElement: document.body,
  disabled: false, outerHTML: '<button>Remove passkey</button>',
  contains() { return false; },
  getAttribute() { return null; },
  getBoundingClientRect() { return {width: 10, height: 10}; },
  getClientRects() { return [1]; },
};
class MutationObserver {
  disconnect() {}
  observe() {}
  takeRecords() { return []; }
}
const sandbox = {
  document, location, MutationObserver,
  getComputedStyle: () => ({display: 'block', visibility: 'visible'}),
  setTimeout: () => 17,
  clearTimeout: () => {},
  fetch: () => 'synthetic',
};
const timer = sandbox.setTimeout;
const clearTimer = sandbox.clearTimeout;
const request = sandbox.fetch;
const capture = vm.runInNewContext(`(function() {${scripts.capture}\n})`, sandbox);
const captured = capture(initial, 'fixture-origin', 'passkey', targetLabel);
if (scenario === 'missing_origin') {
  vm.runInNewContext('globalThis.__securityCleanupActionOrigin = null', sandbox);
}
dialogVisible = true;
const inspect = vm.runInNewContext(`(function() {${scripts.inspect}\n})`, sandbox);
const result = inspect('passkey', 'fixture-origin');
process.stdout.write(JSON.stringify({
  captured,
  originValid: result.origin_valid,
  confirmationFound: result.confirm_control === button,
  confirmationAbsent: result.confirm_control === null,
  confirmDistinct: result.confirm_distinct,
  timerUnchanged: sandbox.setTimeout === timer,
  clearTimerUnchanged: sandbox.clearTimeout === clearTimer,
  fetchUnchanged: sandbox.fetch === request,
}));
"""


@unittest.skipUnless(shutil.which("node"), "Node.js is required for synthetic DOM fixtures")
class SecurityStepUpDomTests(unittest.TestCase):
    def _scenario(self, scenario):
        scripts = {
            "capture": step_up._CAPTURE_ACTION_ORIGIN_SCRIPT,
            "inspect": step_up._STEP_UP_SCRIPT,
        }
        result = subprocess.run(
            ["node", "-e", _NODE_FIXTURE, json.dumps(scripts), scenario],
            capture_output=True, text=True, check=False, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_passkey_confirmation_requires_positive_passkey_dialog(self):
        for scenario in ("mfa", "mfa_passkey", "generic", "missing_target", "wrong_target"):
            with self.subTest(scenario=scenario):
                state = self._scenario(scenario)
                self.assertTrue(state["captured"])
                self.assertTrue(state["originValid"])
                self.assertTrue(state["confirmationAbsent"])
                self.assertFalse(state["confirmDistinct"])
        for scenario in ("passkey", "security_key"):
            with self.subTest(scenario=scenario):
                state = self._scenario(scenario)
                self.assertTrue(state["captured"])
                self.assertTrue(state["originValid"])
                self.assertTrue(state["confirmationFound"])
                self.assertTrue(state["confirmDistinct"])

    def test_missing_captured_origin_fails_closed(self):
        state = self._scenario("missing_origin")
        self.assertTrue(state["captured"])
        self.assertFalse(state["originValid"])
        self.assertTrue(state["confirmationAbsent"])
        self.assertFalse(state["confirmDistinct"])

    def test_inspection_does_not_wrap_timer_or_network_functions(self):
        state = self._scenario("passkey")
        self.assertTrue(state["timerUnchanged"])
        self.assertTrue(state["clearTimerUnchanged"])
        self.assertTrue(state["fetchUnchanged"])


if __name__ == "__main__":
    unittest.main()

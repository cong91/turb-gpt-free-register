"""Synthetic DOM inspection of passkey loading, rows, and settled empty views."""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest

from core import browser_twofa_security_passkeys as passkeys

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
globalThis.fetch = () => { throw new Error('network is blocked'); };
const vm = require('node:vm');
const script = JSON.parse(process.argv[1]);
const scenario = process.argv[2];
const makeNode = (tag, text = '', attrs = {}) => ({
  tagName: tag, _text: text, attributes: attrs, children: [], parentElement: null,
  disabled: false,
  get textContent() { return this._text + this.children.map(child => child.textContent).join(' '); },
  get innerText() { return this._text + this.children.map(child => child.innerText).join(' '); },
  getAttribute(name) { return Object.hasOwn(this.attributes, name) ? this.attributes[name] : null; },
  getBoundingClientRect() { return {width: 20, height: 20}; },
  getClientRects() { return [1]; },
  contains(other) {
    for (let node = other; node; node = node.parentElement) if (node === this) return true;
    return false;
  },
  querySelectorAll(selector) {
    const selectors = selector.split(',').map(part => part.trim());
    const matches = (node, part) => {
      if (part === '*') return true;
      if (/^[a-z]+$/i.test(part)) return node.tagName === part.toUpperCase();
      if (part === 'a[href]') return node.tagName === 'A' && node.getAttribute('href') !== null;
      const input = part.match(/^input\[type="([^"]+)"\]$/);
      if (input) return node.tagName === 'INPUT' && node.getAttribute('type') === input[1];
      const attr = part.match(/^\[([\w-]+)(?:([*]?=)"([^"]*)"(?:\s+i)?)?\]$/);
      if (!attr) return false;
      const value = node.getAttribute(attr[1]);
      if (value === null) return false;
      if (!attr[2]) return true;
      return attr[2] === '*=' ? value.toLowerCase().includes(attr[3].toLowerCase()) : value === attr[3];
    };
    const found = [];
    const visit = node => {
      for (const child of node.children) {
        if (selectors.some(part => matches(child, part))) found.push(child);
        visit(child);
      }
    };
    visit(this);
    return found;
  },
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; },
});
const append = (parent, child) => { child.parentElement = parent; parent.children.push(child); return child; };
const body = makeNode('BODY');
const root = append(body, makeNode('MAIN', '', scenario === 'root_busy' ? {'aria-busy': 'true'} : {}));
const header = append(root, makeNode('DIV'));
const japanese = scenario === 'japanese_row';
append(header, makeNode('H1', japanese ? 'パスキーとセキュリティキー' : 'Passkeys and security keys'));
append(header, makeNode('P', japanese ? 'アクティブなパスキーとセキュリティキーをすべて表示' : 'See all active passkeys and security keys'));
append(header, makeNode('BUTTON', japanese ? 'パスキーを追加' : 'Add passkey'));
const list = append(root, makeNode('DIV'));
if (scenario === 'empty_list' || scenario === 'row' || scenario === 'semantic_list_row') {
  const ul = append(list, makeNode('UL'));
  if (scenario === 'row' || scenario === 'semantic_list_row') {
    const row = append(ul, makeNode('LI', scenario === 'row' ? 'Synthetic passkey' : '認証キー', {'data-type': 'security-key'}));
    append(row, makeNode('BUTTON', scenario === 'row' ? 'Remove' : 'パスキーの操作', {'aria-haspopup': 'menu'}));
  }
}
if (scenario.startsWith('empty_text') || scenario === 'root_busy') {
  append(list, makeNode('P', 'No passkeys'));
}
if (scenario === 'empty_text_sibling_loading') append(root, makeNode('DIV', 'Loading...'));
if (scenario === 'empty_text_sibling_busy') append(root, makeNode('DIV', '', {'aria-busy': 'true'}));
if (scenario === 'empty_text_progress') append(root, makeNode('DIV', '', {'role': 'progressbar'}));
if (scenario === 'empty_text_skeleton') append(root, makeNode('DIV', '', {'class': 'skeleton'}));
if (scenario === 'explicit_settled') root.attributes['aria-busy'] = 'false';
if (scenario === 'passkey_settled') append(root, makeNode('DIV', '', {'data-passkey-list': '', 'aria-busy': 'false'}));
if (scenario === 'japanese_row') {
  const row = append(list, makeNode('LI', '認証キー', {'data-type': 'security-key'}));
  append(row, makeNode('BUTTON', 'パスキーの操作', {'aria-haspopup': 'menu'}));
}
if (scenario === 'unknown_row') append(list, makeNode('DIV', 'Synthetic credential', {'data-credential-id': 'fixture'}));
if (scenario === 'unrecognized_list_row' || scenario === 'mixed_list_rows') {
  const container = append(root, makeNode('DIV', '', {'data-passkey-list': '', 'aria-busy': 'false'}));
  if (scenario === 'mixed_list_rows') {
    const passkey = append(container, makeNode('DIV', 'Recognized passkey', {'data-type': 'passkey'}));
    append(passkey, makeNode('BUTTON', 'Remove'));
  }
  append(container, makeNode('DIV', 'YubiKey security key'));
}
if (scenario === 'mfa_row' || scenario === 'article_authenticator') {
  append(list, makeNode('P', 'No passkeys'));
  const row = append(list, makeNode(scenario === 'mfa_row' ? 'DIV' : 'ARTICLE',
    scenario === 'mfa_row' ? 'Multi-factor authentication' : 'Authenticator app',
    scenario === 'mfa_row' ? {'data-type': 'mfa', 'class': 'settings-row'} : {}));
  append(row, makeNode('BUTTON', 'Actions for authentication', {'aria-haspopup': 'menu'}));
}
if (scenario === 'identified_row') {
  const row = append(list, makeNode('ARTICLE', 'Fixture security key', {'data-type': 'passkey'}));
  append(row, makeNode('BUTTON', 'Remove'));
}
const document = {body, querySelectorAll(selector) { return body.querySelectorAll(selector); }};
const result = vm.runInNewContext(`(function() {${script}\n})()`, {
  document,
  location: {origin: 'https://chatgpt.com', pathname: '/settings/security', search: '?view=passkeys'},
  getComputedStyle: () => ({display: 'block', visibility: 'visible'}),
});
process.stdout.write(JSON.stringify({
  loaded: result.loaded, loading: result.loading, ambiguous: result.ambiguous,
  empty: result.empty, rowCount: result.rows.length, hasControl: result.delete_control !== null,
}));
"""


@unittest.skipUnless(shutil.which("node"), "Node.js is required for synthetic DOM fixtures")
class SecurityPasskeysDomTests(unittest.TestCase):
    def _inspect(self, scenario):
        result = subprocess.run(
            ["node", "-e", _NODE_FIXTURE, json.dumps(passkeys._PASSKEY_VIEW_SCRIPT), scenario],
            capture_output=True, text=True, check=False, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_empty_text_never_overrides_sibling_or_root_loading(self):
        for scenario in (
            "empty_text_sibling_loading", "empty_text_sibling_busy", "root_busy",
            "empty_text_progress", "empty_text_skeleton",
        ):
            with self.subTest(scenario=scenario):
                state = self._inspect(scenario)
                self.assertTrue(state["loaded"])
                self.assertTrue(state["loading"])
                self.assertFalse(state["empty"])

    def test_empty_requires_positive_settled_evidence(self):
        for scenario in ("empty_text", "passkey_settled"):
            with self.subTest(scenario=scenario):
                state = self._inspect(scenario)
                self.assertTrue(state["loaded"])
                self.assertFalse(state["loading"])
                self.assertTrue(state["empty"])
        for scenario in ("header_only", "empty_list", "explicit_settled"):
            with self.subTest(scenario=scenario):
                state = self._inspect(scenario)
                self.assertTrue(state["loaded"])
                self.assertFalse(state["empty"])

    def test_mfa_and_article_authenticator_never_become_passkeys_or_empty(self):
        for scenario in ("mfa_row", "article_authenticator"):
            with self.subTest(scenario=scenario):
                state = self._inspect(scenario)
                self.assertTrue(state["ambiguous"])
                self.assertFalse(state["empty"])
                self.assertFalse(state["hasControl"])
                self.assertEqual(state["rowCount"], 0)

    def test_explicitly_identified_passkey_row_is_actionable(self):
        state = self._inspect("identified_row")
        self.assertEqual(state["rowCount"], 1)
        self.assertTrue(state["hasControl"])
        self.assertFalse(state["empty"])

    def test_japanese_security_labels_are_actionable(self):
        state = self._inspect("japanese_row")
        self.assertEqual(state["rowCount"], 1)
        self.assertTrue(state["hasControl"])
        self.assertFalse(state["empty"])

    def test_semantic_list_without_explicit_marker_is_actionable(self):
        state = self._inspect("semantic_list_row")
        self.assertTrue(state["loaded"])
        self.assertFalse(state["ambiguous"])
        self.assertEqual(state["rowCount"], 1)
        self.assertTrue(state["hasControl"])
        self.assertFalse(state["empty"])

    def test_nested_passkey_row_and_unknown_row_are_not_empty(self):
        state = self._inspect("row")
        self.assertEqual(state["rowCount"], 1)
        self.assertTrue(state["hasControl"])
        self.assertFalse(state["empty"])
        state = self._inspect("unknown_row")
        self.assertTrue(state["ambiguous"])
        self.assertFalse(state["empty"])

    def test_settled_list_with_unrecognized_credentials_is_ambiguous(self):
        for scenario in ("unrecognized_list_row", "mixed_list_rows"):
            with self.subTest(scenario=scenario):
                state = self._inspect(scenario)
                self.assertTrue(state["ambiguous"])
                self.assertFalse(state["empty"])


if __name__ == "__main__":
    unittest.main()

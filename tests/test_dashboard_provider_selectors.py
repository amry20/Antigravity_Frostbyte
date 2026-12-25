"""Execute dashboard provider selection logic without a browser or network."""
from pathlib import Path
import re
import shutil
import subprocess

import pytest


DASHBOARD = Path(__file__).resolve().parents[1] / "src/frostbyte/static/dashboard.html"


def test_provider_buttons_are_wired() -> None:
    html = DASHBOARD.read_text(encoding="utf-8")
    for attr, provider, handler in (
        ("qprov", "antigravity", "setQuotaProvider"),
        ("qprov", "codex", "setQuotaProvider"),
        ("pprov", "gemini", "setPromptProvider"),
        ("pprov", "codex", "setPromptProvider"),
    ):
        button = re.search(rf'<button\b[^>]*data-{attr}="{provider}"[^>]*>', html)
        assert button is not None
        assert f"{handler}('{provider}', this)" in button.group()
        assert 'aria-pressed="false"' in button.group()


def test_provider_selection_javascript() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to execute dashboard JavaScript")
    html = DASHBOARD.read_text(encoding="utf-8")
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S)
    functions = []
    for name in ("_hasQuotaData", "_resolveQuotaProvider", "_resolvePromptProvider", "setQuotaProvider", "setPromptProvider"):
        match = re.search(rf"^function {name}\([^\n]*\) \{{.*?^\}}", html, re.M | re.S)
        assert match is not None, name
        functions.append(match.group())
    program = r'''
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
for (const script of input.scripts) new vm.Script(script);
function chip() {
  return {active: false, pressed: null,
    classList: {toggle(_, active) {this.owner.active = active;}},
    setAttribute(_, value) {this.pressed = value;}};
}
const quotaChips = [chip(), chip()];
const promptChips = [chip(), chip()];
for (const c of [...quotaChips, ...promptChips]) c.classList.owner = c;
let quotaRenders = 0, promptRenders = 0;
const ctx = {
  quotaProviderFilter: 'auto', promptProviderFilter: 'auto', latestData: {mitm: {}},
  document: {querySelectorAll: s => s.includes('qprov') ? quotaChips : promptChips},
  renderQuotaMeters: () => quotaRenders++,
  renderPromptInspector: () => promptRenders++,
};
vm.createContext(ctx);
vm.runInContext(input.functions.join('\n'), ctx);
const quota = ctx._resolveQuotaProvider, prompt = ctx._resolvePromptProvider;
assert.equal(quota(), 'antigravity');
assert.equal(prompt(null), 'gemini');
assert.equal(quota({codex_quota: {five_hour: {remaining_pct: 0}}}), 'codex');
assert.equal(quota({codex_quota_refresh_available: true}), 'codex');
assert.equal(quota({codex_quota: {}, quota: {}}), 'antigravity');
assert.equal(quota({quota_refresh_available: true, codex_quota_refresh_available: true}), 'antigravity');
assert.equal(prompt({codex_prompt_catalog: {components: [{}]}}), 'codex');
assert.equal(prompt({prompt_catalog: {components: [{}]}, codex_prompt_catalog: {components: [{}]}}), 'gemini');
assert.equal(prompt({prompt_catalog: {components: 'malformed'}, codex_prompt_catalog: {components: []}}), 'gemini');
ctx.setQuotaProvider('codex', quotaChips[1]);
assert.equal(quota({quota_refresh_available: true}), 'codex');
assert.equal(quotaChips[0].pressed, 'false');
assert.equal(quotaChips[1].pressed, 'true');
assert.equal(quotaChips[1].active, true);
ctx.setQuotaProvider('antigravity', quotaChips[0]);
assert.equal(quota({codex_quota_refresh_available: true}), 'antigravity');
assert.equal(quotaChips[1].active, false);
ctx.setPromptProvider('codex', promptChips[1]);
assert.equal(prompt({prompt_catalog: {components: [{}]}}), 'codex');
assert.equal(promptChips[1].pressed, 'true');
ctx.setPromptProvider('gemini', promptChips[0]);
assert.equal(prompt({codex_prompt_catalog: {components: [{}]}}), 'gemini');
assert.equal(promptChips[1].pressed, 'false');
assert.equal(quotaRenders, 2);
assert.equal(promptRenders, 2);
'''
    import json
    result = subprocess.run(
        [node, "-e", program], input=json.dumps({"scripts": scripts, "functions": functions}),
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

"""Execute shared dashboard provider logic with Node, no browser/network."""
import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest

DASHBOARD = Path(__file__).resolve().parents[1] / "src/frostbyte/static/dashboard.html"


def test_one_quota_meter_set_and_no_prompt_provider_buttons():
    html = DASHBOARD.read_text(encoding="utf-8")
    quota = html.split('id="sec-quota"', 1)[1].split('id="panel-quota-history"', 1)[0]
    assert quota.count('role="progressbar"') == 2  # One pair, not two provider-specific rows.
    assert 'id="cgpt-quota-5h-card"' not in html
    assert 'id="cgpt-quota-1w-card"' not in html
    assert 'btn-cgpt-quota-refresh' not in html
    assert 'data-pprov=' not in html
    assert 'setPromptProvider' not in html
    for provider in ('antigravity', 'codex'):
        button = re.search(rf'<button\b[^>]*data-qprov="{provider}"[^>]*>', html)
        assert button is not None
        assert f"setQuotaProvider('{provider}', this)" in button.group()
        assert 'aria-pressed="false"' in button.group()


def test_shared_quota_and_automatic_prompt_selection_javascript():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to execute dashboard JavaScript")
    html = DASHBOARD.read_text(encoding="utf-8")
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S)
    functions = []
    for name in ("_hasQuotaData", "_getCodexQuota", "_resolveQuotaProvider", "_resolvePromptProvider",
                 "setQuotaProvider", "renderQuotaMeters", "renderChatGPTQuota", "refreshQuotaNow"):
        match = re.search(rf"^(?:async )?function {name}\([^\n]*\) \{{.*?^\}}", html, re.M | re.S)
        assert match is not None, name
        functions.append(match.group())
    program = r'''
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
for (const script of input.scripts) new vm.Script(script);
function element() {
  const classes = new Set();
  return {textContent: '', style: {}, dataset: {}, attrs: {}, disabled: false,
    classList: {toggle(k,v) {if(v) classes.add(k); else classes.delete(k);},
      add(k) {classes.add(k);}, remove(k) {classes.delete(k);}},
    setAttribute(k,v) {this.attrs[k] = v;}, getAttribute(k) {return this.attrs[k];}};
}
const elements = new Map();
const quotaChips = [element(), element()];
quotaChips[0].attrs['data-qprov'] = 'antigravity';
quotaChips[1].attrs['data-qprov'] = 'codex';
const meterCalls = [];
let refreshOAuth = 0;
const fetches = [];
const ctx = {
  quotaProviderFilter: 'auto', latestData: {mitm: {}},
  chatGPTQuotaState: {connected: false, quota: null},
  document: {
    querySelectorAll: s => s.includes('qprov') ? quotaChips : [],
    getElementById: id => {
      if (['panel-quota-buckets','quota-buckets-list'].includes(id)) return null;
      if (!elements.has(id)) elements.set(id, element());
      return elements.get(id);
    },
  },
  renderSingleQuotaCard: (...args) => meterCalls.push(args),
  renderQuotaHistory: () => {}, fmtNum: String,
  _applyCgptMeter: (el,pct) => {if(el) el.style.width = pct + '%';},
  _fmtCgptReset: () => 'reset time',
  refreshChatGPTQuota: async force => {assert.equal(force, true); refreshOAuth++;},
  refreshNow: async () => {}, showBanner: () => {},
  fetch: async (url, options) => {fetches.push([url, options]); return {ok:true, json: async () => ({ok:true})};},
};
vm.createContext(ctx);
vm.runInContext(input.functions.join('\n'), ctx);
const quota = ctx._resolveQuotaProvider, prompt = ctx._resolvePromptProvider;
assert.equal(quota(), 'antigravity');
assert.equal(quota({codex_quota:{five_hour:{remaining_pct:0}}}), 'codex');
assert.equal(quota({codex_quota_refresh_available:true}), 'codex');
assert.equal(quota({quota_refresh_available:true,codex_quota_refresh_available:true}), 'antigravity');
assert.equal(prompt(null), 'gemini');
assert.equal(prompt({codex_prompt_catalog:{components:[{}]}}), 'codex');
assert.equal(prompt({prompt_catalog:{components:[{}]}, codex_prompt_catalog:{components:[{}]}}), 'gemini');
assert.equal(prompt({prompt_catalog:{components:'bad'}, codex_prompt_catalog:{components:[]}}), 'gemini');
const catalogs = {
 prompt_catalog: {components:[{}],updated_at:'2026-12-25T03:00:00Z'},
 codex_prompt_catalog: {components:[{}],updated_at:'2026-12-25T04:00:00Z'},
};
assert.equal(prompt(catalogs), 'codex');
catalogs.prompt_catalog.updated_at = '2026-12-25T05:00:00Z';
assert.equal(prompt(catalogs), 'gemini');
assert.equal(prompt({
 prompt_catalog: {components:[{id:'tool:run_command',category:'builtin_tool'}],updated_at:'2026-12-25T03:00:00Z'},
 codex_prompt_catalog: {components:[{id:'sys:untagged',category:'system_block'}],updated_at:'2026-12-25T09:00:00Z'},
}), 'gemini');
assert.equal(prompt({
 prompt_catalog: {components:[{id:'sys:untagged',category:'system_block'}],updated_at:'2026-12-25T09:00:00Z'},
 codex_prompt_catalog: {components:[{id:'tool:shell',category:'builtin_tool'}],updated_at:'2026-12-25T03:00:00Z'},
}), 'codex');
const oauth = {primary:{remaining_percent:0,reset_time_iso:'2026-12-26T00:00:00Z'},
 secondary:{remaining_percent:70}, plan_type:'plus', source:'wham/usage', fetched_at:200};
ctx.renderChatGPTQuota(oauth, true);
assert.equal(quota(), 'codex');
assert.equal(elements.get('quota-5h-label').textContent, 'Codex 5-Hour Quota');
assert.equal(meterCalls.at(-2)[1].remaining_pct, 0);
assert.equal(meterCalls.at(-1)[1].remaining_pct, 70);
assert.equal(elements.get('btn-quota-refresh').disabled, false);
assert.equal(elements.get('byom-cgpt-5h-pct').textContent, '0% left');
const captured = {updated_at:'1970-01-01T00:05:00Z',five_hour:{remaining_pct:25}};
assert.equal(ctx._getCodexQuota({codex_quota:captured}), captured);
captured.updated_at = '1970-01-01T00:01:00Z';
assert.equal(ctx._getCodexQuota({codex_quota:captured}).five_hour.remaining_pct, 0);
ctx.setQuotaProvider('antigravity', quotaChips[0]);
assert.equal(quotaChips[0].attrs['aria-pressed'], 'true');
ctx.renderChatGPTQuota(oauth, true); // async poll must NOT override selected provider
assert.equal(elements.get('quota-5h-label').textContent, 'Antigravity 5-Hour Quota');
assert.equal(meterCalls.at(-2)[1], undefined);
ctx.setQuotaProvider('codex', quotaChips[1]);
assert.equal(quotaChips[1].attrs['aria-pressed'], 'true');
assert.equal(meterCalls.at(-2)[1].remaining_pct, 0);
(async () => {
 await ctx.refreshQuotaNow();
 assert.equal(refreshOAuth, 1);
 assert.equal(fetches.length, 0);
 ctx.latestData.mitm.codex_quota_refresh_available = true;
 await ctx.refreshQuotaNow();
 assert.equal(fetches[0][0], '/api/quota/refresh?provider=codex');
 assert.equal(fetches[0][1].method, 'POST');
 ctx.renderChatGPTQuota(null, false);
 assert.equal(ctx.chatGPTQuotaState.quota, null);
 assert.equal(meterCalls.at(-2)[1], undefined); // clear OAuth data on logout
 assert.equal(elements.get('byom-cgpt-5h-pct').textContent, '—');
})().catch(e => {console.error(e);process.exitCode=1;});
'''
    result = subprocess.run([node, '-e', program],
                            input=json.dumps({'scripts': scripts, 'functions': functions}),
                            capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_headshot_and_office3d_tabs_dom_and_js_integrity() -> None:
    """Regression guard for #sec-headshot panel-head closing div, setTab('office3d') branch, and loadHeadshotLog limitSel."""
    html = DASHBOARD.read_text(encoding='utf-8')

    # 1. #sec-headshot .panel-head must close cleanly before .hs-kpi-grid
    idx_sec = html.index('<section id="sec-headshot"')
    idx_kpi = html.index('<div class="hs-kpi-grid"', idx_sec)
    head_seg = html[idx_sec:idx_kpi]
    assert len(re.findall(r'<div\b', head_seg)) == len(re.findall(r'</div\s*>', head_seg))

    # 2. Both #sec-headshot and #sec-office3d must have balanced <div> tags
    for sec_id in ('sec-headshot', 'sec-office3d'):
        m = re.search(rf'<section id="{sec_id}"[\s\S]*?</section>', html)
        assert m is not None
        seg = m.group(0)
        assert len(re.findall(r'<div\b', seg)) == len(re.findall(r'</div\s*>', seg))

    # 3. setTab must keep headshot and office3d in separate else-if branches
    assert "} else if (tab === 'office3d') {" in html
    hs_branch_start = html.index("} else if (tab === 'headshot') {")
    off_branch_start = html.index("} else if (tab === 'office3d') {", hs_branch_start)
    hs_branch = html[hs_branch_start:off_branch_start]
    assert "secHeadshot.classList.remove('is-hidden')" in hs_branch
    assert "secOffice3d.classList.remove('is-hidden')" not in hs_branch

    # 4. loadHeadshotLog must declare limitSel before referencing it
    m_fn = re.search(r'async function loadHeadshotLog\(\)\s*\{[\s\S]*?const limit\s*=', html)
    assert m_fn is not None
    assert "const limitSel = document.getElementById('headshot-limit-select');" in m_fn.group(0)
    assert "_headshotLastPollTs = Date.now();" in m_fn.group(0)

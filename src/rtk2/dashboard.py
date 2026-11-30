"""Lightweight local web dashboard for monitoring Super RTK (`rtk2`) & MITM proxy."""

from __future__ import annotations

import json
import socket
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__
from .config import Config
from .ledger import SavingsLedger
from .plugin_installer import default_plugin_target_dir, validate_plugin_dir


def _is_port_open(host: str, port: int, timeout: float = 0.2) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _read_jsonl(path: Path, limit: int | None = None) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
    except OSError:
        return []
    if limit is not None and len(rows) > limit:
        return rows[-limit:]
    return rows


def _read_tail_lines(path: Path, limit: int = 30) -> list[str]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return lines[-limit:]


def collect_metrics(
    config: Config,
    *,
    mitm_dir: Path | None = None,
    mitm_port: int = 8082,
) -> dict[str, Any]:
    """Collect CLI ledger, MITM proxy ledger/debug, and runtime health metrics."""
    ledger = SavingsLedger(config.ledger_path)
    cli_summary = ledger.summarize(top_n=10)
    cli_events = ledger.read_events()
    recent_cli = list(reversed(cli_events[-25:]))

    m_dir = mitm_dir or (config.data_dir / "mitm")
    mitm_events = _read_jsonl(m_dir / "ledger.jsonl")
    mitm_raw_chars = sum(int(ev.get("raw_chars", 0)) for ev in mitm_events)
    mitm_out_chars = sum(int(ev.get("out_chars", 0)) for ev in mitm_events)
    mitm_chars_saved = max(0, mitm_raw_chars - mitm_out_chars)
    mitm_tokens_saved = mitm_chars_saved // 4
    mitm_frozen_hits = sum(
        1 for ev in mitm_events if not ev.get("fresh") and not ev.get("extended")
    )
    mitm_rewrites = sum(
        1 for ev in mitm_events if ev.get("fresh") or ev.get("extended")
    )

    frozen_count = 0
    frozen_path = m_dir / "frozen_prefixes.json"
    if frozen_path.is_file():
        try:
            fdata = json.loads(frozen_path.read_text(encoding="utf-8"))
            if isinstance(fdata, dict):
                frozen_count = len(fdata)
        except (OSError, json.JSONDecodeError):
            pass

    plugin_dir = default_plugin_target_dir()
    plugin_installed = plugin_dir.is_dir()
    plugin_issues = validate_plugin_dir(plugin_dir) if plugin_installed else ["Not installed"]

    total_tokens_saved = int(cli_summary.get("total_est_tokens_saved", 0)) + mitm_tokens_saved

    return {
        "version": __version__,
        "runtime": {
            "mitm_active": _is_port_open("127.0.0.1", mitm_port),
            "mitm_port": mitm_port,
            "plugin_installed": plugin_installed,
            "plugin_healthy": plugin_installed and len(plugin_issues) == 0,
            "plugin_issues": plugin_issues,
        },
        "totals": {
            "est_tokens_saved": total_tokens_saved,
            "cli_tokens_saved": int(cli_summary.get("total_est_tokens_saved", 0)),
            "mitm_tokens_saved": mitm_tokens_saved,
        },
        "cli": {
            "summary": cli_summary,
            "recent": recent_cli,
        },
        "mitm": {
            "requests": len(mitm_events),
            "rewrites": mitm_rewrites,
            "frozen_hits": mitm_frozen_hits,
            "frozen_prefixes": frozen_count,
            "raw_chars": mitm_raw_chars,
            "out_chars": mitm_out_chars,
            "chars_saved": mitm_chars_saved,
            "est_tokens_saved": mitm_tokens_saved,
            "recent": list(reversed(mitm_events[-25:])),
            "debug_tail": list(reversed(_read_tail_lines(m_dir / "debug.jsonl", limit=30))),
        },
    }


_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Super RTK (rtk2) — Live Monitor</title>
<style>
  :root {
    --bg: #0b1020;
    --panel: #131a2e;
    --panel-alt: #18223d;
    --border: #253256;
    --text: #e6ecff;
    --muted: #93a3c8;
    --accent: #38bdf8;
    --green: #34d399;
    --amber: #fbbf24;
    --red: #f87171;
    --purple: #a78bfa;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
  }
  .wrap { max-width: 1280px; margin: 0 auto; padding: 20px; }
  header {
    display: flex; flex-wrap: wrap; gap: 12px; align-items: center;
    justify-content: space-between; margin-bottom: 20px;
    padding-bottom: 14px; border-bottom: 1px solid var(--border);
  }
  .title { display: flex; align-items: center; gap: 12px; }
  .title h1 { margin: 0; font-size: 20px; font-weight: 700; letter-spacing: -0.02em; }
  .badges { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .badge {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
    background: var(--panel-alt); border: 1px solid var(--border); color: var(--muted);
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); }
  .dot.on { background: var(--green); box-shadow: 0 0 8px var(--green); }
  .dot.off { background: var(--red); }
  .controls { display: flex; gap: 8px; align-items: center; }
  button {
    background: var(--panel-alt); color: var(--text); border: 1px solid var(--border);
    padding: 6px 12px; border-radius: 8px; font-size: 12px; font-weight: 600; cursor: pointer;
  }
  button:hover { border-color: var(--accent); }
  button.active { background: rgba(56,189,248,0.14); border-color: var(--accent); color: var(--accent); }

  .kpis {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 14px; margin-bottom: 20px;
  }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 16px;
  }
  .card-label { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
  .card-val { font-size: 28px; font-weight: 700; margin: 6px 0 4px; color: var(--text); }
  .card-sub { font-size: 12px; color: var(--muted); }
  .val-accent { color: var(--accent); }
  .val-green { color: var(--green); }
  .val-purple { color: var(--purple); }

  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 16px; }
  @media (max-width: 960px) { .grid-2 { grid-template-columns: 1fr; } }

  .panel {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    padding: 16px; overflow: hidden;
  }
  .panel h2 { margin: 0 0 12px; font-size: 15px; font-weight: 600; display: flex; justify-content: space-between; }
  .panel h2 span { font-size: 12px; font-weight: 400; color: var(--muted); }

  .table-wrap { overflow-x: auto; max-height: 360px; overflow-y: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }
  th { color: var(--muted); font-weight: 600; position: sticky; top: 0; background: var(--panel); }
  td.mono, .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  .cmd-cell { max-width: 340px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .pill {
    display: inline-block; padding: 2px 7px; border-radius: 6px; font-size: 11px; font-weight: 600;
    background: var(--panel-alt); border: 1px solid var(--border);
  }
  .pill.green { color: var(--green); border-color: rgba(52,211,153,0.35); }
  .pill.amber { color: var(--amber); border-color: rgba(251,191,36,0.35); }
  .pill.red { color: var(--red); border-color: rgba(248,113,113,0.35); }
  .pill.blue { color: var(--accent); border-color: rgba(56,189,248,0.35); }

  .logs {
    background: #080c18; border: 1px solid var(--border); border-radius: 8px;
    padding: 10px; max-height: 220px; overflow-y: auto; font-size: 11.5px; color: #b9c6e4;
    white-space: pre-wrap; word-break: break-word;
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="title">
      <h1>Super RTK (rtk2) Monitor</h1>
      <div class="badges">
        <span class="badge"><span id="dot-plugin" class="dot"></span><span id="lbl-plugin">Plugin</span></span>
        <span class="badge"><span id="dot-mitm" class="dot"></span><span id="lbl-mitm">MITM :8082</span></span>
      </div>
    </div>
    <div class="controls">
      <span id="last-updated" class="card-sub">Loading...</span>
      <button id="btn-auto" class="active" onclick="toggleAuto()">Auto 3s: ON</button>
      <button onclick="refreshNow()">Refresh</button>
    </div>
  </header>

  <section class="kpis">
    <div class="card">
      <div class="card-label">Total Est. Tokens Saved</div>
      <div id="kpi-total-tokens" class="card-val val-accent">0</div>
      <div id="kpi-total-sub" class="card-sub">CLI + MITM combined</div>
    </div>
    <div class="card">
      <div class="card-label">CLI Hook Condenser</div>
      <div id="kpi-cli-tokens" class="card-val val-green">0</div>
      <div id="kpi-cli-sub" class="card-sub">0 commands</div>
    </div>
    <div class="card">
      <div class="card-label">MITM Context Summarizer</div>
      <div id="kpi-mitm-tokens" class="card-val val-purple">0</div>
      <div id="kpi-mitm-sub" class="card-sub">0 requests</div>
    </div>
    <div class="card">
      <div class="card-label">Cache & Frozen Hits</div>
      <div id="kpi-hits" class="card-val">0</div>
      <div id="kpi-hits-sub" class="card-sub">CLI cache + MITM prefix hits</div>
    </div>
  </section>

  <section class="grid-2">
    <div class="panel">
      <h2>Recent CLI Commands <span id="cli-count"></span></h2>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Time</th><th>Command</th><th>Bytes</th><th>Saved</th><th>Mode</th></tr></thead>
          <tbody id="tbl-cli"></tbody>
        </table>
      </div>
    </div>

    <div class="panel">
      <h2>Recent MITM Intercepts <span id="mitm-count"></span></h2>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Time</th><th>Msgs / Bnd</th><th>Chars</th><th>Status</th></tr></thead>
          <tbody id="tbl-mitm"></tbody>
        </table>
      </div>
    </div>
  </section>

  <section class="grid-2">
    <div class="panel">
      <h2>Top Token-Saving Commands</h2>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Command</th><th>Runs</th><th>Bytes</th><th>Est. Saved</th></tr></thead>
          <tbody id="tbl-top"></tbody>
        </table>
      </div>
    </div>

    <div class="panel">
      <h2>MITM Live Debug Log <span>latest 30 lines</span></h2>
      <div id="mitm-debug" class="logs mono">No debug logs yet.</div>
    </div>
  </section>
</div>

<script>
let autoRefresh = true;
let timer = null;

function fmtNum(n) { return Number(n || 0).toLocaleString(); }
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function shortTime(ts) {
  if (!ts) return '-';
  const t = ts.indexOf('T');
  return t !== -1 ? ts.slice(t + 1, t + 9) : ts.slice(0, 19);
}

async function refreshNow() {
  try {
    const res = await fetch('/api/metrics');
    const data = await res.json();
    render(data);
    document.getElementById('last-updated').textContent = 'Updated ' + new Date().toLocaleTimeString();
  } catch (e) {
    document.getElementById('last-updated').textContent = 'Disconnected';
  }
}

function toggleAuto() {
  autoRefresh = !autoRefresh;
  const btn = document.getElementById('btn-auto');
  btn.textContent = autoRefresh ? 'Auto 3s: ON' : 'Auto 3s: OFF';
  btn.classList.toggle('active', autoRefresh);
}

function render(d) {
  const rt = d.runtime || {};
  document.getElementById('dot-plugin').className = 'dot ' + (rt.plugin_healthy ? 'on' : 'off');
  document.getElementById('lbl-plugin').textContent = rt.plugin_healthy ? 'Plugin OK' : 'Plugin Issue';
  document.getElementById('dot-mitm').className = 'dot ' + (rt.mitm_active ? 'on' : 'off');
  document.getElementById('lbl-mitm').textContent = `MITM :${rt.mitm_port || 8082} ` + (rt.mitm_active ? 'ON' : 'OFF');

  const totals = d.totals || {};
  const cliSum = (d.cli && d.cli.summary) || {};
  const mitm = d.mitm || {};

  document.getElementById('kpi-total-tokens').textContent = fmtNum(totals.est_tokens_saved);
  document.getElementById('kpi-total-sub').textContent =
    `CLI: ${fmtNum(totals.cli_tokens_saved)} | MITM: ${fmtNum(totals.mitm_tokens_saved)}`;

  document.getElementById('kpi-cli-tokens').textContent = fmtNum(cliSum.total_est_tokens_saved);
  document.getElementById('kpi-cli-sub').textContent =
    `${fmtNum(cliSum.total_commands)} cmds (${cliSum.savings_percent || 0}% byte reduction)`;

  document.getElementById('kpi-mitm-tokens').textContent = fmtNum(mitm.est_tokens_saved);
  document.getElementById('kpi-mitm-sub').textContent =
    `${fmtNum(mitm.requests)} reqs (${fmtNum(mitm.rewrites)} rewrites, ${fmtNum(mitm.frozen_prefixes)} frozen)`;

  const totalHits = Number(cliSum.cache_hits || 0) + Number(mitm.frozen_hits || 0);
  document.getElementById('kpi-hits').textContent = fmtNum(totalHits);
  document.getElementById('kpi-hits-sub').textContent =
    `CLI cache: ${fmtNum(cliSum.cache_hits)} | MITM frozen: ${fmtNum(mitm.frozen_hits)}`;

  // CLI recent
  const cliRows = (d.cli && d.cli.recent) || [];
  document.getElementById('cli-count').textContent = `latest ${cliRows.length}`;
  document.getElementById('tbl-cli').innerHTML = cliRows.map(r => {
    const strat = r.cached ? '<span class="pill blue">cache</span>' :
      (r.exit_code !== 0 ? `<span class="pill red">${esc(r.strategy)} (${r.exit_code})</span>` :
      `<span class="pill green">${esc(r.strategy)}</span>`);
    return `<tr>
      <td class="mono">${esc(shortTime(r.ts))}</td>
      <td class="mono cmd-cell" title="${esc(r.cmd)}">${esc(r.cmd)}</td>
      <td class="mono">${fmtNum(r.raw_bytes)}→${fmtNum(r.out_bytes)}</td>
      <td class="mono">~${fmtNum(r.est_tokens_saved)}</td>
      <td>${strat}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="5" style="color:var(--muted)">No CLI events yet.</td></tr>';

  // MITM recent
  const mitmRows = mitm.recent || [];
  document.getElementById('mitm-count').textContent = `latest ${mitmRows.length}`;
  document.getElementById('tbl-mitm').innerHTML = mitmRows.map(r => {
    let badge = '<span class="pill blue">frozen hit</span>';
    if (r.fresh) badge = '<span class="pill green">fresh</span>';
    else if (r.extended) badge = '<span class="pill amber">extended</span>';
    const chars = (r.raw_chars || r.out_chars) ? `${fmtNum(r.raw_chars)}→${fmtNum(r.out_chars)}` : 'cached prefix';
    return `<tr>
      <td class="mono">${esc(shortTime(r.ts))}</td>
      <td class="mono">${fmtNum(r.messages)} / ${fmtNum(r.boundary)}</td>
      <td class="mono">${chars}</td>
      <td>${badge}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="4" style="color:var(--muted)">No MITM intercepts yet.</td></tr>';

  // Top commands
  const topRows = cliSum.top_commands || [];
  document.getElementById('tbl-top').innerHTML = topRows.map(r => `<tr>
    <td class="mono cmd-cell" title="${esc(r.cmd)}">${esc(r.cmd)}</td>
    <td class="mono">${fmtNum(r.count)}x</td>
    <td class="mono">${fmtNum(r.raw_bytes)}→${fmtNum(r.out_bytes)}</td>
    <td class="mono">~${fmtNum(r.est_tokens_saved)}</td>
  </tr>`).join('') || '<tr><td colspan="4" style="color:var(--muted)">No data yet.</td></tr>';

  const dbg = (mitm.debug_tail || []).join('\\n');
  document.getElementById('mitm-debug').textContent = dbg || 'No debug logs yet.';
}

refreshNow();
timer = setInterval(() => { if (autoRefresh) refreshNow(); }, 3000);
</script>
</body>
</html>
"""


def render_dashboard_html() -> str:
    """Return the self-contained dashboard HTML page."""
    return _DASHBOARD_HTML


def make_handler(config: Config, *, mitm_dir: Path | None = None, mitm_port: int = 8082):
    """Create a request handler bound to the given Config."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in {"/", "/index.html"}:
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", render_dashboard_html().encode("utf-8"))
                return
            if path == "/api/metrics":
                payload = collect_metrics(config, mitm_dir=mitm_dir, mitm_port=mitm_port)
                self._send(
                    HTTPStatus.OK,
                    "application/json; charset=utf-8",
                    json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                )
                return
            self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")

    return _Handler


def serve_dashboard(
    config: Config,
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    mitm_port: int = 8082,
    open_browser: bool = True,
) -> int:
    """Start the blocking HTTP dashboard server until interrupted."""
    server = ThreadingHTTPServer((host, port), make_handler(config, mitm_port=mitm_port))
    url = f"http://{host}:{server.server_port}/"
    print(f"Super RTK Monitor running at {url} (Press Ctrl+C to stop)", flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0

<div align="center">

# AntigravityFrozenByte

**Keep the prefix frozen. Cut the token burn.**

A zero-dependency CLI condenser, `PreToolUse` hook, and cache-stable MITM prefix summarizer for **Antigravity IDE** and **Gemini CLI**.

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Zero Runtime Deps](https://img.shields.io/badge/dependencies-zero-22C55E?style=flat-square)](#architecture)
[![Prompt Cache Safe](https://img.shields.io/badge/prompt%20cache-byte--stable-38BDF8?style=flat-square)](#layer-2--mitm-prefix-summarizer)
[![Tests](https://img.shields.io/badge/tests-42%20passed-22C55E?style=flat-square)](#development--benchmarks)

[Architecture](Architecture.md) · [Quick Start](#quick-start) · [Benchmarks](#benchmarks) · [CLI Reference](#cli-reference) · [Configuration](#configuration)

</div>

---

## Why AntigravityFrozenByte?

Agentic coding sessions burn tokens in two places:

1. **Noisy tool outputs** (test logs, directory trees, ANSI spinners, verbose build dumps) bloat the conversation immediately.
2. **Cumulative history replay** re-sends every previous turn on every new model step — turning long debugging sessions into an exponential token tax.

**AntigravityFrozenByte (`frozenbyte`)** attacks both layers without touching server-side prompt caching:

- **Layer 1 (`PreToolUse` Hook + CLI Condenser)** intercepts `run_command` before execution and shrinks noisy output *before* it ever enters the conversation context, backed by a read-only TTL cache.
- **Layer 2 (MITM Prefix Summarizer)** intercepts outgoing `generateContent` / `streamGenerateContent` payloads, freezes summarized older turns into a byte-identical prefix (`FrozenPrefixStore`), and leaves the active tail (`12` messages) untouched.

---

## Architecture

```mermaid
flowchart LR
    IDE["Antigravity IDE / Gemini CLI"] -->|PreToolUse stdin JSON| HOOK["frozenbyte hook"]
    HOOK -->|overwrite CommandLine| EXEC["frozenbyte exec"]
    EXEC -->|hit| CACHE["TTL Cache (300s)"]
    EXEC -->|miss| COND["Level 1 Condenser"]
    COND --> LEDGER["Savings Ledger (JSONL)"]
    CACHE --> LEDGER

    IDE -->|HTTPS_PROXY :8082| MITM["mitmdump + FrozenByteMitmAddon"]
    MITM --> REW["PrefixRewriter (V1)"]
    REW <--> STORE["FrozenPrefixStore"]
    REW -->|select_key_lines| API["Gemini / CloudCode API"]
    MITM --> LEDGER

    SUP["Single-Window Supervisor (frozenbyte serve)"] -->|Windows Job Object| MITM
    SUP -->|in-process HTTP| UI["Live Monitor UI :8787"]
    LEDGER --> UI
```

See [Architecture.md](Architecture.md) for the full design specification, protocol safety rules, and module breakdown.

---

## Key Features

### Layer 1 — `PreToolUse` Hook & Deterministic Condenser
- **Zero-friction `run_command` interception**: Rewrites shell commands via `PreToolUse` `overwrite.CommandLine` to `frozenbyte exec --b64 ...`, preserving original exit codes and stderr/stdout streams.
- **Smart deterministic condensation**: Strips ANSI escapes, carriage-return spinners, and PowerShell CLIXML noise; deduplicates repeated lines; summarizes JSON/JSONL while keeping error entries; and truncates with head+tail retention that preserves tracebacks, assertions, and test summaries.
- **Safe TTL caching (`CommandCache`)**: Caches single read-only commands (`git status`, `git diff`, `rg`, `grep`, `ls`, `Get-ChildItem`, etc.) by `SHA-256(cmd + cwd)` — safely allowing quoted regex alternation (`rg -n "foo|bar"`) while blocking unquoted pipes, redirects, and chaining.
- **Optional semantic fallback**: Enable `FROZENBYTE_LLM=1` with `GEMINI_API_KEY` for Gemini Flash fallback on oversized unstructured dumps (strict timeout + fail-open).

### Layer 2 — MITM Prefix Summarizer
- **Byte-identical prompt cache preservation**: Chain-hashes conversation prefixes (`0..k`) and freezes rewritten segments in `frozen_prefixes.json`. Boundaries advance in batches (`extend_min = 8`), yielding repeated **`frozen hit`** responses so upstream prompt caching stays hot.
- **Single/two-turn large payload support (`n < 3`)**: Seeded part-level prefix freezing keeps giant single-turn payloads stable across appended parts.
- **V1 `select_key_lines()` pipeline (`O(n·K)`)**: Normalizes timestamps, UUIDs, hex tokens, and numbers to fold `"differ-by-one-number"` spam into `[×N]`, scores rare terms + error/summary signals, and packs non-redundant lines via deterministic MMR (`λ = 0.7`) in chronological order.
- **Tool-aware budgets**: Preserves `functionCall` and `thought` / `thoughtSignature` parts verbatim, uses `400` chars for noisy command logs, and grants `900` chars to code-reading tools (`read_file`, `view_file`, `sqz_read_file`, `get_code_snippet`) to prevent costly re-read loops.

### Operations & Live Telemetry
- **Single-window Windows supervisor (`frozenbyte serve`)**: Runs the MITM proxy (hidden via `CREATE_NO_WINDOW`) and the live web monitor in one process bound to a Windows **Job Object** (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`). Closing the console window cleanly terminates all child processes with zero orphans.
- **Built-in Web Dashboard (`http://127.0.0.1:8787/`)**: Zero-dependency live observability UI with CLI + MITM token savings KPIs, savings breakdown chart, filterable command/log tables, cache-hit pulse sparkline, and dark/light theme support.

---

## Benchmarks

Measured with [tools/bench_mitm.py](tools/bench_mitm.py) replaying a real 519-step (`176` API snapshots) Antigravity session:

| Metric | Result | Target |
|---|---|---|
| **Log / CLI / Model Text Reduction** | **−78.0%** (`369,426 → 81,161` chars) | ≥ 70% |
| **Total Wire Payload Reduction** | **−56.2%** (`120.08M → 52.54M` chars) | — |
| **Proxy Overhead Latency (`p50` / `p95`)** | **`4.47 ms` / `38.34 ms`** | < 50 ms |
| **Frozen Prefix Cache Hits** | **`117 / 176` requests** | Dominant |

---

## Quick Start

### 1. Install the Package & Plugin

```powershell
# Clone & install in editable mode (Python 3.11+, zero runtime deps)
pip install -e .

# Install the self-contained Antigravity / Gemini CLI plugin to ~/.gemini/config/plugins/frozenbyte
frozenbyte install-plugin

# Verify environment and plugin health
frozenbyte doctor
```

> **Note:** Reload Antigravity IDE / Gemini CLI once after running `frozenbyte install-plugin` to activate the `PreToolUse` hook.

### 2. Launch All-in-One Monitor & MITM Proxy (Optional Layer 2)

For MITM history summarization, install [`mitmproxy`](https://mitmproxy.org/) (`mitmdump` on `PATH`) and run:

```powershell
# Single-window supervisor (MITM :8082 + Web UI :8787 + Antigravity IDE)
.\Start-FrozenByte.bat

# Or invoke the supervisor CLI directly
frozenbyte serve --port 8787 --mitm-port 8082 --launch-ide
```

Close the single console window (`X` or `Ctrl+C`) to stop both the MITM proxy and Web UI cleanly.

---

## CLI Reference

| Command | Description |
|---|---|
| `frozenbyte hook` | Run as an Antigravity / Gemini CLI `PreToolUse` stdin/stdout JSON hook |
| `frozenbyte exec -- <cmd>` | Execute a shell command through the cache, condenser, and ledger |
| `frozenbyte bypass -- <cmd>` | Execute a command directly without condensation |
| `frozenbyte read <path> [--start N] [--end M]` | Read and condense a local file |
| `frozenbyte stats [--json]` | Print token savings aggregated from the JSONL ledger |
| `frozenbyte ui [--port 8787]` | Start only the local Web Monitor UI (`http://127.0.0.1:8787/`) |
| `frozenbyte serve [--launch-ide]` | Start MITM proxy + Web UI in a single supervised console window |
| `frozenbyte flush` | Clear the idempotent command TTL cache |
| `frozenbyte install-plugin` | Bundle & install the plugin into `~/.gemini/config/plugins/frozenbyte/` |
| `frozenbyte doctor` | Inspect CLI, ledger, and plugin health |

---

## Configuration

### CLI Hook & Condenser

| Variable | Default | Description |
|---|---|---|
| `FROZENBYTE_MAX_BYTES` | `4096` | Target output ceiling in bytes for Level 1 condensation |
| `FROZENBYTE_CACHE_TTL` | `300` | TTL in seconds for idempotent command caching |
| `FROZENBYTE_DATA_DIR` | `%LOCALAPPDATA%\frozenbyte` | Directory for `cache/`, `ledger.jsonl`, and `mitm/` |
| `FROZENBYTE_BYPASS` | `0` | Set to `1` to bypass condensation globally |
| `FROZENBYTE_GUARD_READS` | `0` | Set to `1` to block un-ranged file reads exceeding line limit |
| `FROZENBYTE_GUARD_READ_MAX_LINES` | `200` | Line threshold when `FROZENBYTE_GUARD_READS=1` |
| `FROZENBYTE_GUARD_URLS` | `0` | Set to `1` to guard direct `read_url_content` calls |
| `FROZENBYTE_LLM` | `0` | Set to `1` to enable optional Gemini Flash Level 2 condensation |
| `FROZENBYTE_LLM_MIN_BYTES` | `8192` | Minimum raw output bytes required before invoking Level 2 |
| `FROZENBYTE_LLM_TIMEOUT` | `3.0` | Timeout in seconds for Level 2 requests |

### MITM Prefix Summarizer

| Variable | Default | Description |
|---|---|---|
| `FROZENBYTE_MITM_TAIL_KEEP` | `12` | Number of newest messages preserved verbatim |
| `FROZENBYTE_MITM_MIN_MESSAGES` | `20` | Minimum message count before prefix rewriting activates |
| `FROZENBYTE_MITM_MIN_CHARS` | `24000` | Minimum payload size to trigger dynamic rewriting even when `n < 20` |
| `FROZENBYTE_MITM_EXTEND_MIN` | `8` | Minimum new messages before advancing the frozen prefix boundary |
| `FROZENBYTE_MITM_RESPONSE_BUDGET` | `400` | Max condensed chars for non-read tool responses (`900` for file-read tools) |

---

## Development & Benchmarks

```powershell
# Run the full test suite (42 unit & e2e tests)
python -m pytest -v

# Replay an Antigravity transcript to compare baseline vs V1 summarizer performance
python tools/bench_mitm.py "<path-to-transcript.jsonl>" --mode compare
```

### Project Structure

```text
├── src/frozenbyte/
│   ├── cli.py               # CLI entrypoint (`frozenbyte`)
│   ├── hook.py              # PreToolUse stdin/stdout JSON protocol handler
│   ├── runner.py            # Subprocess execution, cache & ledger integration
│   ├── condenser.py         # Level 1 deterministic condenser
│   ├── llm_condenser.py     # Optional Level 2 Gemini Flash semantic fallback
│   ├── cache.py             # Read-only TTL command cache
│   ├── ledger.py            # JSONL telemetry & stats reporting
│   ├── mitm_summarizer.py   # V1 select_key_lines(), PrefixRewriter & FrozenPrefixStore
│   ├── dashboard.py         # Live web monitoring UI & /api/metrics server
│   ├── supervisor.py        # Single-window Windows Job Object supervisor
│   └── plugin_installer.py  # Self-contained plugin bundler & validator
├── plugin/                  # Antigravity / Gemini CLI plugin bundle template
├── tools/
│   ├── bench_mitm.py        # Offline transcript replay benchmark
│   └── mitm/
│       ├── frozenbyte_mitm_addon.py
│       └── Start-FrozenByte-mitm.bat
├── tests/                   # Unit & end-to-end test suite
├── Start-FrozenByte.bat     # All-in-one Windows launcher
└── Architecture.md          # Detailed system architecture
```

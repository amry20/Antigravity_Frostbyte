<div align="center">

# AntigravityFrostByte

**Keep the prefix frozen. Cut the token burn.**

A zero-dependency CLI condenser, `PreToolUse` hook, and cache-stable MITM prefix summarizer for **Antigravity IDE** and **Gemini CLI**.

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Zero Runtime Deps](https://img.shields.io/badge/dependencies-zero-22C55E?style=flat-square)](#architecture)
[![Prompt Cache Safe](https://img.shields.io/badge/prompt%20cache-byte--stable-38BDF8?style=flat-square)](#layer-2--mitm-prefix-summarizer)
[![Tests](https://img.shields.io/badge/tests-1177%20collected-22C55E?style=flat-square)](#development--benchmarks)

[Architecture](Architecture.md) · [Quick Start](#quick-start) · [Benchmarks](#benchmarks) · [CLI Reference](#cli-reference) · [Configuration](#configuration)

</div>

---

## Why AntigravityFrostByte?

Agentic coding sessions burn tokens in two places:

1. **Noisy tool outputs** (test logs, directory trees, ANSI spinners, verbose build dumps) bloat the conversation immediately.
2. **Cumulative history replay** re-sends every previous turn on every new model step — turning long debugging sessions into an exponential token tax.

**AntigravityFrostByte (`frostbyte`)** attacks both layers without touching server-side prompt caching:

- **Layer 1 (`PreToolUse` Hook + CLI Condenser)** intercepts `run_command` before execution and shrinks noisy output *before* it ever enters the conversation context, backed by a read-only TTL cache.
- **Layer 2 (MITM Prefix Summarizer)** intercepts outgoing `generateContent` / `streamGenerateContent` payloads, freezes summarized older turns into a byte-identical prefix (`FrozenPrefixStore`), and condenses oversized command results in the active tail deterministically.

---

## Architecture

```mermaid
flowchart LR
    IDE["Antigravity IDE / Gemini CLI"] -->|PreToolUse stdin JSON| HOOK["frostbyte hook"]
    HOOK -->|overwrite CommandLine| EXEC["frostbyte exec"]
    EXEC -->|hit| CACHE["TTL Cache (300s)"]
    EXEC -->|miss| COND["Level 1 Condenser"]
    COND --> LEDGER["Savings Ledger (JSONL)"]
    CACHE --> LEDGER

    IDE -->|HTTPS_PROXY :8082| MITM["mitmdump + FrostByteMitmAddon"]
    MITM --> REW["PrefixRewriter (V1)"]
    REW <--> STORE["FrozenPrefixStore"]
    REW -->|select_key_lines| API["Gemini / CloudCode API"]
    MITM --> LEDGER

    SUP["Single-Window Supervisor (frostbyte serve)"] -->|Windows Job Object| MITM
    SUP -->|in-process HTTP| UI["Live Monitor UI :8787"]
    LEDGER --> UI
```

See [Architecture.md](Architecture.md) for the full design specification, protocol safety rules, and module breakdown.

---

## Key Features

### Layer 1 — `PreToolUse` Hook & Deterministic Condenser
- **Zero-friction `run_command` interception**: Rewrites shell commands via `PreToolUse` `overwrite.CommandLine` to `frostbyte exec --b64 ...`, preserving original exit codes and stderr/stdout streams.
- **Smart deterministic condensation**: Strips ANSI escapes, carriage-return spinners, and PowerShell CLIXML noise; deduplicates repeated lines; summarizes JSON/JSONL while keeping error entries; and truncates with head+tail retention that preserves tracebacks, assertions, and test summaries.
- **Safe TTL caching (`CommandCache`)**: Caches single read-only commands (`git status`, `git diff`, `rg`, `grep`, `ls`, `Get-ChildItem`, etc.) by `SHA-256(cmd + cwd)` — safely allowing quoted regex alternation (`rg -n "foo|bar"`) while blocking unquoted pipes, redirects, and chaining.
- **Optional semantic fallback**: Enable `FROSTBYTE_LLM=1` with `GEMINI_API_KEY` for Gemini Flash fallback on oversized unstructured dumps (strict timeout + fail-open).

### Layer 2 — MITM Prefix Summarizer
- **Byte-identical frozen prefix preservation**: Chain-hashes conversation prefixes (`0..k`) and freezes rewritten segments in `frozen_prefixes.json`. Boundaries advance in batches (`extend_min = 12`, `extend_min_chars = 36000`, forced at `64000` chars). The newest command result stays raw for one model turn, then can be condensed deterministically in the active tail. This delayed rewrite can invalidate the cached tail once; provider cache reads are measured separately from internal frozen-prefix hits.
- **Single/two-turn large payload support (`n < 3`)**: Seeded part-level prefix freezing keeps giant single-turn payloads stable across appended parts.
- **V1 `select_key_lines()` pipeline (`O(n·K)`)**: Normalizes timestamps, UUIDs, hex tokens, and numbers to fold `"differ-by-one-number"` spam into `[×N]`, scores rare terms + error/summary signals, and packs non-redundant lines via deterministic MMR (`λ = 0.7`) in chronological order.
- **Tool-aware budgets**: Preserves `functionCall` and `thought` / `thoughtSignature` parts verbatim, uses `400` chars for noisy command logs, and grants `900` chars to code-reading tools (`read_file`, `view_file`, `sqz_read_file`, `get_code_snippet`) to prevent costly re-read loops.
- **Actual cache telemetry**: Displays prompt, cached, and uncached input tokens from `usageMetadata`; logs a short hash of request configuration without logging its content.

### BYOM token-saving parity

All configured BYOM targets (OpenAI Chat-compatible / Ollama, OpenAI Responses / ChatGPT Codex, and Anthropic Messages) run the shared local optimizer before protocol translation. It applies configured conservative schema minification, prompt stripping, dynamic metadata relocation, tool-output externalization, frozen-prefix/tail rewriting, read deduplication, and local history condensing. Stable conversation identity scopes lifecycle metadata and in-memory reasoning replay; expiry pruning replays a digest-validated frozen cutoff. Compaction respects `auto_compact`, `compactor_priority`, user-turn boundaries, and idle/restart settings rather than silently enabling more aggressive defaults.

Generation limits are translated to each supported API without raising explicit output caps. **Provider constraints remain:** ChatGPT Codex does not accept `max_output_tokens`; OpenAI effort APIs cannot enforce an exact numeric thinking budget; BYOM history condensing remains local (no extra model/subagent request). These limitations and stage failures appear in BYOM usage telemetry as `optimization_limitations` and `optimization_errors`. An optimizer/frozen-prefix hit is not proof of a provider cache hit or a fixed percentage of token savings. `FROSTBYTE_BYOM_OPTIMIZE=0` explicitly opts out.

### Native Quality Mode & Verifier (Architecture C)

On top of the condenser and MITM layers, FrostByte runs **Architecture C** by default: the Main IDE (executor) authors an evidence-first plan, a native `gemini-3-flash` **verifier** checks claims against real file slices (`debate_engine.py`), and `gemini-3.5-flash-lite` acts as a lightweight **Helper** (router, evidence packer, and fact-checker). All turns run natively without any web relay or browser transport. Multi-party collaboration/blind pre-analysis is opt-in only (`FROSTBYTE_ARCHITECTURE=collaboration`).

Quality Mode is on by default (`FROSTBYTE_QUALITY_MODE=0` opts out): bounded evidence packing, deterministic `file:line` citation checks, and `frostbyte accept` as the definition-of-done gate (approved plan + real passing tests). State lives on the collab blackboard (`collab/*.json`, `collab/auto_route.jsonl`) and is auditable read-only via `frostbyte collab-report`, `budget-report`, `token-audit`, `cost-report`, and `hook-stats`.

### ContextStore & MCP Server (`frostbyte mcp`)
- **SQLite FTS5 archive (`context.db`)**: Large command outputs and externalized tool responses are indexed for targeted BM25 search (`fb_search`, `fb_read_slices`) while `detect_safe_mode()` blocks caching when credentials/secrets are detected.
- **Composite MCP tools**: `fb_batch_search`, `fb_read_slices`, `fb_apply_edits`, `fb_execute`, `fb_batch`, and `fb_fetch` reduce multi-turn round-trips while keeping inline responses capped (`<= 8.8 KB`).

### Operations & Live Telemetry
- **Single-window Windows supervisor (`frostbyte serve`)**: Runs the MITM proxy (hidden via `CREATE_NO_WINDOW`) and the live web monitor in one process bound to a Windows **Job Object** (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`). Closing the console window cleanly terminates all child processes with zero orphans.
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

# Install the self-contained Antigravity / Gemini CLI plugin to ~/.gemini/config/plugins/frostbyte
frostbyte install-plugin

# Verify environment and plugin health
frostbyte doctor
```

> **Note:** Reload Antigravity IDE / Gemini CLI once after running `frostbyte install-plugin` to activate the `PreToolUse` hook.

### OpenAI Codex

Run `frostbyte install-plugin --codex` after installing the package, or use `--all` to install both integrations. Start a new Codex session and review the FrostByte hooks in `/hooks`. The installer registers the MCP server, workspace snapshot, and tool policy. Shell commands use the condenser, FrostByte MCP calls use the shared tool guards, and native patch edits invalidate cached reads.

Optional request compression requires Codex traffic to pass through the FrostByte MITM proxy. The adapter handles Responses, Chat Completions, and Responses WebSocket frames. Use `frostbyte codex-report` to inspect observed traffic.

### 2. Launch All-in-One Monitor & MITM Proxy (Optional Layer 2)

For MITM history summarization, install [`mitmproxy`](https://mitmproxy.org/) (`mitmdump` on `PATH`) and run:

```powershell
# Single-window supervisor (MITM :8082 + Web UI :8787 + Antigravity IDE)
.\Start-FrostByte.bat

# Or invoke the supervisor CLI directly
frostbyte serve --port 8787 --mitm-port 8082 --launch-ide
```

Close the single console window (`X` or `Ctrl+C`) to stop both the MITM proxy and Web UI cleanly.

---

## CLI Reference

| Command | Description |
|---|---|
| `frostbyte hook` | Run as an Antigravity / Gemini CLI `PreToolUse` stdin/stdout JSON hook |
| `frostbyte exec -- <cmd>` | Execute a shell command through the cache, condenser, and ledger |
| `frostbyte bypass -- <cmd>` | Execute a command directly without condensation |
| `frostbyte read <path> [--outline \| --symbol NAME \| --start N --end M]` | Read file outline, exact symbol, or condensed summary |
| `frostbyte stats [--json]` | Print token savings aggregated from the JSONL ledger |
| `frostbyte ui [--port 8787]` | Start only the local Web Monitor UI (`http://127.0.0.1:8787/`) |
| `frostbyte serve [--launch-ide]` | Start MITM proxy + Web UI in a single supervised console window |
| `frostbyte flush` | Clear the idempotent command TTL cache |
| `frostbyte install-plugin` | Bundle & install the plugin into `~/.gemini/config/plugins/frostbyte/` |
| `frostbyte doctor` | Inspect CLI, ledger, and plugin health |
| `frostbyte plan-vote` / `plan-debate-log` | Record a 3-party plan consensus vote / print the debate log + execution brief |
| `frostbyte accept` | Definition-of-done gate: approved plan + real passing tests, then mark accepted |
| `frostbyte collab-report` / `budget-report` / `token-audit` / `cost-report` / `hook-stats` | Read-only audits of debate boards, provider budget, prompt chars, and hook routing |
| `frostbyte savings-audit [--category condenser\|all]` | Read-only audit of condensation savings |

---

## Configuration

### CLI Hook & Condenser

| Variable | Default | Description |
|---|---|---|
| `FROSTBYTE_MAX_BYTES` | `4096` | Target output ceiling in bytes for Level 1 condensation |
| `FROSTBYTE_CACHE_TTL` | `300` | TTL in seconds for idempotent command caching |
| `FROSTBYTE_DATA_DIR` | `%LOCALAPPDATA%\frostbyte` | Directory for `cache/`, `ledger.jsonl`, and `mitm/` |
| `FROSTBYTE_BYPASS` | `0` | Set to `1` to bypass condensation globally |
| `FROSTBYTE_GUARD_READS` | `1` | Enabled by default (`0` to disable) to block oversized un-ranged file reads and route to `frostbyte read` |
| `FROSTBYTE_GUARD_READ_MAX_LINES` | `513` | Line threshold when `FROSTBYTE_GUARD_READS=1` (with `32 KB` byte cap) |
| `FROSTBYTE_GUARD_URLS` | `0` | Set to `1` to guard direct `read_url_content` calls |
| `FROSTBYTE_LLM` | `0` | Set to `1` to enable optional Gemini Flash Level 2 condensation |
| `FROSTBYTE_LLM_MIN_BYTES` | `8192` | Minimum raw output bytes required before invoking Level 2 |
| `FROSTBYTE_LLM_TIMEOUT` | `3.0` | Timeout in seconds for Level 2 requests |

### MITM Prefix Summarizer

| Variable | Default | Description |
|---|---|---|
| `FROSTBYTE_MITM_TAIL_KEEP` | `12` | Number of newest messages preserved verbatim |
| `FROSTBYTE_MITM_MIN_MESSAGES` | `20` | Minimum message count before prefix rewriting activates |
| `FROSTBYTE_MITM_MIN_CHARS` | `24000` | Minimum payload size to trigger dynamic rewriting even when `n < 20` |
| `FROSTBYTE_MITM_EXTEND_MIN` | `28` | Minimum new messages before advancing the frozen prefix boundary |
| `FROSTBYTE_MITM_EXTEND_MIN_CHARS` | `24000` | Minimum raw delta chars required before invalidating the frozen prefix cache |
| `FROSTBYTE_MITM_RESPONSE_BUDGET` | `400` | Max condensed chars for non-read tool responses (`900` for file-read tools) |

---

## Development & Benchmarks

```powershell
# Run the full test suite (1,177 tests across 94 test files)
python -m pytest -v

# Replay an Antigravity transcript to compare baseline vs V1 summarizer performance
python tools/bench_mitm.py "<path-to-transcript.jsonl>" --mode compare
```

### Project Structure (Core Modules — 70 modules in `src/frostbyte/`, 94 test files in `tests/`)

```text
├── src/frostbyte/
│   ├── cli.py               # CLI entrypoint (`frostbyte`)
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
│       ├── frostbyte_mitm_addon.py
│       └── Start-FrostByte-mitm.bat
├── tests/                   # Unit & end-to-end test suite
├── Start-FrostByte.bat     # All-in-one Windows launcher
└── Architecture.md          # Detailed system architecture
```

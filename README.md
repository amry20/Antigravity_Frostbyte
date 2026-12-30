<div align="center">

# AntigravityFrostByte

**Keep the prefix frozen. Cut the token burn.**

A zero-dependency CLI condenser, `PreToolUse` hook, and cache-stable MITM prefix summarizer for **Antigravity IDE** and **Gemini CLI**.

[![Version](https://img.shields.io/badge/version-1.0.0-6366F1?style=flat-square)](pyproject.toml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Zero Runtime Deps](https://img.shields.io/badge/dependencies-zero-22C55E?style=flat-square)](#architecture)
[![Prompt Cache Safe](https://img.shields.io/badge/prompt%20cache-byte--stable-38BDF8?style=flat-square)](#layer-2--mitm-prefix-summarizer)
[![Tests](https://img.shields.io/badge/tests-1493%20collected-22C55E?style=flat-square)](#development--benchmarks)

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
    IDE["Antigravity IDE / Gemini CLI / Codex"] -->|PreToolUse / PreInvocation| HOOK["frostbyte hook"]
    HOOK -->|overwrite CommandLine| EXEC["frostbyte exec"]
    EXEC -->|hit| CACHE["TTL Cache (300s)"]
    EXEC -->|miss| COND["Level 1 Condenser"]
    COND --> LEDGER["Savings Ledger (JSONL)"]
    CACHE --> LEDGER

    IDE <-->|stdio MCP| MCP["frostbyte mcp + ContextStore (SQLite FTS5)"]
    MCP --> LEDGER

    IDE -->|HTTPS_PROXY :8082| MITM["mitmdump + FrostByteMitmAddon"]
    MITM --> PIPE["MitmPipeline + PrefixRewriter"]
    PIPE <--> STORE["PinnedSystem + FrozenPrefix + tail_frozen + native_cp_pins"]
    PIPE -->|native CloudCode| API["Gemini / CloudCode API"]
    PIPE -->|BYOM gateway| BYOM["BYOM Providers (OpenAI / Codex / Anthropic / Ollama)"]
    MITM --> LEDGER

    SUP["Single-Window Supervisor (frostbyte serve)"] -->|Windows Job Object| MITM
    SUP -->|in-process HTTP| UI["Live Monitor UI :8787"]
    LEDGER --> UI
```

See [Architecture.md](Architecture.md) for the full design specification, protocol safety rules, and module breakdown.

---

## Key Features

### Layer 1 — `PreToolUse` / `PreInvocation` Hook & Deterministic Condenser
- **Zero-friction `run_command` interception**: Rewrites shell commands via `PreToolUse` `overwrite.CommandLine` to `frostbyte exec --b64 ...`, preserving original exit codes and stderr/stdout streams, while bypassing lightweight read-only commands (`git status`, `git log -n <=30`, non-recursive `ls`/`Get-ChildItem`) cleanly.
- **Toolchain-aware deterministic condensation**: Strips ANSI escapes, carriage-return spinners, and PowerShell CLIXML noise; deduplicates repeated lines; summarizes JSON/JSONL while keeping errors; compacts `.NET/MSBuild`, `pytest`, C/C++/CMake/ESP-IDF logs, and tabular reports without losing diagnostics.
- **Read guards & subagent lock**: Guards oversized un-ranged file reads (`FROSTBYTE_GUARD_READ_MAX_LINES=240`, per-turn cumulative read cap `24 KB`) and locks `invoke_subagent`/`define_subagent` by default unless explicitly authorized by the user.
- **Safe TTL caching (`CommandCache`)**: Caches single read-only commands by `SHA-256(cmd + cwd)` (`300s` TTL) while blocking unquoted pipes, redirects, and chaining.
- **Slim `SessionStart` / `PreInvocation` hooks**: Compact tool policy (`<700 B`), outline-only gather pre-packs (without `import` dumps or generic directory listings), and automatic skip on short-ack follow-ups.

### Layer 2 — MITM Pipeline & Cache-Stable Prefix Optimizer
- **Byte-identical prefix & cross-restart cache persistence**: Stabilizes `systemInstruction` (`PinnedSystemStore`), `tools` (`ToolDescCache`), rewritten prefixes (`FrozenPrefixStore`), append-only tail state (`tail_frozen.json`, `max_entries=4096`), and post-`/compact` Epoch Memory pins (`pin_to_fb_sid.json` + scope-agnostic `native_cp_pins.json`, `max_entries=64`) so warm sessions survive proxy restarts with zero `ct=0` cache drops.
- **Model-aware TTL pruning & Auto-Compact V2**: Respects empirical per-model cache TTLs (`helium=105s`, `hydrogen=1800s`), keeps warm caches intact (`RESTART-DEEP-PRUNE-SKIP` when warm), runs expiry/restart pruning only on cold caches past breakeven, and strips old tail thoughts (`THOUGHTS-DROPPED`) safely without mutating cached prefixes.
- **V1 `select_key_lines()` pipeline (`O(n·K)`)**: Normalizes timestamps, UUIDs, hex tokens, and numbers to fold repetitive spam into `[×N]`, scores rare terms + error/summary signals, and packs non-redundant lines via deterministic MMR (`λ = 0.7`) in chronological order.
- **Tool-aware budgets & externalization**: Preserves `functionCall` and active `thoughtSignature` parts verbatim, uses `250` chars for noisy command logs (`600` chars for read tools), and externalizes oversized tool responses (`>= 20 KB`) to `ContextStore` with latest-turn raw preservation.
- **Actual cache & prompt-improve telemetry**: Tracks prompt, cached, and uncached tokens from `usageMetadata`, diagnoses `cache_drop_reason`, and supports optional append-only `[FROSTBYTE_PROMPT_IMPROVE]` (`auto` and explicit `++ ` modes).

### BYOM Gateway & Token-Saving Parity

All configured BYOM targets (OpenAI Chat-compatible / Ollama, OpenAI Responses / ChatGPT Codex, and Anthropic Messages) run the shared local optimizer (`src/frostbyte/byom/optimizer.py`) before protocol translation — applying conservative schema minification, prompt stripping, dynamic metadata relocation, tool-output externalization, frozen-prefix/tail rewriting, read deduplication, and local history condensing. Includes **Gemini Orchestrator + BYOM Executor** interoperability (`sanitize_cloudcode_doc`, offline SVG `iconDetails`, `CASCADE_USE_EXPERIMENT_CHECKPOINTER` parity), circuit-breaker failover (`router.py`), and `provider_zero` SSE usage estimation so upstream all-zero usage responses do not distort cache-hit telemetry. `FROSTBYTE_BYOM_OPTIMIZE=0` explicitly opts out.

### Native Quality Mode & Verifier (Architecture C)

On top of the condenser and MITM layers, FrostByte runs **Architecture C** by default: the Main IDE (executor) authors an evidence-first plan, a native `gemini-3-flash` **verifier** checks claims against real file slices (`debate_engine.py`), and `gemini-3.5-flash-lite` acts as a lightweight **Helper** (router, evidence packer, and fact-checker). All turns run natively without any web relay or browser transport. Multi-party collaboration/blind pre-analysis is opt-in only (`FROSTBYTE_ARCHITECTURE=collaboration`).

Quality Mode is on by default (`FROSTBYTE_QUALITY_MODE=0` opts out): bounded evidence packing, deterministic `file:line` citation checks, and `frostbyte accept` as the definition-of-done gate (approved plan + real passing tests). State lives on the collab blackboard (`collab/*.json`, `collab/auto_route.jsonl`) and is auditable read-only via `frostbyte collab-report`, `budget-report`, `token-audit`, `cost-report`, and `hook-stats`.

### ContextStore & MCP Server (`frostbyte mcp`)
- **SQLite FTS5 archive (`context.db`)**: Large command outputs and externalized tool responses are indexed for targeted BM25 search (`fb_search`, `fb_read_slices`) while `detect_safe_mode()` blocks caching when credentials/secrets are detected. Prunable via `frostbyte ctx-prune`.
- **Composite & dev MCP tools**: `fb_map`, `fb_doc_drift`, `fb_read_slices` (with 2-level cached `outline`/`signatures_only`/`symbol`/`bundle` for Python, C#, C/C++, and PowerShell), `fb_batch_search` (`context_lines` + adaptive trimming), `fb_refs`, `fb_impact` (transitive callers + DI/interface heuristics), `fb_diagnose` (build/test + auto-slice error lines + `head_lines`/`tail_lines` controls), `fb_apply_edits` (1-turn multi-file edit + verify), `fb_execute`, `fb_batch`, `fb_fetch`, `fb_index`, `fb_search`, and `fb_stats` — all correlated into `ledger.jsonl` by session ID.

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
| `frostbyte ctx-prune` | Prune old entries and `VACUUM` `context.db` (`--days 14 --max-sources 2000`) |
| `frostbyte install-plugin [--codex\|--all\|--no-mcp]` | Bundle & install the plugin into `~/.gemini/config/plugins/frostbyte/` (and/or Codex) |
| `frostbyte doctor [--doc-drift]` | Inspect CLI, ledger, `context.db`, shaping efficiency, and plugin health |
| `frostbyte codex-report` | Inspect observed Codex / Responses traffic routed through MITM |
| `frostbyte plan-vote` / `plan-debate-log` | Record a 3-party plan consensus vote / print the debate log + execution brief |
| `frostbyte accept` | Definition-of-done gate: approved plan + real passing tests, then mark accepted |
| `frostbyte collab-report` / `budget-report` / `token-audit` / `cost-report` / `hook-stats` | Read-only audits of debate boards, provider budget, prompt chars, and hook routing |
| `frostbyte savings-audit [--category condenser\|all]` | Read-only audit of condensation savings |

---

## Configuration

### CLI Hook & Condenser

| Variable | Default | Description |
|---|---|---|
| `FROSTBYTE_MAX_BYTES` | `8192` | Target output ceiling in bytes for Level 1 condensation |
| `FROSTBYTE_CACHE_TTL` | `300` | TTL in seconds for idempotent command caching |
| `FROSTBYTE_DATA_DIR` | `%LOCALAPPDATA%\frostbyte` | Directory for `cache/`, `ledger.jsonl`, and `mitm/` |
| `FROSTBYTE_BYPASS` | `0` | Set to `1` to bypass condensation globally |
| `FROSTBYTE_GUARD_READS` | `1` | Enabled by default (`0` to disable) to block oversized un-ranged file reads and route to `frostbyte read` |
| `FROSTBYTE_GUARD_READ_MAX_LINES` | `240` | Line threshold when `FROSTBYTE_GUARD_READS=1` (with `24 KB` cumulative per-turn read cap) |
| `FROSTBYTE_GUARD_URLS` | `0` | Set to `1` to guard direct `read_url_content` calls |
| `FROSTBYTE_LLM` | `0` | Set to `1` to enable optional Gemini Flash Level 2 condensation |
| `FROSTBYTE_LLM_MIN_BYTES` | `8192` | Minimum raw output bytes required before invoking Level 2 |
| `FROSTBYTE_LLM_TIMEOUT` | `3.0` | Timeout in seconds for Level 2 requests |

### MITM Prefix Summarizer & Cache Guard

| Variable | Default | Description |
|---|---|---|
| `FROSTBYTE_MITM_TAIL_KEEP` | `8` | Number of newest messages preserved verbatim outside the frozen prefix |
| `FROSTBYTE_MITM_MIN_MESSAGES` | `14` | Minimum message count before prefix rewriting activates |
| `FROSTBYTE_MITM_MIN_CHARS` | `14000` | Minimum payload size to trigger dynamic rewriting even when `n < 14` |
| `FROSTBYTE_MITM_EXTEND_MIN` | `20` | Minimum new messages before advancing the frozen prefix boundary |
| `FROSTBYTE_MITM_EXTEND_MIN_CHARS` | `56000` | Minimum raw delta chars required before invalidating the frozen prefix cache |
| `FROSTBYTE_MITM_RESPONSE_BUDGET` | `250` | Max condensed chars for non-read tool responses (`600` for file-read tools) |
| `FROSTBYTE_MITM_REWRITE_BUST_RATIO` | `2.5` | Breakeven ratio guard before busting a warm cached prefix |
| `FROSTBYTE_BYOM_OPTIMIZE` | `1` | Shared local token-saving optimizer for BYOM targets (`0` opts out) |

---

## Development & Benchmarks

```powershell
# Run the full test suite
python -m pytest -q

# Replay an Antigravity transcript to compare baseline vs V1 summarizer performance
python tools/bench_mitm.py "<path-to-transcript.jsonl>" --mode compare
```

Before bumping a version or tagging a release, require a green **Full pytest** result on Windows and Linux from the [Python workflow](.github/workflows/python-tests.yml) for the same revision. Configure both matrix checks as required on `main` in repository settings.

### Project Structure (Core Modules — 91 modules in `src/frostbyte/`, 107 test files in `tests/`)

```text
├── src/frostbyte/
│   ├── cli.py               # CLI entrypoint (`frostbyte`)
│   ├── hook.py              # PreToolUse / PreInvocation / PostInvocation hook handler
│   ├── runner.py            # Subprocess execution, PowerShell wrapping, cache & ledger
│   ├── condenser.py         # Level 1 toolchain-aware deterministic condenser
│   ├── llm_condenser.py     # Optional Level 2 Gemini Flash semantic fallback
│   ├── cache.py             # Read-only TTL command cache
│   ├── ledger.py            # JSONL telemetry & stats reporting
│   ├── context_store.py     # SQLite FTS5 archive, externalization & expiry pruning
│   ├── mcp_server.py        # MCP server (`frostbyte mcp`) & strict arg validation
│   ├── composite_tools.py   # fb_batch_search, fb_read_slices, fb_apply_edits, fb_execute
│   ├── dev_tools.py         # fb_diagnose, fb_impact, fb_doc_drift
│   ├── symbol_reader.py     # 2-level cached symbol indexer (Python, C#, C/C++, PowerShell)
│   ├── subagent_lock.py     # Default-locked subagent authorization & tamper guard
│   ├── mitm_pipeline.py     # Core MITM pipeline, pins, TTL pruning & telemetry
│   ├── mitm_summarizer.py   # V1 select_key_lines(), PrefixRewriter & FrozenPrefixStore
│   ├── prompt_inspector.py  # PinnedSystemStore, ToolDescCache & prompt stripping
│   ├── generation_shaper.py # Output/thinking budget shaping & turn classification
│   ├── epoch_compactor.py   # Auto-Compact V2 & checkpoint helpers
│   ├── epoch_memory.py      # Cross-compaction [FROSTBYTE_EPOCH_MEMORY] extractor
│   ├── prompt_improve.py    # Append-only auto / `++ ` prompt improvement
│   ├── debate_engine.py     # Architecture C evidence-first plan + verifier prompts
│   ├── smart_router.py      # Helper router, outline gather packer & follow-up bypass
│   ├── byom/                # BYOM catalog, router, optimizer, gateway & translators (18 modules)
│   ├── dashboard.py         # Live web monitoring UI & /api/* server (:8787)
│   ├── supervisor.py        # Single-window Windows Job Object supervisor
│   └── plugin_installer.py  # Self-contained Antigravity & Codex plugin bundler
├── plugin/                  # Antigravity / Gemini CLI plugin bundle template (`v1.0.0`)
├── tools/
│   ├── bench_mitm.py        # Offline transcript replay benchmark
│   └── mitm/
│       ├── frostbyte_mitm_addon.py
│       └── Start-FrostByte-mitm.bat
├── tests/                   # 107 test files (1,493 tests collected)
├── Start-FrostByte.bat     # All-in-one Windows launcher
└── Architecture.md          # Detailed v1.0.0 system architecture
```

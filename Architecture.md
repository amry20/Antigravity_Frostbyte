# Architecture — AntigravityFrostByte (`frostbyte` v1.0.0)

**AntigravityFrostByte** (internal CLI/package: `frostbyte`, `v1.0.0`) is a multi-layer token-reduction, prompt-cache protection, BYOM gateway, and telemetry system for **Antigravity IDE**, **Gemini CLI**, and **OpenAI Codex** (fully native — no web relay):

1. **Layer 1 — Hooks, Deterministic Condenser & ContextStore/MCP (`PreToolUse` / `PreInvocation` / `PostInvocation`)**: condenses verbose shell/command output before it enters context, enforces read & subagent guardrails, archives oversized outputs into SQLite FTS5 (`context.db`) with `safe_mode` secret guards, and serves composite/dev MCP tools (`frostbyte mcp`).
2. **Layer 2 — MITM Pipeline, Prefix Stabilizer & Zero-Drop Persistence (`streamGenerateContent`)**: intercepts outgoing LLM payloads (`src/frostbyte/mitm_pipeline.py`), stabilizes `systemInstruction`/`tools` via `PinnedSystemStore` & `ToolDescCache`, preserves server-side **prompt caching** across turns and restarts (`frozen_prefixes.json`, `tail_frozen.json`, `pin_to_fb_sid.json`, `native_cp_pins.json`), runs model-TTL expiry/restart pruning and Auto-Compact V2, and provides optional append-only `[FROSTBYTE_PROMPT_IMPROVE]`.
3. **BYOM Gateway & Optimizer (`src/frostbyte/byom/`)**: injects BYOM model catalogs, routes/fails over across OpenAI Chat / Ollama, OpenAI Responses / ChatGPT Codex, and Anthropic Messages with shared local token-saving optimization and **Gemini Orchestrator + BYOM Executor** interoperability.
4. **Layer 3 — Native Quality Mode & Verifier (Architecture C)**: evidence-first plan verified by native `gemini-3-flash` (`src/frostbyte/debate_engine.py`) with `gemini-3.5-flash-lite` as lightweight router/outline-packer (`src/frostbyte/smart_router.py`), gated by `frostbyte accept`.

---

## High-Level System Diagram

```mermaid
flowchart LR
    IDE["Antigravity IDE / Gemini CLI / Codex"] -->|PreToolUse / PreInvocation| HOOK["frostbyte hook (hook.py)"]
    HOOK -->|overwrite CommandLine| EXEC["frostbyte exec (runner.py)"]
    EXEC -->|hit| CACHE["CommandCache (cache.py, TTL 300s)"]
    EXEC -->|miss| COND["Level 1 Condenser (condenser.py)"]
    COND --> LEDGER["SavingsLedger (ledger.jsonl)"]
    CACHE --> LEDGER

    IDE <-->|stdio MCP| MCP["frostbyte mcp (mcp_server.py)"]
    MCP <--> CTX["ContextStore (SQLite FTS5) + symbol_reader"]
    MCP --> LEDGER

    IDE -->|HTTPS_PROXY :8082| MITM["mitmdump + FrostByteMitmAddon (frostbyte_mitm_addon.py)"]
    MITM --> PIPE["MitmPipeline (mitm_pipeline.py)"]
    PIPE <--> STORE["PinnedSystem + FrozenPrefix + tail_frozen + native_cp_pins + pin_to_fb_sid"]
    PIPE -->|native CloudCode| LLM["Upstream Gemini / CloudCode API"]
    PIPE -->|BYOM route| BYOM["ByomGateway + ByomOptimizer (src/frostbyte/byom/)"]
    BYOM --> EXT["OpenAI Chat / Codex Responses / Anthropic / Ollama"]
    MITM --> LEDGER

    SUP["Single-Window Supervisor (supervisor.py / frostbyte serve)"] -->|Job Object KILL_ON_JOB_CLOSE| MITM
    SUP -->|in-process ThreadingHTTPServer| UI["Web Monitor UI :8787 (dashboard.py)"]
    LEDGER --> UI
```

---

## Layer 1: Hooks, Deterministic Condenser, Guardrails & MCP

| Component | File | Responsibility |
|---|---|---|
| Hook handler | `src/frostbyte/hook.py` | Handles `SessionStart`, `PreInvocation`, `PreToolUse`, and `PostInvocation` JSON protocols. Rewrites `run_command` to `frostbyte exec --b64 ...` (skipping lightweight read-only commands), guards oversized un-ranged reads (`FROSTBYTE_GUARD_READ_MAX_LINES=240`, `24 KB` cumulative per-turn budget), keeps `[FrostByte Tool Policy]` compact (`<700 B`), and skips redundant pre-packs on short-ack follow-ups. |
| Subagent lock | `src/frostbyte/subagent_lock.py` | Locks `invoke_subagent`/`define_subagent` by default in `PreToolUse`, requiring explicit user authorization markers in `transcript.jsonl` with quota/TTL and tamper checks. |
| Command runner | `src/frostbyte/runner.py` | Decodes wrapped commands (spilling `>6000`-char Windows commands to temp `.ps1`/`.cmd`), wraps PowerShell 5.1 with `6>&1` & UTF-8/200-col settings, checks `CommandCache`, condenses output, and records to `ledger.jsonl`. |
| Level 1 condenser | `src/frostbyte/condenser.py` | Deterministic compression (`FROSTBYTE_MAX_BYTES=8192`): strips ANSI/spinners/CLIXML noise, deduplicates lines, summarizes JSON/JSONL preserving errors, compacts `.NET/MSBuild`, `pytest`, C/C++/CMake/ESP-IDF logs, and preserves tabular reports (`24 KB` cap). Optional Level 2 (`src/frostbyte/llm_condenser.py`, `FROSTBYTE_LLM=1`, 3s timeout, fail-open). |
| TTL cache | `src/frostbyte/cache.py` | `CommandCache` caches single read-only commands by `SHA-256(cmd + cwd)` (`300s` TTL), allowing quoted regex alternation while rejecting unquoted chaining, pipes, redirects, and double-quoted `$` / backticks. |
| ContextStore & MCP | `src/frostbyte/context_store.py`, `src/frostbyte/mcp_server.py`, `src/frostbyte/composite_tools.py`, `src/frostbyte/dev_tools.py`, `src/frostbyte/symbol_reader.py` | SQLite FTS5 archive (`context.db`, prunable via `frostbyte ctx-prune`) with `detect_safe_mode()` secret guards; strict MCP arg validation; 2-level cached symbol indexer (Python, C#, C/C++, PowerShell, `_INDEX_PARSER_VERSION=10`); composite & dev tools (`fb_map`, `fb_doc_drift`, `fb_read_slices`, `fb_batch_search`, `fb_refs`, `fb_impact`, `fb_diagnose` with `head_lines`/`tail_lines`, `fb_apply_edits`, `fb_execute`, `fb_batch`, `fb_fetch`, `fb_index`, `fb_search`, `fb_stats`) all logged to `ledger.jsonl` with session correlation. |
| Ledger & stats | `src/frostbyte/ledger.py` | `SavingsLedger` persists per-command and per-MCP-tool byte/token savings in `ledger.jsonl` and powers `frostbyte stats`. |
| Edit guards & ReadTracker | `src/frostbyte/edit_guards.py`, `src/frostbyte/cbm_bridge.py` | Enforces Gate #1–#6 (read-before-edit, local Python imports, AST/dataclass kwarg & scope checks). Persists Gate #1 ranges in `read_tracker_state.json` with schema `{"v":1,"files":[{"key","sig","raw_ranges",...}]}` (`files` is a list, not a dict); inspect via `frostbyte read-tracker --json` or `load_read_tracker_state_summary()`. Credits `codebase-memory-mcp/get_code_snippet` (`source_mode: full`) only when extracted source matches current disk lines (fail-closed). |

---

## Layer 2: MITM Pipeline, Prefix Stabilizer & Zero-Drop Cache Persistence

`tools/mitm/frostbyte_mitm_addon.py` (`FrostByteMitmAddon`) runs inside `mitmdump` on port `8082`, delegating request/response handling to `MitmPipeline` (`src/frostbyte/mitm_pipeline.py`) across `generativelanguage.googleapis.com`, `daily-cloudcode-pa.googleapis.com`, `cloudcode-pa.googleapis.com`, and Codex endpoints.

### Prefix Stability & Cross-Restart Persistence
- **System & tool pinning (`src/frostbyte/prompt_inspector.py`)**: `PinnedSystemStore` (`pinned_system.json`) and `ToolDescCache` (`strip_pins.json`) defer mid-session `user_rules`/`skills`/`subagents` and `shaping_config.json` drift while a session cache is warm so `sys_hash` and `tools_hash` stay constant.
- **Post-`/compact` Epoch Memory pinning (`src/frostbyte/epoch_memory.py`, `src/frostbyte/mitm_pipeline.py`)**: Extracts `[FROSTBYTE_EPOCH_MEMORY]` before checkpoint preslim and pins it into `native_cp_pins.json` (`max_entries=64`) under both scope key and scope-agnostic `text_pin_id` (`orig_text` hash), backed by persisted `pin_to_fb_sid.json` (`conv:<uuid>` fallback). Across proxy restarts, `contents[0]` stays byte-identical with zero `ct=0` restart cache drops.
- **Append-only tail freeze (`src/frostbyte/mitm_summarizer.py`)**: `tail_frozen.json` (`tail_store_max_entries=4096`) persists per-turn tail decisions (`u` unchanged / `v` rewritten) so historical tail rewrites (including stripped old `thoughtSignature`s) replay identically after restart.
- **Model-aware TTL & breakeven pruning (`src/frostbyte/mitm_pipeline.py`, `src/frostbyte/epoch_compactor.py`)**: Uses empirical per-model TTL thresholds (`helium=105s`, `hydrogen=1800s`, overridable via `model_cache_ttl.json`). Warm caches skip deep pruning (`RESTART-DEEP-PRUNE-SKIP`); cold caches past TTL/breakeven run `EXPIRY-COMPACT`, `RESTART-DEEP-PRUNE`, or Auto-Compact V2 (`DEFAULT_COMPACT_MIN_MESSAGES=96`, `DEFAULT_COMPACT_MIN_CHARS=420,000`).
- **Generation shaping & prompt improve (`src/frostbyte/generation_shaper.py`, `src/frostbyte/prompt_improve.py`)**: Keeps `adaptive_thinking=0` by default to prevent cache misses, caps `max_output_tokens=16384` and `thinking_budget_cap=4096`, and appends `[FROSTBYTE_PROMPT_IMPROVE]` strictly at `idx > last_model_idx` (never mutating cached prefixes).

### Protocol Safety Rules & V1 Summarizer (`src/frostbyte/mitm_summarizer.py`)
- **`functionCall` & active `thoughtSignature` parts**: passed through verbatim. Old non-FC tail thoughts are stripped append-only (`THOUGHTS-DROPPED`) exclusively at the uncached tail (`safe_tail_start`) so cached prefixes remain untouched.
- **`functionResponse` parts**: keep `name` intact; oversized responses (`>= 20 KB`) can be externalized to `ContextStore` (preserving latest turn raw via part-level pinning in `prune_epochs.json`); condensed budgets default to `DEFAULT_RESPONSE_BUDGET = 250` (`DEFAULT_READ_RESPONSE_BUDGET = 600` for file-read tools).
- **`select_key_lines()` pipeline (`O(n·K)`)**: ANSI strip → template normalization (`_TEMPLATE_NORM_RE` folding repetitive lines into `[×N]`) → TF-IDF + error/summary/anchor scoring → MMR selection (`λ = 0.7`) in chronological order.
- **Frozen prefix boundaries (`FrozenPrefixStore`, `frozen_prefixes.json`)**: Chain-hashed over `contents[0..k-1]` (`tail_keep=8`, `min_messages=14`, `min_chars=14,000`, `extend_min=20`, `extend_min_chars=56,000`, `extend_force_chars=140,000`, `rewrite_bust_ratio=2.5`). Single/two-message large payloads (`n < 3`) use seeded part-level freezing (`_apply_parts_frozen()`).

---

## BYOM Gateway & Orchestrator/Executor Interoperability (`src/frostbyte/byom/`)

- **Catalog & IDE sync (`catalog.py`, `ide_sync.py`)**: Injects BYOM models into `fetchAvailableModels` / `fetchConfig` with offline SVG `iconDetails`, `CASCADE_USE_EXPERIMENT_CHECKPOINTER` aligned with `shaping_config.json`, and explicit `orchestrator`/`executor` role separation.
- **Routing & resilience (`router.py`, `gateway.py`, `transport.py`)**: Supports tier/default/orchestrator-placeholder routing, subagent mode detection, per-target circuit breakers (`classify_upstream_error`: context-overflow only fails over to larger `context_window`, moderation/cancel errors are breaker-neutral, payload fallback capped at 1 hop), and loopback-safe proxy transport.
- **Shared optimizer & translators (`optimizer.py`, `sessions.py`, `translators/`)**: Runs shared local token optimization before translating to `openai_chat.py`, `openai_responses.py` (including ChatGPT Codex), `anthropic.py`, and `tool_args.py` (JSON-object coercion & `ArtifactMetadata` strip).
- **Gemini Orchestrator + BYOM Executor**: `sanitize_cloudcode_doc` strips synthetic `thoughtSignature` placeholders on native CloudCode calls so Gemini Orchestrator + BYOM Executor sessions interoperate cleanly. Upstream SSE `200 OK` streams returning all-zero usage are handled via `provider_zero` fallback estimation in `gateway.py` and `translators/anthropic.py` so cache-hit metrics stay accurate.

---

## Layer 3: Native Quality Mode & Verifier (Architecture C)

- **Default Architecture C (`src/frostbyte/debate_engine.py`, `src/frostbyte/smart_router.py`, `src/frostbyte/collab_blackboard.py`)**: Main IDE (executor) builds an evidence-first plan verified by native `gemini-3-flash`; `gemini-3.5-flash-lite` acts as a lightweight router and outline-only gather packer (bypassing short-ack follow-ups). Multi-party collaboration/blind pre-analysis is opt-in only (`FROSTBYTE_ARCHITECTURE=collaboration`).
- **Quality Mode (ON by default, `FROSTBYTE_QUALITY_MODE=0` opts out)**: Deterministic `file:line` citation checks, non-blocking advisory hooks, and `frostbyte accept` as the definition-of-done gate (approved plan + verified tests).

---

## Single-Window Supervisor, Telemetry & Plugin Packaging

- **Supervisor (`src/frostbyte/supervisor.py`, `frostbyte serve`, `Start-FrostByte.bat`)**: Runs the Web Monitor UI in-process and spawns `mitmdump` hidden (`CREATE_NO_WINDOW`) bound to a Windows **Job Object** (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) + `SetConsoleCtrlHandler` for clean zero-orphan shutdown.
- **Dashboard (`src/frostbyte/dashboard.py`, `127.0.0.1:8787`)**: Zero-dependency `ThreadingHTTPServer` serving live CLI + MITM + BYOM token savings, cache resilience (`/api/cache-resilience`), `cache_drop_reason` diagnostics, Prompt Improve composer/history, and live debug tail.
- **Plugin installer (`src/frostbyte/plugin_installer.py`)**: `frostbyte install-plugin` (Antigravity/Gemini CLI, `--codex`, `--all`) and `frostbyte doctor` deploy and verify the self-contained `v1.0.0` hook/rule bundle in `~/.gemini/config/plugins/frostbyte/` (and Codex plugin dir).
- **Offline replay benchmark (`tools/bench_mitm.py`)**: Replays Antigravity `transcript.jsonl` step-by-step through `PrefixRewriter.apply()` to compare baseline vs V1 reduction and `p50`/`p95`/`max` latency.

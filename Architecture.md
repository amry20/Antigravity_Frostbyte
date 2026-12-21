# Architecture — AntigravityFrostByte (`frostbyte`)

**AntigravityFrostByte** (internal CLI/package: `frostbyte`) is a multi-layer token-reduction, prompt-cache protection, and telemetry system for **Antigravity IDE** and **Gemini CLI** (no web relay):

1. **Layer 1 — CLI Hook Condenser & ContextStore (`PreToolUse` / `PreInvocation`)**: condenses verbose shell/command output *before* it enters the conversation context, archives oversized outputs into SQLite FTS5 (`context.db`) with `safe_mode` secret guards, and serves composite MCP tools (`frostbyte mcp`).
2. **Layer 2 — MITM Pipeline & Prefix Stabilizer (`streamGenerateContent`)**: intercepts outgoing LLM payloads (`mitm_pipeline.py`), stabilizes `systemInstruction`/`tools` via `PinnedSystemStore` & `ToolDescCache`, preserves server-side **prompt caching**, runs model-TTL expiry/restart pruning, and provides optional `[FROSTBYTE_PROMPT_IMPROVE]`.
3. **Layer 3 — Native Verifier (Architecture C)**: evidence-first plan verified by native `gemini-3-flash` (`debate_engine.py`) with `gemini-3.5-flash-lite` as lightweight router/evidence-packer (`smart_router.py`), gated by `frostbyte accept`.

---

## High-Level System Diagram

```mermaid
flowchart LR
    IDE["Antigravity IDE / Gemini CLI"] -->|PreToolUse stdin JSON| HOOK["frostbyte hook (hook.py)"]
    HOOK -->|overwrite CommandLine| EXEC["frostbyte exec (runner.py)"]
    EXEC -->|hit| CACHE["CommandCache (cache.py, TTL 300s)"]
    EXEC -->|miss| COND["Level 1 Condenser (condenser.py)"]
    COND --> LEDGER["SavingsLedger (ledger.jsonl)"]
    CACHE --> LEDGER

    IDE -->|HTTPS_PROXY :8082| MITM["mitmdump + FrostByteMitmAddon (frostbyte_mitm_addon.py)"]
    MITM --> PIPE["MitmPipeline (mitm_pipeline.py)"]
    PIPE <--> STORE["PinnedSystemStore + FrozenPrefixStore"]
    PIPE -->|cache-stable payload| LLM["Upstream Gemini / CloudCode API"]
    MITM --> LEDGER

    SUP["Single-Window Supervisor (supervisor.py / frostbyte serve)"] -->|Job Object KILL_ON_JOB_CLOSE| MITM
    SUP -->|in-process ThreadingHTTPServer| UI["Web Monitor UI :8787 (dashboard.py)"]
    LEDGER --> UI
```

---

## Layer 1: CLI Hook & Deterministic Condenser

| Component | File | Responsibility |
|---|---|---|
| Hook handler | `src/frostbyte/hook.py` | Reads `PreToolUse` JSON on `stdin`. Rewrites `run_command` arguments (`overwrite.CommandLine`) to `frostbyte exec --b64 ...`. Optionally guards oversized `view_file` (`FROSTBYTE_GUARD_READS=1`) and `read_url_content` (`FROSTBYTE_GUARD_URLS=1`). |
| Command runner | `src/frostbyte/runner.py` | Decodes the wrapped command, checks `CommandCache`, executes the shell command if missed, condenses output, and appends a CLI event to `ledger.jsonl`. |
| Level 1 condenser | `src/frostbyte/condenser.py` | Deterministic compression (`FROSTBYTE_MAX_BYTES=4096`): strips ANSI/carriage-return spinners, deduplicates consecutive lines, summarizes JSON/JSONL while preserving errors, and applies head+tail truncation keeping exit codes, errors, and test summaries. Optional Level 2 (`FROSTBYTE_LLM=1`) with 3s timeout and fail-open fallback. |
| TTL cache | `src/frostbyte/cache.py` | `CommandCache` caches read-only single commands (`is_idempotent_command`, key = SHA-256 of `cmd + cwd`, default TTL `300s`). `_strip_safe_quoted()` permits regex operators like `|` inside quotes (e.g. `rg -n "a\|b"`) while still rejecting unquoted chaining, pipes, redirects, and double-quoted `$` / backticks. |
| Ledger & stats | `src/frostbyte/ledger.py` | `SavingsLedger` persists per-command byte/token savings in `ledger.jsonl` and powers `frostbyte stats`. |

---

## Layer 2: MITM Prefix Summarizer (V1)

`tools/mitm/frostbyte_mitm_addon.py` (`FrostByteMitmAddon`) runs inside `mitmdump` on port `8082`, delegating request/response handling to `MitmPipeline` (`src/frostbyte/mitm_pipeline.py`), and intercepts `:generateContent` / `:streamGenerateContent` requests to `generativelanguage.googleapis.com`, `daily-cloudcode-pa.googleapis.com`, and `cloudcode-pa.googleapis.com`.

### Protocol Safety Rules (`src/frostbyte/mitm_summarizer.py`)
- **`functionCall` parts**: passed through **verbatim** (preserves tool call IDs and `thoughtSignature`).
- **`thought` / `thoughtSignature` parts**: passed through **verbatim**.
- **`functionResponse` parts**: keep `name` intact; only payloads exceeding budget are condensed (`DEFAULT_RESPONSE_BUDGET = 400`, or `DEFAULT_READ_RESPONSE_BUDGET = 900` for `read_file`, `view_file`, `sqz_read_file`, `get_code_snippet` to prevent re-read loops).
- **Plain `text` parts**: condensed only when above `DEFAULT_TEXT_THRESHOLD = 600` and compression saves at least 15%.
- **Recent tail**: the newest `tail_keep = 12` messages stay outside the frozen prefix. The latest tool response stays raw for one model turn. Older oversized `run_command`, `exec_command`, and `shell_command` responses are condensed deterministically; file-read responses stay raw while in the tail. Delayed condensation changes the tail once, while the frozen prefix remains byte-identical.

### V1 Summarization Pipeline (`select_key_lines`)
Pure Python, deterministic, `O(n·K)` (`< 50ms` even on 2,000-line inputs):
1. **ANSI strip & line split** (with sentence/clause fallback for long single-line blocks; compact JSON delegates to `condenser.condense()`).
2. **Template deduplication (`_TEMPLATE_NORM_RE`)**: normalizes timestamps, UUIDs, long hex, and numbers into `<N>` so repetitive lines differing only by numbers/IDs collapse into a single representative line annotated with `[×N]`.
3. **TF-IDF + Signal Scoring**: scores unique lines using rare-term IDF plus boosts for errors/tracebacks/assertions (`+3.2`), test/diff/file-line summaries (`+1.6`), and head/tail anchors (`+1.5` / `+1.4`).
4. **MMR Selection (`λ = 0.7`)**: picks non-redundant high-signal lines from the top-48 candidates within `budget`, then restores original **chronological order**.

### Frozen Prefix & Prompt Cache Stability (`FrozenPrefixStore` + `PrefixRewriter`)
- **Content-anchored hashing (`prefix_hashes`)**: SHA-256 chain hash over `contents[0..k-1]`.
- **Batched boundary extension (`extend_min = 12`, `extend_min_chars = 36,000`, `extend_force_chars = 64,000`)**:
  - While the message count or raw delta remains below its threshold, serves the exact frozen prefix and records `prefix_saved_chars`.
  - Once both thresholds are met, or the force threshold is met, summarizes only the delta `contents[k:target]` (`extended`) and locks the new frozen prefix.
- **Single/two-message large payloads (`n < 3`, `>= 24,000` chars)**: `_apply_parts_frozen()` freezes `parts[:cutoff]` using seeded part hashes (`seed=b"parts\x00"`), keeping `n=1`/`n=2` subagent or giant-turn prefixes byte-stable across growth.
- **Persistence**: `FrozenPrefixStore` (`frozen_prefixes.json`, `max_entries = 64`) caches per-entry JSON strings (`_entry_json`) to avoid re-serializing older histories on disk writes, and `FrostByteMitmAddon` serializes outgoing requests with compact `separators=(",", ":")`.

---

## Single-Window Supervisor & Live Web Monitor

- **Supervisor (`src/frostbyte/supervisor.py`, `frostbyte serve`)**: launched by `Start-FrostByte.bat` in a single console window. Runs the Web Monitor UI in-process, spawns `mitmdump` hidden (`CREATE_NO_WINDOW`) attached to a Windows **Job Object** (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) + `SetConsoleCtrlHandler`, so closing the console window (`X` or `Ctrl+C`) terminates all background child processes cleanly. Optionally launches Antigravity IDE detached with `HTTP_PROXY`/`HTTPS_PROXY` and `NODE_EXTRA_CA_CERTS`.
- **Dashboard (`src/frostbyte/dashboard.py`, `127.0.0.1:8787`)**: zero-dependency `ThreadingHTTPServer` serving the dark observability UI and `/api/metrics` (combined CLI + MITM token savings, `frozen_chars_saved`, CLI filterable table, savings pulse chart, and MITM live debug tail).

---

## Plugin Bundle, Diagnostics & Offline Benchmark

- **Plugin installer (`src/frostbyte/plugin_installer.py`)**: `frostbyte install-plugin` and `frostbyte doctor` deploy and verify the self-contained hook/rule bundle in `~/.gemini/config/plugins/frostbyte/`.
- **Offline replay benchmark (`tools/bench_mitm.py`)**: replays Antigravity `transcript.jsonl` (+ `transcript_full.jsonl`) step-by-step through `PrefixRewriter.apply()` to compare baseline vs V1 per-category reduction (`read_tools`, `log_and_cli`, `model_text`) and `p50`/`p95`/`max` latency.

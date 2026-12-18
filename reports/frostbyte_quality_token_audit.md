# FrostByte Quality & Token Consumption Audit

## 1. FASE 0 — Baseline Outputs (Raw)

### `python -m frostbyte.cli token-audit --limit 10`
```text
FrostByte Token Audit (read-only)
Collab dir: C:\Users\prisw\AppData\Local\frostbyte\collab (exists=True)
Relay dir:  C:\Users\prisw\AppData\Local\frostbyte\web_relay (exists=True)
Summary: sessions=10 | turns=29 | total_chars=136,453 | avg_chars/turn=4,705.3 | corrupt_boards=0 | corrupt_transcript_lines=0
Relay debate tasks: count=108 (initial=42, delta=36, broker_hop=30) | avg_prompt_chars=6,951.1 | avg_output_chars=3,645.3
Categories: initial_packet=16,026 (11.7%) | delta_turn=48,370 (35.4%) | context_slices=23,948 (17.6%) | what_if=23,286 (17.1%) | contract=2,638 (1.9%) | reasoning=22,185 (16.3%)
```

### `python -m frostbyte.cli cost-report --limit 10`
```text
FrostByte Cost Report (read-only)
Collab dir: C:\Users\prisw\AppData\Local\frostbyte\collab | showing 10/181 newest
Summary: calls=15 | turn_chars=40,298 | ctx_chars=23,944 | dur=34m25s | largest=context_slices_chars | corrupt_boards=0
Breakdown: init_pkt=11,113 (10.4%), repo_map=11,733 (11.0%), delta=22,639 (21.2%), ctx=25,144 (23.5%), what_if=22,241 (20.8%), contract=2,580 (2.4%), reason=11,360 (10.6%)
Sessions:
  - 3e04091f-925d-4ab6-89f2-a7d37aad09b1 [converged] calls=5 turn=11,457 ctx=4,096 dur=21m35s largest=delta_turn_chars (init=1,809, map=2,812, delta=6,256, ctx=4,096, wi=1,791, ctr=376, rsn=1,866)
  - 78bc6d4b-be00-412e-90b4-81afe699c87d [running] calls=7 turn=18,774 ctx=8,192 dur=7m43s largest=context_slices_chars (init=3,085, map=2,812, delta=10,788, ctx=8,192, wi=3,193, ctr=323, rsn=2,611)
  - 3db7e305-5678-402f-af30-1d7df890c60e [waiting_main] calls=3 turn=10,067 ctx=11,404 dur=5m07s largest=what_if_risks_chars (init=3,284, map=2,812, delta=5,571, ctx=11,404, wi=17,257, ctr=1,881, rsn=6,883)
```

### `python -m frostbyte.cli collab-report --limit 10`
- `total_boards=181` (showing 10 newest), `corrupt_boards=0`.

### `python -m frostbyte.cli relay-audit --json`
- Total relay tasks scanned: `108` debate tasks (`initial=42`, `delta=36`, `broker_hop=30`) in `token-audit`, with recent failures including `relay_lock_busy:ws_0bb8f92177f6:waited_25s (Timed out waiting for file lock: [Errno 13] Permission denied)`.

---

## 2. FASE 1 — Static Audit & Verification of Hypotheses (H1–H5)

### Static Audit of the 5 Target Areas
1. **`src/frostbyte/debate_engine.py`** (`_build_full_debate_prompt` L777, `_build_delta_prompt` L706, `build_repo_map` L1472):
   - `build_repo_map` has `max_files=50, max_chars=2800` and is stored once on the board (`debate_repo_map`) and emitted only in `_build_full_debate_prompt` (L905), NOT in `_build_delta_prompt`.
   - `_build_full_debate_prompt` includes `format_plan_debate_log(board, max_entries=6)`, `debate_repo_map`, `format_debate_packet(board)`, contract pinning rules, and the `fb.debate.turn.v1` JSON schema.
2. **`src/frostbyte/collab_blackboard.py`** (`format_plan_debate_log` L1029, `format_execution_brief` L2695, `format_debate_packet` L2854):
   - `format_execution_brief` is capped at `max_chars=1600`, `plan_note` at `420` chars, step items at `140` chars.
   - `format_plan_debate_log` previously rendered full `note[:DEBATE_MAX_FIELD_CHARS]`, all `reasoning`, all `evidence`, all `proposed_changes`, all `branches`, and all `what_if_risks` for all `max_entries=6` turns—making it the #1 driver of `initial_packet` prompt size and `delta_turn_chars` in `cost-report`.
3. **`src/frostbyte/hook.py`** (`_plan_gate_instruction` L855, PreInvocation brief injection L3335):
   - Both have SHA-1 anti-flood guards (`gate_shown_{sid}.hash` and `brief_shown_{sid}.hash`) that replace the packet/brief body with a short pointer (`135` chars / `85` chars) when unchanged.
   - However, the surrounding static CLI wrapper (`STEP 1 / STEP 2` in `_plan_gate_instruction`, and `[FrostByte Execution Brief | Main IDE Turn ...]` in L3392-3414) is still emitted on every invocation (`2,716–2,769` chars on repeat gate calls vs `5,665–5,917` chars on first call).
4. **`src/frostbyte/smart_router.py` & `src/frostbyte/mitm_pipeline.py`** (`run_mid_task_helper_check` L2258, `mitm_pipeline.py` L776-834):
   - `mid_task_check` runs asynchronously behind the turn lock in `mitm_pipeline.py` and writes pull-only advisories; `hook.py` does not push mid-task advisories into tool calls unless pulled.
5. **`src/frostbyte/output_budget.py`, `src/frostbyte/tail_condenser.py`, `src/frostbyte/generation_shaper.py`**:
   - `OutputBudget` enforces an `8.8 KB` UTF-8 inline cap with Head-Tail folding; `tail_condenser` preserves error/traceback/summary/file:line anchors. Quality risk is low when root-cause lines are in head/tail, though middle context lines can be folded if >8.8 KB.

### Hypotheses H1–H5 Verdict

| Hypothesis | Verdict | Measured Evidence |
| --- | --- | --- |
| **H1**: Relay uses ~7,000 prompt chars/turn and ~3,600 output chars | **CONFIRMED** | `108` relay debate tasks: `avg_prompt_chars=6,951.1`, `avg_output_chars=3,645.3`. Breakdown: `initial_packet` (`n=42`) avg `12,408.1` prompt / `3,439.2` output (`69.4%` of prompt chars); `context_broker_hop` (`n=30`) avg `5,394.3` prompt / `3,831.1` output (`21.6%`); `delta_turn` (`n=36`) avg `1,881.8` prompt / `3,731.0` output (`9.0%`). |
| **H2**: Delta turn is larger than initial packet (`6,256` vs `1,809`) | **REFUTED** | Artifact of `cost_report.py:174-178`, which labels `len(format_plan_debate_log(board, max_entries=6))` as `delta_turn_chars` (`6,256`) and `len(format_debate_packet(board))` as `initial_packet_chars` (`1,809`). In actual relay prompts, `delta_turn` averages `1,881.8` chars vs `initial_packet` at `12,408.1` chars (6.6x smaller). |
| **H3**: Gate packet + execution brief injects ~2,000 chars per tool call | **PARTIALLY CONFIRMED / NUANCED** | Anti-flood SHA-1 hashes (`gate_shown_*.hash`: 43 files; `brief_shown_*.hash`: 5 files) suppress repeating the packet/brief body, but the static CLI wrapper still injects `2,716–2,769` chars per repeat gate call (vs `5,665–5,917` on first call) and `~1,850` chars per `waiting_main` brief wrapper. |
| **H4**: Old transcripts have `resolved`/`accept` without execution evidence | **CONFIRMED** | Across `76` transcript files (`498` turns): `179 / 203` (**88.2%**) of `resolved` dispositions lack `evidence` with `kind in ("test", "runtime_log")` (`85 / 103` = **82.5%** for `helper`). `137 / 173` (**79.2%**) of `accept` stances lack `test`/`runtime_log` evidence (`86 / 116` = **74.1%** for `helper`). |
| **H5**: `repo_map` (~2,800 chars) is re-sent every turn | **REFUTED** | `build_repo_map` (`max_chars=2800`) is included only in `_build_full_debate_prompt` (`debate_engine.py:905`), not `_build_delta_prompt`. Empirical relay scan: `init_total=239 (with_repo_map=133)`, `delta_total=128 (with_repo_map=0)`. |

---

## 3. FASE 2 — Implemented Improvement & Verification

### Chosen Improvement: Compact Older Turns in `format_plan_debate_log`
- **File**: `src/frostbyte/collab_blackboard.py` (`format_plan_debate_log`, L1029-1133)
- **Test File**: `tests/test_token_audit.py` (`test_format_plan_debate_log_compacts_older_entries_preserving_exec_evidence`)
- **Design**:
  - Keep **full detail** on the latest 2 turns (`entries[-2:]`).
  - Compact older turns (`entries[:-2]`) to: header + `note[:200]`, `response` dispositions (`rationale[:160]`), `evidence` with `kind in ("test", "runtime_log")` (updating `seen_evidence` only for emitted lines), and non-pruned `branches` (`1`-line summary).
  - Omit older verbose `reasoning`, non-execution `evidence`, `proposed_changes`, `pruned` branches, and `what_if_risks` (which are superseded by the latest 2 turns or `agreed_contract`).
- **Constraints Met**: Zero added relay dependency, execution evidence (`test`/`runtime_log`) preserved on all turns, and impact directly measurable via `cost-report`.

### Before vs After (`python -m frostbyte.cli cost-report --limit 10`)

| Session | `delta` Before | `delta` After | Change |
| --- | ---: | ---: | ---: |
| `3e04091f-925d-4ab6-89f2-a7d37aad09b1` | 6,256 | 3,196 | **-3,060 (-48.9%)** |
| `78bc6d4b-be00-412e-90b4-81afe699c87d` | 10,788 | 6,433 | **-4,355 (-40.4%)** |
| `3db7e305-5678-402f-af30-1d7df890c60e` | 5,571 | 2,650 | **-2,921 (-52.4%)** |
| **Combined (3 active baseline sessions)** | **22,615** | **12,279** | **-10,336 (-45.7%)** |

Overall `cost-report` `delta` share dropped from **21.2%** to **16.4%** (even with the new live session `9e23d960` included).

### Verification
- `python -m pytest -q`: **1092 passed, 1 warning** in `119.41s` (`1091` baseline + `1` new test in `tests/test_token_audit.py`).
- `python -m frostbyte.cli cost-report --limit 10`: verified `delta` reduction across all active baseline sessions (`-45.7%`).


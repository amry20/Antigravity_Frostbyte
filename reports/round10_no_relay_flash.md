# Round 10 — No web relay on the critical path (native flash debate roles)

Date: 2026-12-20. Decision by Bokir: remove the web relay from Quality Mode's
critical path; reviewer/blind/challenge/idea roles run on a native
Antigravity flash model (not lite); deterministic verifier stays the blocking
gate; the LLM idea lane stays alive and non-blocking.

## Spike (evidence, not assumption)

Endpoint: native Antigravity helper (`daily-cloudcode-pa.googleapis.com`
`/v1internal:generateContent` via cached MITM auth), same path as flash-lite.

| Model | Result |
|---|---|
| `gemini-3.5-flash` | HTTP 200 but body: "Gemini 3.5 Flash is no longer available. Please switch to Gemini 3.7 Flash in the latest version of Antigravity." (deprecated server-side) |
| `gemini-3.6-flash` / `3.7-flash` / `3.8-flash` | HTTP 404 on this endpoint |
| `gemini-3-pro` / `3.5-pro` / `2.5-pro` | HTTP 404 |
| `gemini-3-flash` | OK, ~1.05s, `modelVersion: gemini-3-flash` confirmed in raw response |
| `gemini-2.5-flash`, `gemini-3.5-flash-lite` | OK (lite ~1.03s) |

So the requested 3.5 Flash no longer exists server-side. Default debate model
is **`gemini-3-flash`** (flash, not lite), env-overridable via
`FROSTBYTE_DEBATE_FLASH_MODEL` so a future flash id is config, not code.

## Architecture change

- `debate_providers.NativeFlashDebateProvider`: occupies the legacy
  `web_relay` actor slot (board votes/blind/consensus unchanged), backed by
  the native helper endpoint with debate-role settings: model
  `gemini-3-flash`, timeout 90s, max_tokens 8192, thinking HIGH — all
  env-configurable (`FROSTBYTE_DEBATE_FLASH_*`).
- `build_default_providers()` defaults to native flash. Web relay only via
  explicit opt-in rollback: `FROSTBYTE_DEBATE_BACKEND=web_relay`. Relay code
  is retained (not purged) to avoid breaking the suite; it is simply no
  longer depended on.
- Retriever/router helper unchanged: flash-lite, 2.8s, thinking MINIMAL
  (token-lean). Only debate/idea roles pay for flash+HIGH thinking.
- `smart_router.call_helper_llm_json` gained `thinking_level` and `raw_text`
  params; defaults preserve prior behavior exactly.
- CIE/explore idea generation (`cli.py explore`) uses native flash by
  default; relay only under the same opt-in. Idea lane cap 3 in Quality Mode
  unchanged, non-blocking, separate from the execution contract.
- Deterministic gate unchanged: `frostbyte accept` + real tests remain the
  blocking definition-of-done. The LLM idea lane is where ideas beyond the
  prompt come from; the gate only answers "is it proven".

## Benchmark harness

`scripts/bench_quality_live.py --backend native` (new default): every arm and
judge runs on the same native flash model, so arms differ only in method.
`--backend relay` keeps the legacy path. Checkpoint/judge logic unchanged.

Live proof, t01 native (evidence cap 8000): **all three arms complete** —
A, C, B-blind, B-plan, B-challenge, B-synthesis all ok (first fully-complete
task; relay v2 never completed all three). Winner **B**, judges valid 2/2:
B scores 25 + 21, A 19 + 18, C 13 + 14. Total prompt chars 31,049.
Artifact: `reports/bench_native_t01.jsonl`.

Live provider proof: one blind/challenge turn via NativeFlashDebateProvider
completed ok in 4.98s, stance=counter with a falsifiable check.

## Tests

- New `tests/test_native_flash_debate.py` (5 tests): default backend is
  native not relay, relay only via opt-in, flash config defaults/env,
  provider passes model/thinking/timeout/tokens, error reason surfaced.
- Narrow: native + bench + quality_mode + quality_round6 = 30 passed.
- Full suite: **1,129 passed** (was 1,124; +5 new), 131s.

## Rollback

- `FROSTBYTE_DEBATE_BACKEND=web_relay` — debate + explore back on web relay.
- `FROSTBYTE_DEBATE_FLASH_MODEL=<id>` — different native model.
- `FROSTBYTE_DEBATE_FLASH_THINKING=LOW|MEDIUM|HIGH`,
  `FROSTBYTE_DEBATE_FLASH_TIMEOUT_SEC`, `FROSTBYTE_DEBATE_FLASH_MAX_TOKENS`.

## Not yet proven

- One native task (t01) is a signal, not the locked 10-task verdict. Run the
  full native benchmark before making Quality Mode default.
- Native flash quality vs relay pro/neon at equal method is unmeasured
  beyond t01; flash is a lower tier than neon, reliability is the trade.
- Actor name `web_relay` remains as a legacy slot label in board state;
  renaming it is cosmetic churn deferred deliberately.
- Other relay surfaces (fb-web-relay tool, dashboard, quota) still exist for
  explicit use; only the debate/idea critical path was rewired.

## Update 2026-12-20: Quality Mode is now the default
Operator decision: QM always on. `quality_mode()` returns True when
`FROSTBYTE_QUALITY_MODE` is unset/empty or truthy; explicit `0`/`false`/`no`/`off`
is the lean opt-out. Cheap purposes (qa/mid_task_check, flash-lite retriever)
stay cheap. Consequence: debate turns carry the 96k/16/8 evidence pack and
blind pre-analysis by default, so reasoning tasks cost more tokens/latency
than lean; set `FROSTBYTE_QUALITY_MODE=0` to temporarily return to lean.
Test suite pins lean via tests/conftest.py for determinism; the real
unset-env default is covered by test_quality_mode_flag.

# Round 11 — Web relay removed entirely

Date: 2026-12-20. Instruction: remove web relay fully from config, dashboard, and logic.

## Removed

### Logic
- Modules deleted (~9,800 lines): `web_relay_client.py`, `web_relay_store.py`,
  `web_relay_cdp.py`, `web_relay_cards.py`, `relay_audit.py`, `relay_doctor.py`,
  `relay_health.py`, `sidecar_manager.py`, `route_report.py`.
- `WebRelayDebateProvider`, `stream_gemini_turn`, sidecar/CDP paths, tier
  fallback, `FROSTBYTE_DEBATE_BACKEND=web_relay` (stale value ignored -> native).
- Routing: route `web_relay` removed; routes are tools/hybrid_pack/helper_direct.
  QA/meta/all-three go to native debate (`hybrid_pack`).
- MCP tools `fb_web_login/models/chat/status/reply` removed; 9 tools remain.
- Debate actor `web_relay` renamed `challenger`; legacy board state is migrated
  on read (actor aliases + legacy transport keys dropped). `file_flock` moved to
  `collab_blackboard`.
- Delta/persistent-chat debate mode removed; providers always get full prompt.
- `plugin/agents/fb-web-relay.md` deleted.

### Config / CLI
- CLI subcommands removed: `relay-doctor`, `relay-health`, `relay-audit`,
  `web-login`, `route-report`; serve CDP-login flags removed.
- `quota-report` relay accounts section removed (IDE quota kept).
- token-audit relay scan and savings-audit relay category removed.
- Supervisor no longer starts sidecar/CDP keepalive.

### Dashboard
- `/api/web-relay*` endpoints removed (accounts, login, models, auto-route).
- Web Relay tab/panel/controls removed from `dashboard.html`; office agent is
  `challenger` from native blackboard telemetry.

### Tests
- 14 relay-only test files deleted (6,114 lines); mixed tests updated to
  challenger/hybrid_pack; 2 salvage test files added.

## Kept
Native `gemini-3-flash` debate (default), Quality Mode always on
(`FROSTBYTE_QUALITY_MODE=0` opt-out), citation gate, disagreement trigger,
CIE idea lane cap 3, `frostbyte accept`, bridge/API synthesis opt-in.

## Verification
- Full suite on PC: **968 passed** (was 1,145 before removal; difference is
  deleted relay tests).
- `quality_mode()` default True; backend `native_flash`; providers
  `{challenger: NativeFlashDebateProvider, helper}`; one live native turn
  ok in 2.2s.
- Grep `relay` in src/scripts: only legacy-migration aliases in
  `collab_blackboard.py` and historical comments in `debate_providers.py`.

## Deliberately not removed
- `gemini-web2api/` folder (binary/config/logs) — outside FrostByte code,
  left for Bokir's separate decision.
- Historical `reports/bench_*` artifacts unchanged.

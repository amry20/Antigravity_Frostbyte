# FrostByte 3D Engineer Office — Architecture Specification

## 1. Core Principle: Event-Driven Telemetry (Anti-NPC)
The **3D Office** tab in the FrostByte Dashboard visualizes the 3-tier AI engineering team inside a 3D workspace using **articulated human avatars** whose postures, head/arm movements, screen projections, and status bubbles are driven **1:1 by real FrostByte telemetry**—never decorative looping NPC animations.

When an agent is not actively executing a tool, routing, reading files, or reviewing, its avatar rests in a calm `idle` / `standby` posture until a real event arrives.

---

## 2. The Three Human Engineer Avatars & State Mapping

| Agent ID | Role & Model | Workspace Station | Telemetry States (`state`) | Physical Posture & Visual Cue |
| :--- | :--- | :--- | :--- | :--- |
| `main_ide` | **Lead Engineer** (Main IDE Model · Executor & Verifier) | Main Desk + Dual Monitors + Test Chamber | `idle` \| `coding` \| `testing` \| `verified_ok` \| `error_check` | **idle:** leaning back watching screens; **coding:** leaning forward typing (`modified_files` shown on monitor); **testing:** turned toward Test Chamber; **verified_ok / error_check:** green/red chamber signal + nod/inspect. |
| `helper` | **Operations & File Specialist** (`gemini-3.5-flash-lite` · Router & Context Reader) | Center Dispatch Desk + Workspace Archive Rack | `idle` \| `routing` \| `fetching_file` \| `delivering` | **idle:** seated alert at routing panel; **routing:** turns head/arms toward Main IDE or Web Relay room when `auto_route.jsonl` logs a decision; **fetching_file / delivering:** walks/turns to Archive Rack (`NEEDS_CONTEXT` / `fb_read_slices`), delivers slice to requester, then returns and stops. |
| `web_relay` | **Senior Reviewer & Architect** (`4 Hydrogen Thinking Medium+` · Read-Only Peer) | Glass Review Room + Diff Projector + Stage-2 Gate | `disconnected` \| `standby` \| `reviewing` \| `verdict_sent` | **disconnected:** away from chair / dimmed room (`logged_in=False`); **standby:** seated reading architecture console (`logged_in=True`); **reviewing:** leaning toward diff projector (`task_*.json` `status=running`); **verdict_sent:** signals Stage-2 Gate (`approved` green / `fix_needed` red) then returns to standby. |

---

## 3. Backend Telemetry Contract: `GET /api/office-state`
Implemented in `src/frostbyte/dashboard.py` by aggregating existing single-source-of-truth stores:
- `collab_blackboard.list_blackboards()` → `goal_summary`, `modified_files`, `last_test_summary` (`command`, `exit_code`, `verified`, `updated_at_iso`), `consensus`, `last_review_verdict`.
- `web_relay_store.list_tasks()` → active (`running`) and latest completed/failed Web Relay tasks (`model`, `effort`, `purpose`, `updated_at`).
- `web_relay_store.list_auto_route_logs()` → latest Helper LLM routing decisions (`route`, `reason`, `router_model`, `ts`).
- `web_relay_store.load_state()` → `logged_in`, `account_email`, `min_web_model`, `min_web_effort`, `max_web_model`, `max_web_effort`.

### JSON Schema
```json
{
  "ok": true,
  "ts": "2026-12-14T19:40:00Z",
  "session_id": "81441cb9-3006-435f-bbeb-0a0a7cbd7479",
  "agents": {
    "main_ide": {
      "state": "idle",
      "bubble": "56 passed (exit=0)",
      "active_files": ["src/frostbyte/dashboard.py"],
      "last_test": { "command": "python -m pytest -q", "exit_code": 0, "verified": true },
      "updated_at": "2026-12-14T19:36:30Z"
    },
    "helper": {
      "state": "idle",
      "bubble": "Route -> web_relay (complex_review)",
      "target": "web_relay",
      "context_file": "",
      "updated_at": "2026-12-14T19:35:00Z"
    },
    "web_relay": {
      "state": "standby",
      "logged_in": true,
      "model": "fast",
      "effort": "medium",
      "purpose": "post_fix_review",
      "consensus": "approved",
      "bubble": "LGTM: Stage-2 approved",
      "updated_at": "2026-12-14T19:36:30Z"
    }
  },
  "active_links": [
    { "from": "helper", "to": "web_relay", "kind": "route", "active": false }
  ]
}
```

---

## 4. Frontend 3D Architecture (`src/frostbyte/static/dashboard.html`)
1. **Tab Placement:** New navigation tab `3D Office` (`data-tab="office3d"`) alongside `Overview`, `Web Relay`, `Config`, etc.
2. **Procedural Articulated Humanoids (Zero Heavy Assets):**
   - Built with **Three.js** using articulated low-poly human segments (head, torso, upper/lower arms, legs, ergonomic chairs, desks, dual monitors, archive rack, glass partition, Stage-2 Gate indicator).
   - No external multi-MB `.glb` downloads required; fast startup and consistent studio lighting matching the dashboard dark theme.
3. **State-Driven Pose Controller:**
   - Polls `/api/office-state` while the `3D Office` tab is active (e.g., every 1.5s–2s).
   - Smoothly interpolates (`lerp`/`slerp`) joint rotations and positions toward the target pose for the current telemetry `state`. Once the target pose is reached and the event finishes, motion stops completely.
4. **Camera & Inspection:**
   - Orbit camera (drag to rotate, scroll to zoom, reset view button).
   - Clicking any engineer avatar focuses the camera on their station and opens a side inspector showing their live telemetry, active files, recent Web Relay response / test output, and current status.

---

## 5. Implementation Roadmap
1. **Phase 1 — Backend Telemetry Endpoint:**
   - Add `_collect_office_state(config)` and `GET /api/office-state` in `src/frostbyte/dashboard.py`.
   - Add unit tests in `tests/test_dashboard.py` verifying state transitions (`idle`, `coding`, `testing`, `routing`, `reviewing`, `disconnected`, `standby`).
2. **Phase 2 — 3D Office Tab & Articulated Avatars:**
   - Add `3D Office` tab UI, Three.js scene, 3 articulated human avatars, data-link beams on active events, speech bubbles, and click-to-inspect drawer in `src/frostbyte/static/dashboard.html`.
3. **Phase 3 — Verification:**
   - Run `pytest` on dashboard & smart-collab suites and verify rendered layout, console errors, and live state updates in browser DevTools.

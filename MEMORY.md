# AntigravityFrostByte (`frostbyte`) — Project Memory

Diperbarui: 2026-12-15. Status: aktif & teruji (`python -m pytest -q`).

## Tujuan & Prinsip Inti
- Penerus `rtk` sebagai hook `PreToolUse` / `PreInvocation` / `PostInvocation` + MITM proxy + MCP server (`frostbyte mcp`) untuk menjaga context tetap tipis tanpa memangkas rules.
- **Autonomous Audit & Fix**: Saat audit/verifikasi menemukan bug nyata (non-destruktif), langsung perbaiki & verifikasi sebelum melapor.
- **Model Guard**: `pro` dilarang untuk smoke test, test code, atau diff khusus `tests/` — kunci ke `flash_lite` / `fast` / `auto` (`smart_router.pick_smart_web_model`, `web_relay_store.clamp_web_model_and_effort`).
- **Deploy Hook Wajib**: Setelah mengubah `src/frostbyte/`, jalankan `python -m frostbyte.cli install-plugin --no-mcp` agar hook `~/.gemini/config/plugins/frostbyte/` & `~/.gemini/config/hooks.json` ter-sync.

## Komponen & Keputusan Teknis
- **Supervisor & Login (`Start-FrostByte.bat`, `supervisor.py`, `web_relay_cdp.py`, `cli.py`)**: Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) menutup `mitmdump` & Web UI saat CMD ditutup. `serve --auto-cdp-login --cdp-refresh-minutes 5` menjalankan keepalive cookie (`sync_session` -> silent CDP -> visible CDP, cooldown `1800s`).
- **MITM Prefix & Auto-Compact V2 (`mitm_summarizer.py`, `epoch_compactor.py`, `tail_condenser.py`, `mitm_pipeline.py`)**:
  - `adaptive_thinking` **OFF by default** (`FROSTBYTE_MITM_ADAPTIVE_THINKING=0`) untuk mencegah *cache miss*; `max_output_tokens_cap=16384`, `thinking_budget_cap=4096`.
  - `Auto-Compact V2` (`DEFAULT_COMPACT_MIN_MESSAGES=96`, `DEFAULT_COMPACT_MIN_CHARS=360_000`) mengisolasi epoch per `Conversation ID` (`session_activity.json`), menjaga keseimbangan `functionCall`/`functionResponse` (`_compute_prefix_call_balance()` satu-pass O(N)), serta memakai `bust_out_chars` `1.25` di `_apply_prefix`.
  - `externalize_preserve_latest=False` default agar stubbing ContextStore (`>=16KB`) tidak memutasi `contents[-1]` turn sebelumnya; `call_mcp_tool(fb_read_slices)` tidak pernah di-rearsip.
  - `restart_compact=True` dengan guard `restart_compact_min_idle_sec=240` melindungi KV cache Google saat restart proxy cepat; `tail_frozen.json` (`PrefixRewriter`) & `session_cache_tracks.json` (`MitmPipeline`) mem-persist freeze tail & cache track lintas restart.
  - `Prompt Shaping & Dashboard` (`prompt_inspector.py`, `generation_shaper.py`, `dashboard.py`, `dashboard.html`):
  - `PinnedSystemStore` & `ToolDescCache` menstabilkan `sys_hash` & `tools_hash` hingga epoch baru; `compact_manifests=True` memadatkan `<skills>`, `<mcp_servers>`, dan `<subagents>`.
  - `native_checkpoint_strip_snapshots=True` & `ambient_skill_desc_max_chars=192`.
  - `CACHE-DROP-DIFF` (`mitm_pipeline.py`) mengecek `wire_msg_hashes` (dict key order), `req_meta_hash`, `wire_rewritten`, `auth_hash`, dan `hdr_hash` sebelum menandai `upstream_eviction` (`wire_identical=True`); `dashboard.py` mengisolasi sesi via `session_key or session_id` dan memisah `upstream_cache_drops` vs `local_cache_drops`.
  - Dashboard `127.0.0.1:8787` (`POST /api/shaping` -> `%LOCALAPPDATA%\frostbyte\mitm\shaping_config.json`), Web Relay multi-akun (`accounts_meta.json`), dan tab **3D Office** (`/api/office-state`, solid drywall rooms + doorways, CanvasTexture screens, Web Audio API).
- **ContextStore & MCP (`context_store.py`, `sandbox.py`, `mcp_server.py`, `composite_tools.py`)**:
  - SQLite FTS5 (`porter unicode61`, BM25) di `context.db`; semua output MCP di-cap `<= 8.8 KB` via `cap_utf8_bytes()`.
  - `detect_safe_mode()` meloloskan kredensial/PEM/stack-trace/SQL-DDL & melarang caching saat `has_secrets=True`.
- **Smart 3-Tier Collab & Web Relay (`smart_router.py`, `collab_blackboard.py`, `hook.py`, `web_relay_client.py`, `web_relay_store.py`)**:
  - 3 peran: Helper (`gemini-3.5-flash-lite`), Senior Reviewer (Web Relay `ws_<hash12>`), Main IDE Model (Executor/Verifier). Termasuk mode `helper_direct` & `tri_role_qa`.
  - `plugin/agents/fb-web-relay.md` **tanpa** `tools:` di frontmatter (registry Antigravity menolak `call_mcp_tool`/`mcp_*` bila `tools:` diisi); `fb_web_status` default `wait_seconds=25.0`.
  - **Workspace Relay Persisten (`ws_<hash12>`)**: `build_collab_relay_id` memetakan workspace ke `ws_<hash12>` (`DEFAULT_RELAY_MAX_TURNS=240`, `DEFAULT_RELAY_MAX_CHARS=1200000`; `mid_task_check` `count_turn=False`), `relay_turn_lock` memakai `.turn.lock` terpisah dari `.lock` metadata I/O agar lintas-proses tidak memicu `rpc_err_13`, `mitm_pipeline` fallback ke `active_workspace_cwd`/`active_workspace_relay_id` saat `board["workspace_cwd"]` kosong; `reap_orphaned_running_tasks` (status `"failed"`, ISO `updated_at`, skip live `fb-web-*` threads, memakai `os.scandir` & cooldown 60s di `list_tasks`) dipanggil saat startup `run_supervisor` & `serve_dashboard`, sementara `collab_blackboard` (`_reconcile_pending_web_task` di `load_blackboard` & `list_blackboards`, guard `set_pending_web_task`, `clear_pending_web_task(task_id=...)`, `finally:` di `run_collab_job`, & sync di `hook`/`/api/collab/dispatch`) menutup race window `pending_web_task` pasca-komplesi.
  - **Closed-Loop Consensus & Locks**: `compute_tri_consensus` mensyaratkan `executor_verified=True`, `reviewer_signoff="approved"`, dan `helper_signoff="approved"`. `_record_session_edit_guard` mereset `executor_verified=False` & `last_test_summary={}` saat edit; `PreInvocation` `inv_num==0` mereset stale `escalation_flag`; `PostInvocation` finish gate + `_check_git_commit_consensus_lock` + `_check_collab_write_lock` menjaga konsensus.
  - **Pre-Execution 3-Party Plan Consensus (`collab_blackboard.py`, `hook.py`, `smart_router.py`, `cli.py`)**: `_check_collab_write_lock` wajib `is_plan_approved(board)` saat `plan_negotiation_round>=1`/`plan_consensus!="none"` dan mengunci `pending_web_task(purpose="plan", status="running")` termasuk saat `plan_prespin` (`route="tools"`). `handle_pre_invocation` menjaga vote saat follow-up / active `last_audit_plan`; `run_collab_job` menegosiasikan `Helper <-> Reviewer` iteratif hingga `max_hops`; `cli plan-vote --vote object` dispatch via `trigger_collab_job_async(..., allow_subprocess=True)`.
  - **Circuit Breaker**: `guard_max_no_diff_turns=4`, mengecualikan `is_publish_cmd` (termasuk `frostbyte plan-vote`), `is_verify_cmd` (`pytest`/`doctor`), dan read-only `git status|diff|log|show|branch`.
  - **Short-Circuit Guard (`mitm_pipeline.py`)**: `_maybe_short_circuit_web_relay` melewatkan task `collab_managed=True` yang `collab_done=False` atau berisi `NEEDS_CONTEXT:`.
  - **Stream Pipe Drain, Keepalive & Fast Metrics (`web_relay_client.py`, `supervisor.py`, `state_store.py`, `dashboard.py`)**: `_stream_http_raw_impl` menguras sisa `stdout_fd` via `sel.select(timeout=0.0)` saat `proc.poll() is not None`, memakai `idle_cap=120` + `max_total_timeout=rem+15` via `_STREAM_MAX_TOTAL_LOCAL` (stand-alone fallback `max(30, idle*2+60, idle+180)`, `hook`/`dashboard`/`smart_router` beri `timeout=240` untuk `pro`), dan `canned_err` memanggil `_stream_gemini_turn_unlocked` tanpa re-lock; `_run_stream_with_disconnect_retry` retry 1x saat `pre_first_byte` disconnect; `supervisor.py` memakai `--set http2_ping_keepalive=10`; `state_store.read_tail_lines` seek dari EOF (`64 KiB` chunks), `dashboard` memakai aggregator inkremental stat-cached (`_collect_mitm_ledger_agg`, `_collect_usage_agg`, `_count_json_dict_keys`, `_get_cli_metrics` -> `/api/metrics` warm ~63–82ms) dan mengekspos `cache_drops`/`upstream_cache_drops`/`local_cache_drops`/`ttl_expired_turns` di `mitm.by_provider`.
  - **Stale Exec Summary Guard (`hook.py`, `smart_router.py`, `mitm_pipeline.py`)**: `last_exec_summary` di-reset saat goal berubah (kecuali `meta_orchestrator_audit`) atau instruksi non-edit (`jangan edit ...`), dan `pack_collab_brief` melewatkan `Last Exec Summary` yang goal-nya tidak cocok.

## Perintah Terverifikasi
- Test suite: `python -m pytest -q`
- Health check & hygiene: `python -m frostbyte.cli doctor`
- Sync plugin hook lokal: `python -m frostbyte.cli install-plugin --no-mcp`
- Jalankan server/proxy: `Start-FrostByte.bat` atau `python -m frostbyte.cli serve --auto-cdp-login --cdp-refresh-minutes 5`

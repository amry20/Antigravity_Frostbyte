# SmartModelColab — Visi, Tujuan Project & Next Action Handoff

> Dokumen handoff resmi untuk sesi agent berikutnya agar dapat langsung bekerja dari kondisi bersih dengan konteks lengkap dan terverifikasi.

---

## 1. Visi, Misi & Tujuan Project (`FrostByte / Super RTK`)

**FrostByte (`D:\National Seismic Instrument\AI\Super RTK`)** adalah **AI Token-Economy & 3-Tier Cognitive Orchestrator** untuk IDE agent (Antigravity / Codex / Gemini CLI).

### Masalah yang Diselesaikan
Agent coding konvensional di IDE boros kuota API, mudah kehilangan *prompt cache*, dan sering membuang ratusan ribu token model mahal hanya untuk membaca file, menebak arsitektur, atau mengulang tool call yang macet.

### Visi & Tujuan Inti
1. **Hemat Kuota API & Jaga Prompt Cache:** Mengurangi pembengkakan konteks (`command output`, `read_file`, log panjang) via *RTK / ContextStore FTS5 / MITM dedup & condenser*, serta menjaga prefix cache di jalur proxy MITM.
2. **Kolaborasi 3-Engineer Mini Team (Pembagian Peran Tegas):**
   - **Engineer 1 — Helper (`gemini-3.5-flash-lite` via cached MITM auth):** *Dispatcher & Evidence Packer*. Berpikir berbasis **State-Aware Intent + Precondition** (melihat `workspace_repo`, `workspace_entries`, `git_modified_files`, `has_pending_fix_plan`), bukan tebak regex. Mengemas bukti read-only (`Workspace Tree`, manifest, slice file, `git diff` per-file budgeted, atau telemetri runtime orchestrator) dan melakukan secret scrubbing.
   - **Engineer 2 — Web Relay (`pro` / `thinking` / `fast` via `web_relay_client.py`, 0 kuota API):** *Senior Reviewer, Auditor & Architect (Read-Only)*. Menjawab Q&A, mempelajari/mengaudit proyek, mendiagnosis bug kompleks, menyusun `Fix Plan` terstruktur, menjalankan Loop A (`NEEDS_CONTEXT:`), Stage-1 `plan_prespin`, dan Stage-2 `post_fix_review` (`LGTM:` vs `FIX_NEEDED:`).
   - **Engineer 3 — Main IDE Model (`gemini-4-hydrogen` / Codex):** *Executor & Verifier*. Aktif **hanya** saat mutasi file, eksekusi build/test/perintah lokal, flash hardware, atau menerapkan `Fix Plan` yang sudah disiapkan Senior Reviewer (`Gather -> Review -> Execute -> Verify`).
3. **Closed-Loop Shared Memory (`collab_blackboard.py`):** Menyimpan `advisory_notes` (single-consume di `inv_num >= 1`), `last_audit_plan` (handoff ke `Executor Turn`), `last_exec_summary`, deteksi loop macet (`tool_error_streak` / `high_thoughts_streak`), serta `step_index` dedup agar callback subagent tidak memicu dispatch ganda.

---

## 2. Status Terkini (Verified Baseline — 2026-12-14)

- **Repo utama FrostByte:** `D:\National Seismic Instrument\AI\Super RTK`
- **Test suite:** `python -m pytest -q` → **385 passed** (`tests/test_smart_collab.py`: **21 passed**).
- **Plugin sinkronisasi:** `python -m frostbyte.cli install-plugin` sudah dijalankan dan hash `_pkg/frostbyte` cocok dengan `src/frostbyte`.
- **Live Server (`http://127.0.0.1:8787`):** `logged_in: True`, `auto_route_policy: smart`, `auto_route_model: smart`, `pending_tasks: 0`, `escalations: 0`.
- **Perubahan uncommitted di `Super RTK`:**
  - `src/frostbyte/smart_router.py` (State-Aware Intent+Precondition matrix, `collect_workspace_telemetry`, `pack_project_overview`, `pack_tools_gather_brief`, `meta_orchestrator_audit`, per-file diff budgeting, `max_tokens=512`, `suppress_advisory` cleanup).
  - `src/frostbyte/hook.py` (`step_index` subagent callback dedup, `Gather -> Execute -> Verify` pada `route=tools`, mid-loop `post_fix_review`, `requires_post_review` reset, cross-repo relevance guard).
  - `src/frostbyte/collab_blackboard.py` (`600s` pending-task TTL, single-consume `plan` cleanup, `last_exec_summary`, `requires_post_review`).
  - `src/frostbyte/mitm_pipeline.py` (Stage-2 `post_fix_review` + persist `last_exec_summary` pada `finish_reason=STOP`).
  - `src/frostbyte/web_relay_client.py` (shared `deadline`, `gql_sub` stall fallback ke `StreamGenerate`, persist `logged_in=False` & `last_error` saat auth gagal).
  - `src/frostbyte/dashboard.py` & `src/frostbyte/static/dashboard.html` (`last_error`, endpoint `/api/collab/dispatch` & `/api/collab/status`).
  - `src/frostbyte/web_relay_store.py`, `plugin/agents/fb-web-relay.md`, `tests/test_smart_collab.py`, `MEMORY.md`.

---

## 3. Next Action Required (Untuk Agent di Sesi Baru)

### Priority 0 — Uji Live End-to-End di Sesi Baru & Bersih
Jalankan dan verifikasi perilaku aktual lewat log `%LOCALAPPDATA%\frostbyte\web_relay\auto_route.jsonl`, `tasks/*.json`, dan `http://127.0.0.1:8787/api/collab/status`:
1. **Skenario Eksplorasi Workspace (`hybrid_pack` → `web_relay`):**
   - Uji prompt alami seperti `"pelajari project di workspace ini"` atau `"gimana cara kerja sistem di repo ini?"`.
   - **Kriteria lulus:** Masuk `hybrid_pack` → `web_relay` (`pro`), `Workspace Tree` + manifest/docs terkemas, Main IDE Model tidak memanggil tool baca file sendiri.
2. **Skenario Audit Meta-Orchestrator:**
   - Uji prompt `"audit bagaimana orchestrator bekerja"` (terutama jika IDE membuka workspace lain seperti `NSI-AD24_NEO1_Lite_Firmware_ESP32`).
   - **Kriteria lulus:** `meta_orchestrator_audit=true`, `needs_runtime_brief=true`, memuat `Orchestrator State`, `auto_route`, `usage.jsonl`, `Blackboard`, `Last Exec Summary` — tanpa file repo firmware lain.
3. **Skenario Eksekusi Bug Fix (`tools` 3-Engineer Loop):**
   - Uji tugas coding substantif dan verifikasi apakah `plan_prespin`, `Gather -> Execute -> Verify`, mid-loop/Stage-2 `post_fix_review`, dan `last_exec_summary` terisi di Blackboard (`consult_count >= 1`).
4. **Skenario Aksi Trivial:**
   - Uji `"commit dan push"` → harus `route=tools`, `plan_prespin=false`, `requires_post_review=false`.

### Priority 1 — Observasi Stabilitas `gql_sub` vs `StreamGenerate`
- Sebelum perbaikan terakhir, beberapa tugas Web Relay (`pro`) sempat tertahan lama pada endpoint `gql_sub` sebelum fallback.
- **Action:** Pantau `web_relay/tasks/*.json` saat uji P0. Jika `gql_sub` masih sering mengalami stall (timeout `<= 55s` dengan `0` frame lalu fallback ke `StreamGenerate`), pertimbangkan menandai `gql_sub_unavailable=True` juga saat `timed_out and not items` (bukan hanya HTTP `404`) di [web_relay_client.py](../../src/frostbyte/web_relay_client.py) agar giliran berikutnya langsung memakai `StreamGenerate` tanpa penundaan `20–55s`.

### Priority 2 — Audit Dashboard Visual & Finalisasi Commit
1. Buka dan cek `http://127.0.0.1:8787` di browser/DevTools (status Web Relay, Collab stats, Auto-Route logs, nol console/JS error).
2. Jika semua uji P0–P2 hijau, review `git diff` di `D:\National Seismic Instrument\AI\Super RTK`, pastikan test suite penuh (`python -m pytest -q`) tetap lulus, lalu siapkan ringkasan perubahan (commit/push hanya jika user meminta).

---

## 4. Aturan Operasional Penting untuk Agent Sesi Baru

- **Plugin Sync Wajib:** Setiap kali mengubah kode di `src/frostbyte/*.py` (terutama `hook.py`, `smart_router.py`, `collab_blackboard.py`, `web_relay_client.py`), **wajib** jalankan:
  ```powershell
  python -m frostbyte.cli install-plugin
  ```
  karena `hook_entry.py` memprioritaskan salinan di `~/.gemini/config/plugins/frostbyte/scripts/_pkg/frostbyte`.
- **Jangan Restart `frostbyte serve` dari Dalam Agent:** Proses `frostbyte serve --launch-ide --kill-ide-on-exit` adalah parent process IDE; menghentikannya akan menutup sesi IDE Anda. Jika perubahan menyentuh kode in-memory (`dashboard.py`, `mitm_pipeline.py`, `web_relay_client.py`), minta user melakukan restart secara manual.
- **Perhatikan Workspace Aktif:** Workspace IDE kadang terbuka pada proyek lain (mis. `NSI-AD24_NEO1_Lite_Firmware_ESP32`), sedangkan source code FrostByte berada di `D:\National Seismic Instrument\AI\Super RTK`. Selalu cek path target sebelum menjalankan `git` atau edit file.
- **Kebersihan Test:** Jika menjalankan smoke test ke live server/Blackboard, bersihkan task/board uji sementara di `%LOCALAPPDATA%\frostbyte` setelah selesai agar `pending_tasks` tetap `0`.

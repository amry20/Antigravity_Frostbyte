# Kontrak Arsitektur: Porting Inti `agx` + 3 Super Ide Hemat Kuota ke FrostByte

Dokumen ini menetapkan kontrak teknis untuk memporting komponen inti **`xsser/agx`** (*Gemini Web Agent relay*) dan menerapkan 3 optimasi token lanjutan ke dalam repositori **FrostByte / Super RTK** tanpa perlu menginstal `agx` secara terpisah.

---

## 0. Prinsip Desain & Batasan Ruang Lingkup

1. **Isolasi Total dari Jalur Utama MITM Proxy**
   - Jalur proxy utama (`mitm_pipeline.py`) tidak boleh bergantung pada modul Gemini Web relay. Jika cookie web kedaluwarsa atau RPC Google berubah, fitur proxy/MCP lokal FrostByte harus tetap berjalan normal (*fail-isolated*).
2. **Realitas Platform Windows (Cookie Auth)**
   - Terverifikasi di `agx` (`src/chrome_cookie.py:217`): auto-ekstrak cookie Chrome lokal hanya berjalan di macOS/Linux karena Chrome Windows memakai *v20 App-Bound Encryption*.
   - Di Windows, kontrak autentikasi mengandalkan **input manual** (`Copy as cURL`, PowerShell `Invoke-WebRequest`, header `Cookie:`, atau file Netscape `cookie.txt`) yang disimpan lokal di `%LOCALAPPDATA%\frostbyte\web_relay\cookie.txt`.
3. **Non-Goals (Tidak Di-port)**
   - Tidak memporting `tui_app.py`, `svg_render.py`, `i18n_catalog.py`, `mcp_http.py` (Tailscale Funnel), maupun gateway API (`vertex_gateway.py`, `model_bridge.py`). Antigravity sudah terhubung ke FrostByte MITM + MCP lokal.
4. **Kebijakan Data & Keamanan**
   - Relay Gemini Web mengirim prompt/konteks ke endpoint web Google (`gemini.google.com/agent`) memakai sesi cookie akun pengguna (unofficial web endpoint). Cocok untuk riset arsitektur, review, dan audit non-rahasia; tidak untuk kredensial/secret atau kode dengan larangan unggah ke web.

---

## 1. Kontrak Porting Inti `agx` → FrostByte (`web_relay`)

### 1.1 Struktur Modul & Penyimpanan State

| Komponen | Lokasi Target di `Super RTK` | Sumber Referensi `agx` |
|---|---|---|
| Client RPC & Auth Cookie | `src/frostbyte/web_relay_client.py` | `agx_cli.py` (`parse_cookie_input`, `call_batchexecute`, `fetch_available_models`, `stream_gemini_turn`, `GraphQLArrayStreamParser`) |
| Parser Kartu Interaktif Web | `src/frostbyte/web_relay_cards.py` | `interactive_support.py` (`extract_prompts_from_card_container`, `_parse_card_151`, `_parse_card_154`, `format_questionnaire_answer`) |
| State Manager & Worker Async | `src/frostbyte/web_relay_store.py` | `mcp_server.py` (`_spawn_detached_worker`, `_reconcile_task_unlocked`, `_read_relay_unlocked`, `_write_relay_unlocked`) |
| Tool MCP | `src/frostbyte/mcp_server.py` | `mcp_server.py` (`_tool_mcp_model`, `_tool_relay_chat`, `_public_task_view`) |
| Relay Subagent & Hook | `plugin/agents/fb-web-relay.md`, `src/frostbyte/hook_entry.py` | `mcp_relay_agent.py` (`_build_subagent_body`, `PreInvocation` hook) |

Direktori runtime state (terisolasi dari MITM logs):
- `%LOCALAPPDATA%\frostbyte\web_relay\cookie.txt` (cookie tersanitasi, tanpa log ke stdout/telemetry)
- `%LOCALAPPDATA%\frostbyte\web_relay\state.json` (katalog model & default tier akun)
- `%LOCALAPPDATA%\frostbyte\web_relay\relays\<session_key>.json` (mapping `session_key` → `conversation_id` `c_xxx`, `subagent_id`, `model`, `effort`, `relay_enabled`)
- `%LOCALAPPDATA%\frostbyte\web_relay\tasks\<task_id>.json` (status worker background & hasil turn)

---

### 1.2 Kontrak Tool MCP Baru (`src/frostbyte/mcp_server.py`)

Semua tool baru menggunakan prefix `fb_web_*` agar konsisten dengan tool FrostByte (`fb_execute`, `fb_read_slices`, dll.).

#### A. `fb_web_login`
- **Input:** `{ "raw_input": string, "authuser"?: string }`
  - Menerima `Copy as cURL` (bash/cmd), PowerShell `Invoke-WebRequest`, header `Cookie: ...`, atau path ke `cookie.txt`.
- **Proses:** Parse & normalisasi pasangan cookie (`__Secure-1PSID`, `__Secure-1PSIDTS`, dll.), validasi via `check_cookie_health` + tes fetch model akun.
- **Output:** `{ "ok": bool, "authuser": string, "models_count": int, "best_model": string, "error"?: string }`
- **Invarian:** Nilai cookie tidak pernah dikembalikan dalam response tool atau dicatat di `usage.jsonl` / `debug.jsonl`.

#### B. `fb_web_models`
- **Input:** `{ "refresh"?: bool }`
- **Output:** `{ "models": [{ "slug": string, "display_name": string, "effort_options": string[] }], "default_model": string }`

#### C. `fb_web_chat`
- **Input:**
  ```json
  {
    "prompt": "string (wajib)",
    "session_key": "string (conversationId host, wajib)",
    "subagent_id": "string (conversationId subagent relay, opsional)",
    "model": "string (opsional, default ikut relay session / best tier)",
    "effort": "string (opsional: low|medium|high|max)",
    "local_context": "string (ringkasan diff/file minimal, opsional)",
    "prior_context": "string (konteks awal hanya untuk turn pertama c_xxx baru, opsional)",
    "wait_seconds": 25
  }
  ```
- **Perilaku:**
  1. Cek `relays/<session_key>.json`. Jika `conversation_id` (`c_...`) sudah ada, kirim sebagai lanjutan sesi stateful di Gemini Web (**delta-only**, tanpa mengulang seluruh histori lokal).
  2. Simpan `subagent_id` ke `relays/<session_key>.json` agar turn berikutnya bisa membangunkan subagent yang sama.
  3. Jalankan worker background terpisah (`_spawn_detached_worker`) dan tunggu hingga `min(wait_seconds, 25)` detik.
- **Output:**
  ```json
  {
    "task_id": "string",
    "status": "running | completed | needs_approval | needs_input | failed | cancelled",
    "conversation_id": "c_...",
    "active_model": "string",
    "display_text": "string (maks 16000 chars; truncated flag jika terpotong)",
    "assistant_truncated": false,
    "prompts": []
  }
  ```

#### D. `fb_web_status`
- **Input:** `{ "task_id": "string", "wait_seconds"?: 25 }`
- **Output:** Sama dengan `fb_web_chat`. Dipanggil **hanya** dari dalam subagent `flash_lite`, bukan dari Main Agent.

#### E. `fb_web_reply`
- **Input:**
  ```json
  {
    "task_id": "string",
    "session_key": "string",
    "answers": ["string"],
    "user_confirmed": false
  }
  ```
- **Invarian Keamanan:**
  - Kartu `151` (questionnaire): memformat jawaban pilihan pengguna.
  - Kartu `154` (sandbox confirmation): **wajib** `user_confirmed: true` dari konfirmasi eksplisit pengguna; subagent dilarang keras melakukan auto-approve.
  - Tidak ada eksekusi shell lokal atau ekspansi `@file` otomatis di sisi server MCP web relay.

---

## 2. Kontrak 3 Super Ide Optimasi Token di FrostByte

### Super Ide #1 — Persistent `flash_lite` Relay Subagent + `send_message` Reuse

**Masalah:** Jika Main Agent (`gemini-4-hydrogen`, konteks `70k–150k` token) memanggil MCP riset + melakukan polling 4–5 kali, biaya input dibayar berulang (`70k × 5` + akumulasi `thoughtSignature`). Begitu pula jika setiap tugas riset men-spawn subagent baru terus-menerus.

**Kontrak Solusi:**
1. Tambah definisi subagent ringan `plugin/agents/fb-web-relay.md` (target konteks `~2K` token, model wajib `flash_lite`).
2. **Protokol Main Agent:**
   - Main Agent **dilarang** memanggil `fb_web_chat` / `fb_web_status` langsung.
   - Main Agent cukup menyiapkan konteks lokal minimal (`git diff`, snippet ringkas) dan memeriksa `subagent_id` aktif di state sesi.
   - Jika belum ada `subagent_id` (atau tidak aktif): panggil `invoke_subagent(TypeName="fb-web-relay", Model="flash_lite", ...)`.
   - Jika `subagent_id` masih aktif: bangunkan subagent yang sama via `send_message(Recipient=subagent_id, Message=...)`.
3. **Protokol Subagent `fb-web-relay`:**
   - Menjalankan `fb_web_chat` → loop `fb_web_status(wait_seconds=25)` di dalam konteks `~2K` token miliknya hingga status terminal, lalu mengembalikan jawaban ringkas/verbatim ke Main Agent.
   - Pola reuse `send_message` yang sama juga diterapkan pada subagent `research` (`flash_lite`) untuk investigasi kode lokal multi-tahap.

---

### Super Ide #2 — Dynamic Hook Injection (`PreInvocation`) Pengganti Rule Statis

**Masalah:** Menaruh instruksi protokol atau aturan spesifik-mode di `AGENTS.md` global membuat teks tersebut ikut dibayar dan di-cache di setiap sesi (bahkan saat fitur tidak dipakai).

**Kontrak Solusi:**
1. Perluas `plugin/hooks.json` dan `src/frostbyte/hook_entry.py` (selaras dengan kontrak hook Antigravity pada [contract.md](file:///D:/National%20Seismic%20Instrument/AI/Super%20RTK/docs/archive/contract.md)):
   - Tambah handler `PreInvocation` ringan (`timeout: 5` detik, fail-open exit `0` dengan output `{}` bila tidak ada kondisi aktif).
2. **Output Kontrak `PreInvocation` (`stdout`):**
   - Saat tidak aktif / normal: `{}` (0 token tambahan).
   - Saat `relays/<conversationId>.json` memiliki `relay_enabled == true`:
     ```json
     {
       "injectSteps": [
         {
           "systemMessage": {
             "systemMessage": "[FrostByte Web Relay ACTIVE | session_key=<id> | subagent_id=<sub_id|none>] Delegate to flash_lite subagent `fb-web-relay`; never poll fb_web_status from main context."
           }
         }
       ]
     }
     ```
   - Opsional (*Context Hygiene Nudge*): jika metrik sesi di `usage.jsonl` menunjukkan `messages > 80` atau `prompt_tokens > 130000` dan `thought_signature_chars > 100000`, injeksikan pengingat 1 baris untuk batching tool / pertimbangkan `New Conversation` setelah task selesai.

---

### Super Ide #3 — Pompa Kompresi FrostByte + Guard `sys_pin_events`

**Masalah dari Telemetry Aktual (`usage.jsonl` + `server_intel.json`):**
1. Perubahan `disabled_prompt_components` (tools/skills/subagents) di tengah sesi gemuk memicu `sys_pin_events` yang merusak seluruh KV prefix cache (`~556k` uncached tokens terbuang dari 3 event).
2. `model_condense_enabled` masih `false` dan `externalize_min_bytes` masih `8192`, sehingga respons model panjang dan output tool `4–8 KB` tetap ikut terbawa di tail histori.

**Kontrak Solusi:**
1. **Tuning `shaping_config.json` (Tahap 1 — Zero-Risk):**
   - `model_condense_enabled`: `true`
   - `model_condense_mode`: `"deterministic"` (opsi hemat penuh) atau `"llm_fallback"` (`model_condense_llm_model: "gemini-2.5-flash-lite"`, `model_condense_thinking_budget: 0`)
   - `model_condense_min_chars`: `8000`, `model_condense_budget`: `2500`
   - `externalize_min_bytes`: `4096` (turun dari `8192`)
   - `native_checkpoint_max_tokens`: `140000`, `native_checkpoint_token_threshold`: `100000` *(sudah diterapkan)*
2. **Guard Perubahan `disabled_prompt_components` (`mitm_pipeline.py` & `dashboard.py`):**
   - **Deteksi Sesi Gemuk:** Saat `POST /api/shaping` mengubah `disabled_prompt_components` (atau `pin_system_instruction` / `compact_manifests` / `tool_desc_max_chars`), periksa apakah ada sesi aktif dalam 10 menit terakhir dengan `prompt_tokens >= 50000`.
   - **Kontrak Peringatan & Proteksi:**
     - Response `POST /api/shaping` menyertakan field `cache_warning`: estimasi token yang akan mengalami cold-miss jika diterapkan langsung pada sesi aktif.
     - Opsi `"defer_component_changes": true` (atau mode `pending_prompt_components` di `shaping_config.json`): perubahan komponen ditahan di buffer *pending* dan baru diaplikasikan otomatis saat `messages <= 4` (awal conversation baru) atau `compact_new_epoch == true`, sehingga cache sesi berjalan tetap utuh (`95%+`).

---

## 3. Rencana Implementasi & Kriteria Verifikasi

### Fase 1 — Pompa Kompresi & Guard `sys_pin_events`
- [x] Aktifkan `model_condense_enabled: true` + `externalize_min_bytes: 4096` di `shaping_config.json`.
- [x] Tambah deteksi sesi aktif `>= 50k` token pada `dashboard.py` (`POST /api/shaping`) + mekanisme `defer_component_changes` (`_session_strip_snapshots`) di `mitm_pipeline.py`.
- [x] **Verifikasi:** Unit test `mitm_pipeline` dan `dashboard` memverifikasi `optional_tool` tetap dipertahankan pada sesi berjalan saat toggle berubah dan baru aktif pada sesi baru, serta `POST /api/shaping` mengembalikan `cache_warning`.

### Fase 2 — Core `agx` Port (`web_relay_*` + `fb_web_*` MCP)
- [ ] Port `web_relay_client.py`, `web_relay_cards.py`, `web_relay_store.py` (tanpa dependensi TUI/SVG/gateway).
- [ ] Daftarkan `fb_web_login`, `fb_web_models`, `fb_web_chat`, `fb_web_status`, `fb_web_reply` di `src/frostbyte/mcp_server.py`.
- [ ] **Verifikasi:**
  - Unit test parser `Copy as cURL` (bash/cmd/PowerShell/Netscape), redaksi cookie pada log, parser kartu `151`/`154`, dan gate `user_confirmed: true`.
  - Smoke test `fb_web_login` → `fb_web_models` → `fb_web_chat` 2 turn beruntun memastikan `conversation_id` (`c_xxx`) tersambung (*stateful*).

### Fase 3 — Relay Subagent + `PreInvocation` Hook + Plugin Sync
- [ ] Tambah `plugin/agents/fb-web-relay.md` dan handler `--pre-invocation` di `src/frostbyte/hook_entry.py` + `plugin/hooks.json`.
- [ ] Sinkronisasi ke `%USERPROFILE%\.gemini\config\plugins\frostbyte` melalui `Install-Plugin.bat`.
- [ ] **Verifikasi:** Uji `hook_entry.py --pre-invocation` menghasilkan `{}` saat idle dan `injectSteps` yang valid saat relay aktif; uji alur `Main Agent → flash_lite subagent → send_message reuse` tanpa polling dari Main Agent.

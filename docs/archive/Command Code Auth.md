# Plan Integrasi Command Code Provider & Auth di FrostByte BYOM

Dokumen ini merancang integrasi **Command Code** (`commandcode.ai` / ekstensi VS Code `CommandCode.commandcode-vscode`) ke dalam BYOM Gateway FrostByte secara native, aman, dan tetap memanfaatkan penuh seluruh pipeline hemat token & efisiensi turn FrostByte (`BYOMRequestOptimizer`, MCP tools, hooks, dan telemetri).

---

## 1. Ringkasan Kontrak Resmi Command Code

Berdasarkan dokumentasi resmi (`commandcode.ai/docs/provider`, `commandcode.ai/docs/plans/go`, `commandcode.ai/docs/quickstart`) dan referensi resmi `CommandCodeAI/pi-commandcode-provider`:

- **Base URL Provider API:** `https://api.commandcode.ai/provider/v1`
  - `GET /provider/v1/models` — katalog model publik, mengembalikan `id`, `name`, `context_length`, dan `supported_endpoints` (serta opsional `pricing`, `max_output_tokens`, `modalities`, `reasoning`).
  - `POST /provider/v1/messages` — Anthropic Messages (`claude-*`, plus beberapa model seperti GLM-5.3 Flash, Kimi K3, DeepSeek V4.1 Flash).
  - `POST /provider/v1/responses` — OpenAI Responses (`gpt-*` dan sebagian open model).
  - `POST /provider/v1/chat/completions` — OpenAI Chat Completions (open model & OpenAI).
  - **Aturan routing ketat:** mengirim model ke endpoint yang tidak tercantum di `supported_endpoints` mengembalikan **HTTP 400** (mis. `claude-*` wajib ke `/messages`, bukan `/chat/completions`).
- **Autentikasi:**
  - `Authorization: Bearer <CMD_API_KEY>` (berlaku di semua route) atau `x-api-key: <CMD_API_KEY>` (khusus `/messages`).
  - Env var standar: `CMD_API_KEY` (fallback `COMMAND_CODE_API_KEY`).
  - Login lewat CLI (`cmd login` / `cmdc login`) atau ekstensi VS Code (`CommandCode.commandcode-vscode`) melakukan OAuth browser lalu menyimpan API key lokal di `~/.commandcode/auth.json`.
- **Batasan Plan Resmi:**
  - **GOAT / Pro / Max / Team / Pay-as-you-go credits**: mendukung Provider API.
  - **Go plan**: secara resmi **tidak** memiliki akses Provider API / third-party harness (hanya berjalan di CLI/Desktop/IDE resmi Command Code). Integrasi FrostByte tidak mencoba mem-bypass batasan plan tersebut; error `401`/`403` dari upstream akan ditampilkan secara transparan.
- **Header & Kompatibilitas Khusus:**
  - `CommandCode-Session-Id: <conversation_id>` — session/prompt-cache affinity per percakapan.
  - `x-cmd-zdr: 1` — opt-in Zero Data Retention (bila aktif dan tidak ada upstream ZDR, API mengembalikan `422` `cmd_zdr_no_providers`).
  - **Anthropic Adaptive Thinking:** Claude Opus/Sonnet 4.6+ & 5 (`claude-opus-4-6`, `claude-sonnet-4-6`, `claude-sonnet-5`, dst.) menolak `thinking: {"type": "enabled", "budget_tokens": ...}` dan mewajibkan `thinking: {"type": "adaptive"}` + `output_config.effort`.
  - **Chat Completions compat:** FrostByte (`src/frostbyte/byom/translators/openai_chat.py`) sudah memakai `role: "system"` dan `max_tokens` (tidak mengirim `role: "developer"`), sehingga sudah kompatibel.
  - **Media:** hanya `text` dan `image` (audio/file/document ditolak skema API).

---

## 2. Arsitektur & Komponen yang Diubah

### Fase 1 — Preset, Multi-Dialect Per-Model, & Header Command Code
**Tujuan:** Satu provider `command-code` dapat melayani Claude (`/messages`), GPT (`/responses`), dan open models (`/chat/completions`) secara otomatis tanpa user harus memecah menjadi 3 provider.

1. **`src/frostbyte/byom/config.py`**
   - Tambah preset `"command-code"` di `PROVIDER_PRESETS`:
     - `dialect`: `"openai-compatible"` (default fallback)
     - `base_url`: `"https://api.commandcode.ai/provider/v1"`
     - `api_key_env`: `"CMD_API_KEY"`
     - `default_context_window`: `131072`, `default_max_tokens`: `32768`
   - Tambah field opsional `dialect: str = ""` pada `BYOMModelConfig` (nilai valid: `""`, `"openai-compatible"`, `"openai-responses"`, `"anthropic-messages"`), beserta serialisasi `to_dict()` / `from_dict()` dan helper `resolve_target_dialect(provider, model) -> str`.
   - Tambah helper `is_command_code_provider(provider)` dan `apply_command_code_headers(provider, headers, *, session_id="", zdr=False)` (mengikuti pola `is_opencode_go_provider` / `apply_opencode_go_headers`):
     - Mengirim `CommandCode-Session-Id: <session_id>` bila `session_id` tersedia.
     - Mengirim `x-cmd-zdr: 1` bila ZDR diaktifkan lewat `custom_headers`, setting provider, atau env `CMD_ZDR=1`.

2. **`src/frostbyte/byom/gateway.py`**
   - Ganti 9 referensi langsung `provider.dialect` / `target.provider.dialect` pada jalur request, wire telemetry (`observe_byom_wire_payload`), `failed_payload_endpoints`, streaming SSE, dan unary response agar menggunakan `resolve_target_dialect(target.provider, target.model)`.
   - Panggil `apply_command_code_headers(...)` di `_build_upstream_request` (sejajar dengan `apply_opencode_go_headers`).
   - Pastikan URL endpoint tetap tepat saat `base = "https://api.commandcode.ai/provider/v1"` (sudah berakhir `/v1` -> `/messages`, `/responses`, `/chat/completions`, `/models`).
   - Perkaya `_extract_model_metadata(item)` di `fetch_provider_models`:
     - Parse `supported_endpoints` -> petakan `recommended_dialect` dengan prioritas:
       1. `"/messages"` -> `"anthropic-messages"`
       2. `"/responses"` untuk `gpt-*` -> `"openai-responses"`
       3. `"/chat/completions"` -> `"openai-compatible"`
       4. `"/responses"` fallback -> `"openai-responses"`
     - Parse `modalities.input` (deteksi `"image"`), boolean `reasoning`, serta alias pricing `cache_read` / `cache_write`.
     - Fallback kapabilitas keluarga model (`claude-*`, `gpt-*`, `google/*` -> vision + reasoning) bila `/models` belum mengembalikan metadata tersebut.

3. **`src/frostbyte/byom/optimizer.py`**
   - Ganti pengecekan `target.provider.dialect != "anthropic-messages"` (L451) agar memakai `resolve_target_dialect(target.provider, target.model)`.
   - Seluruh 5 tahap `BYOMRequestOptimizer` (budget/effort shaping, prompt strip & tool schema minify, dynamic system relocation, ContextStore externalization, frozen prefix rewrite & compaction) otomatis tetap berjalan sebelum translasi dialect.

---

### Fase 2 — Anthropic Adaptive Thinking untuk Claude 4.6+ / 5
**Tujuan:** Mencegah HTTP 400 saat memanggil model Claude terbaru (`claude-opus-4-6`, `claude-sonnet-4-6`, `claude-sonnet-5`, dst.) dengan reasoning aktif melalui Command Code `/provider/v1/messages`.

1. **`src/frostbyte/byom/translators/anthropic.py`**
   - Tambah detektor model adaptive thinking (mis. `_requires_adaptive_thinking(model_id)` untuk pola `opus-4.6+`, `sonnet-4.6+`, `opus-5`, `sonnet-5`, `fable-5`, `mythos-5`, atau opt-in flag model).
   - Saat reasoning aktif pada model yang mewajibkan adaptive thinking:
     - Kirim `payload["thinking"] = {"type": "adaptive"}` dan `payload["output_config"] = {"effort": <mapped_effort>}` (memetakan `minimal`/`low`/`medium`/`high`/`max` sesuai spesifikasi Anthropic).
     - Tetap kirim `payload["thinking"] = {"type": "disabled"}` saat `effort` adalah `off`/`none`.
   - Pertahankan mode `{"type": "enabled", "budget_tokens": ...}` untuk model Anthropic lama dan non-Claude Anthropic-compatible (DeepSeek/Kimi/GLM) agar kompatibilitas & prefix cache existing tidak regresi.
   - Pastikan guard `require_sig` (Claude via proxy) tetap aktif karena `"claude" in model.id.lower()` sudah berlaku untuk proxy Command Code.

---

### Fase 3 — Command Code Auth Importer (`~/.commandcode/auth.json`) + Env Fallback
**Tujuan:** Pengguna yang sudah login lewat `cmd login` / `cmdc login` atau ekstensi VS Code `CommandCode.commandcode-vscode` dapat menghubungkan akunnya dalam 1 klik/1 perintah tanpa salin-tempel manual API key, sekaligus tetap mendukung input API key Studio (`CMD_API_KEY`).

1. **Modul baru `src/frostbyte/byom/command_code_auth.py`** (ringkas & terisolasi)
   - `default_command_code_auth_path() -> Path` -> `~/.commandcode/auth.json`.
   - `import_command_code_auth_file(path: Path | None = None) -> dict[str, Any]`:
     - Validasi keamanan ketat (mengikuti pola `import_codex_auth_file` di `src/frostbyte/byom/chatgpt_auth.py`): tolak symlink, batasi ukuran file (`<= 1 MiB`), validasi JSON object.
     - Ekstrak token/API key dari struktur `~/.commandcode/auth.json` (tahan terhadap variasi key field seperti `apiKey`, `api_key`, `token`, `accessToken`, atau nested credentials) **tanpa** pernah mencetak/melog nilai rahasia.
     - Simpan API key ke vault BYOM (`byom_config.json`) pada provider `command-code` dengan masking tetap terjaga (`MASKED_SECRET`), atau simpan referensi `api_key_env` bila user memilih mode env (`CMD_API_KEY` / `COMMAND_CODE_API_KEY`).
   - `sync_command_code_provider_models(mitm_dir, *, api_key="", zdr=False, selected_models=None)`:
     - Memanggil `fetch_provider_models` ke `https://api.commandcode.ai/provider/v1/models`.
     - Meregistrasi/memperbarui provider `command-code` beserta `BYOMModelConfig` masing-masing model lengkap dengan `dialect` per model dari `supported_endpoints`, `context_window`, `supports_images`, `reasoning`, dan fallback reference pricing (`lookup_reference_pricing`).
   - *(Opsional Fase 3b)*: Validasi live token ringan (`status` / probe `/provider/v1/models` + pesan error jelas jika akun berstatus Go plan yang tidak memiliki akses Provider API).

---

### Fase 4 — CLI, Dashboard UI, & MCP Read-Only Parity
**Tujuan:** Alur konfigurasi Command Code sama mudahnya lewat CLI maupun Web Dashboard.

1. **CLI (`src/frostbyte/cli.py`)**
   - `frostbyte byom presets` otomatis menampilkan `command-code`.
   - `frostbyte byom add-provider --preset command-code --api-key-env CMD_API_KEY [--model ...] [--sync]` otomatis memakai base URL & dialect yang tepat.
   - Tambah subcommand `frostbyte byom command-code <import-auth|fetch-models|status>`:
     - `import-auth [--file path] [--sync] [--json]` — impor dari `~/.commandcode/auth.json` + opsional fetch model & sync Antigravity.
     - `fetch-models [--add] [--sync] [--json]` — ambil daftar model + tampilkan endpoint/dialect per model.
     - `status [--json]` — cek ketersediaan `~/.commandcode/auth.json`, env `CMD_API_KEY`, dan status provider `command-code` di vault (semua secret teredaksi).

2. **Dashboard API & UI (`src/frostbyte/dashboard.py`, `src/frostbyte/static/dashboard.html`)**
   - Endpoint baru (terlindung `browser_request_allowed` loopback + Origin/Sec-Fetch-Site guard):
     - `POST /api/byom/command-code/import-auth` — impor `~/.commandcode/auth.json`, opsional auto-fetch katalog model.
     - `GET /api/byom/command-code/status` — status koneksi & daftar model/endpoint terdeteksi (tanpa membocorkan token).
   - Di UI BYOM Dashboard:
     - Preset **Command Code** muncul di daftar preset dengan tombol **Import `~/.commandcode/auth.json`** + input **Studio API Key** + toggle **ZDR (`x-cmd-zdr: 1`)**.
     - Saat **Fetch Models** pada provider `command-code`, metadata `recommended_dialect` dari `supported_endpoints` otomatis terisi ke setiap model yang dipilih.

3. **Keamanan & Privasi**
   - `export-config` & `byom report` tetap me-mask `api_key` provider `command-code` (otomatis memakai mekanisme redaksi `BYOMConfig` yang sudah ada).
   - Tidak ada pembacaan/penyimpanan secret ke log, `MEMORY.md`, atau telemetri.
   - URL validation tetap melalui `validate_provider_base_url` (SSRF & scheme guard).

---

## 3. Rencana Verifikasi (Decisive Checks)

Setiap fase diverifikasi dengan unit test terisolasi (tanpa menyentuh akun/kredensial nyata):

1. **Multi-dialect routing (`tests/test_byom_command_code.py`):**
   - 1 provider `command-code` dengan 3 model (`claude-sonnet-5` -> `anthropic-messages`, `gpt-5.4` -> `openai-responses`, `deepseek/deepseek-v4-flash` -> `openai-compatible`):
     - Verifikasi `_build_upstream_request` mengirim ke `/provider/v1/messages`, `/provider/v1/responses`, dan `/provider/v1/chat/completions` masing-masing dengan payload & parser SSE/unary yang tepat.
     - Verifikasi header `CommandCode-Session-Id` terpasang konsisten dalam 1 sesi percakapan dan `x-cmd-zdr: 1` hanya muncul saat ZDR aktif.
2. **Metadata discovery (`fetch_provider_models`):**
   - Mock respons nyata `/provider/v1/models` (dengan `supported_endpoints`) -> pastikan `recommended_dialect`, `context_window`, `supports_images`, dan `reasoning` ter-parse akurat.
3. **Adaptive thinking (`tests/test_byom_translators.py`):**
   - Claude 4.6+ / 5 dengan `effort="high"` -> menghasilkan `thinking: {"type": "adaptive"}` + `output_config: {"effort": "high"}` (bukan `budget_tokens`).
   - Claude lama (`claude-3-7-sonnet` / `claude-sonnet-4`) & non-Claude (DeepSeek) -> tetap menghasilkan `{"type": "enabled", "budget_tokens": ...}` tanpa regresi.
   - `effort="off"` -> tetap menghasilkan `{"type": "disabled"}`.
4. **Auth importer (`import_command_code_auth_file`):**
   - File valid -> API key terbaca & tersimpan ter-mask; symlink, file >1 MiB, JSON rusak, atau token kosong -> ditolak bersih dengan pesan error jelas.
5. **Integrasi Optimizer + Dashboard/CLI:**
   - Verifikasi `BYOMRequestOptimizer.optimize` berjalan normal untuk ketiga dialect di bawah provider `command-code`.
   - Verifikasi endpoint `/api/byom/command-code/*` menolak cross-origin/DNS-rebinding via `browser_request_allowed` dan tidak pernah mengembalikan plaintext key.
   - Uji UI Dashboard di browser (jika fase UI dikerjakan): pilih preset Command Code, fetch models, toggle ZDR, simpan & reload.

---

## 4. Urutan Eksekusi yang Disarankan

1. **Batch 1 (Inti Gateway — dampak terbesar):** Fase 1 (`config.py`, `gateway.py`, `optimizer.py` multi-dialect + `CommandCode-Session-Id` + `x-cmd-zdr`) + Fase 2 (`anthropic.py` adaptive thinking) + unit test.
2. **Batch 2 (Auth & UX):** Fase 3 (`command_code_auth.py` importer `~/.commandcode/auth.json`) + Fase 4 (`cli.py`, `dashboard.py`, `dashboard.html`) + integration & browser checks.

---

## 5. Catatan & Pertanyaan Terbuka Sebelum Implementasi

- **Format aktual `~/.commandcode/auth.json` lokal:** Dokumentasi resmi Command Code menyebut file tersebut tidak untuk diedit manual dan tidak memublikasikan skema JSON persisnya secara terbuka. Sebelum mengunci parser di Fase 3, perlu verifikasi struktur field JSON (hanya nama key, bukan nilai token) dari instalasi Command Code lokal bila tersedia, atau mendukung beberapa kandidat key dengan fallback jelas.
- **Scope awal:** Apakah implementasi nanti langsung mencakup **Batch 1 + Batch 2** (termasuk UI Dashboard + CLI `import-auth`), atau **Batch 1 dulu** (preset + multi-dialect + headers + adaptive thinking via API key)?

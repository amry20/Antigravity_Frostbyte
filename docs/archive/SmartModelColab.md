# Kontrak Arsitektur: Kolaborasi Cerdas 3-Tier (`Main Model` + `Helper` + `Web Relay`)

Dokumen ini menetapkan kontrak teknis untuk mengubah integrasi **Helper Model** (`gemini-2.5-flash-lite` / `flash_lite`), **Gemini Web Relay** (`web_relay_client.py`), dan **Model Utama** (Antigravity Gemini / Codex) dari aturan statis berbasis regex menjadi sistem **Tri-Tier Cognitive Routing** yang adaptif, hemat kuota API, dan tetap *fail-isolated*.

---

## 0. Masalah Saat Ini (Fakta Codebase)

1. **Router murni regex statis (`src/frostbyte/hook.py`: `classify_web_relay_intent`)**:
   - Hanya mengandalkan regex `_WEB_RELAY_TOOL_PATH_RE`, `_WEB_RELAY_TOOL_ACTION_RE`, `_WEB_RELAY_QA_RE`, dan `_WEB_RELAY_SHORT_CONT_RE`.
   - Prompt ambigu dikembalikan sebagai `"auto"` sehingga Model Utama tetap dibangunkan dengan `mode=decide` dan harus menghabiskan token/turn hanya untuk menimbang apakah perlu mendelegasikan.
   - Prompt konseptual yang kebetulan menyebut satu nama file/simbol langsung diblokir ke `"tools"`, padahal cukup dijawab dengan cuplikan kode ringkas + Web Relay.
2. **Pemilihan model Web Relay statis (`state["auto_route_model"]`)**:
   - Semua prompt yang masuk ke Web Relay dipaksa memakai satu alias (`pro` atau `auto`), tidak dibedakan antara pertanyaan ringan (`fast` / `flash-lite`), sintesis desain (`pro`), dan analisis akar masalah/algoritma berat (`thinking`).
3. **Overhead "Kurir" 2-Hop saat Auto-Route**:
   - Saat `PreInvocation` memutus `route == "web_relay"`, hook menyuntikkan instruksi ke Model Utama -> Model Utama memanggil subagent `fb-web-relay` (`flash_lite`) -> subagent baru memanggil `fb_web_chat`. Akibatnya ada latensi dan biaya token koordinasi di Model Utama sebelum request web dikirim.
4. **Helper & Web Relay Terisolasi dari Sinyal Kuota & Stuck Loop**:
   - `mitm_pipeline.py` dan `quota_tracker.py` sudah memiliki metrik `cache_drop`, `turn_kind == "tool_error"`, `high_thoughts`, serta sisa kuota (`load_quota_state`, `load_quota_auth`), namun belum dimanfaatkan untuk menggeser beban kerja secara otomatis ke Web Relay/Helper saat Model Utama terjebak error berulang atau kuota menipis.

---

## 1. Peran 3-Tier & Invariant Keselamatan

| Tier | Mesin / Jalur | Peran Utama | Biaya Kuota IDE | Batas Latensi |
| :--- | :--- | :--- | :--- | :--- |
| **Tier 0 — Helper** | `gemini-2.5-flash-lite` via cached auth `quota_auth.json` (`:generateContent`) atau subagent `flash_lite` | *Semantic Router*, *Context Packer*, *Log/Error Distiller*, & *Tool Manifest Condenser* | Sangat rendah / tier terpisah | `<= 1.8s` timeout ketat |
| **Tier 1 — Web Relay** | `web_relay_client.py` (`fast`, `thinking`, `pro`, `flash-lite`) via cookie web | *Q&A Teknis*, *Architecture Review*, *Second-Opinion Debugging*, *Riset/Brainstorming* | **0 token API** | Async background (`start_background_turn`) |
| **Tier 2 — Main Model** | Antigravity Gemini 4 / Codex via MITM | *Surgical Code Edit*, *Repo/Terminal/Hardware Execution*, *Multi-tool Verification* | Tinggi (akumulatif per turn) | Jalur utama |

### Invariant Keras (Wajib Ditaati Semua Fase)
1. **Fail-Isolated**: Jika `quota_auth.json` tidak ada/expired, helper timeout (`> 1.8s`), atau cookie Web Relay invalid (`!logged_in`), sistem otomatis fallback tanpa memblokir atau melempar error ke turn IDE.
2. **Zero Prefix Cache Mutation**: Helper dan Web Relay tidak boleh mengubah `systemInstruction`, daftar tool, atau `disabled_prompt_components` pada sesi Model Utama yang sedang berjalan (*preserve prompt cache prefix*).
3. **Secret Scrubber Gate**: Setiap payload teks lokal yang dikirim ke Web Relay wajib melewati penyaringan pola secret (`.env`, `Authorization:`, Bearer token, private key PEM, cookie `1PSID`, API key). Jika terdeteksi secret yang gagal di-redact, batalkan handoff Web Relay dan fallback ke `"tools"`.
4. **Telemetry Isolation**: Call internal Helper di `hook.py` atau `mitm_pipeline.py` tidak boleh mengotori tracker `cache_drop_reason` / `tail_read_dedup` milik `session_id` Model Utama.

---

## 2. Komponen 1 — Hybrid 2-Stage Semantic Router (`hook.py`)

Menggantikan klasifikasi satu-lapis di `classify_web_relay_intent()` dengan dua tahap:

### Stage A: Fast-Path Deterministik (`< 2 ms`, Zero Network)
Langsung diputus tanpa memanggil Helper apabila pasti:
- `"skip"`: prompt kosong, marker internal `[fb-web-relay]`, subagent (`agentName == "fb-web-relay"` atau `parentConversationId` terisi), atau `invocationNum != 0`.
- `"tools"`: perintah aksi workspace/git/hardware eksplisit (`commit`, `push`, `build`, `flash`, `pytest`, `restart`, edit path lokal, lanjutan singkat `"lanjut"`, `"oke"`, `"cek"`).
- `"web_relay"` langsung (`mode=fast`): pertanyaan konseptual murni tanpa nama file/path/symbol kode dan panjang `< 350` karakter (tidak perlu memanggil Helper untuk mengonfirmasi).

### Stage B: Helper Semantic Gatekeeper (`<= 1.8 s`, JSON Output)
Dipanggil **hanya** saat Stage A menghasilkan `"ambiguous"` atau prompt hibrid (bertanya *"mengapa / jelaskan / audit / bandingkan"* sambil menyebut nama simbol/file).
- **Auth & Endpoint**: Membaca `mitm/quota_auth.json` via `load_quota_auth(mitm_dir)` (`host`, `authorization`, `project`, `user_agent`). Memanggil `:generateContent` dengan model `gemini-2.5-flash-lite` (`thinkingBudget: 0`, `maxOutputTokens: 256`, `responseMimeType: "application/json"`).
- **Kontrak Output JSON Helper**:
  ```json
  {
    "route": "web_relay | tools | hybrid_pack",
    "web_model": "fast | thinking | pro",
    "relay_topic": "kebab-case-2-4-kata",
    "needs_local_context": false,
    "target_hints": ["simbol_atau_file_jika_ada"],
    "reason": "ringkas <= 8 kata"
  }
  ```
- **Kebijakan Fallback**: Jika helper HTTP non-200, JSON rusak, atau timeout `> 1.8s` -> fallback deterministik sesuai policy mode user:
  - `conservative`: fallback ke `"tools"` (aman, tidak memaksa Web Relay).
  - `smart` / `aggressive`: fallback ke `"decide"` seperti perilaku saat ini.

---

## 3. Komponen 2 — Adaptive Web Model Selector (`smart` Mode)

Menambahkan opsi alias **`smart`** pada `auto_route_model` (di samping `auto`, `fast`, `thinking`, `pro`, dll. pada `MODE_CATEGORY_SPECS` di `src/frostbyte/web_relay_client.py`):

1. **Override Eksplisit Tetap Dihormati**: Jika user memilih `pro`, `thinking`, `fast`, atau `flash-lite` secara manual, pilihan user dipakai apa adanya.
2. **Pemetaan `smart` (`pick_smart_web_model`)**:
   - **`fast` (effort `low`)**: Q&A faktual singkat, terjemahan, sintaks/CLI flag tunggal, penjelasan konsep dasar.
   - **`pro` (effort `medium`)**: Perbandingan arsitektur, review desain, rangkuman multi-topik, *brainstorming* solusi.
   - **`thinking` (effort `high`)**: Debugging akar masalah kompleks, analisis DSP/matematika/konkurensi/protokol, *second opinion* error berulang, atau mode `hybrid_pack` dengan potongan kode.
3. **Capability Guard**: Jika model hasil pilihan tidak tersedia di `state["available_models"]`, turun ke `pick_best_account_model(state)` secara otomatis.

---

## 4. Komponen 3 — Direct Pre-Dispatch & Context-Packed Handoff

Mengurangi turn "kurir" di Model Utama dan membuat percakapan Web Relay kontekstual per topik.

### 4.1. Topical Relay Continuity (`relay_id`)
- Saat ini `hook.py` memakai `rid = validate_relay_id(conversationId)` yang mencampur seluruh topik dalam satu sesi IDE ke 1 thread Web Relay.
- Kontrak baru: mendukung turunan kunci topik `<conversation_id>__<relay_topic>` (dengan normalisasi `validate_relay_id`, batas panjang 64 char) jika `relay_topic` tersedia dan user memilih mode isolasi topik, atau tetap per `conversation_id` bila percakapan lanjutan singkat merujuk jawaban web sebelumnya.

### 4.2. Direct Pre-Dispatch di Hook (`pre_dispatch`)
- Saat `PreInvocation` memutuskan `route == "web_relay"` dengan keyakinan tinggi:
  1. Hook langsung memanggil `web_relay_client.start_background_turn(...)` dengan `prompt` user, `model` terpilih, dan `relay_id`.
  2. Jika `web_model == "fast"`, hook boleh menunggu maksimal **grace window `2.0s`** (`wait_for_task`) — bila selesai dalam `2s`, status `"completed"` sudah siap sebelum turn Model Utama dimulai.
  3. `systemMessage` yang disuntikkan menyertakan `task_id` siap-pakai (`pre_dispatched_task_id=task_...`), sehingga agen cukup memanggil `fb_web_status(task_id=...)` lewat `fb-web-relay` tanpa mengulang pembuatan task lewat `fb_web_chat`.

### 4.3. Hybrid Context Packer (`route == "hybrid_pack"`)
- Untuk pertanyaan analitis tentang kode lokal yang **tidak** meminta modifikasi file (contoh: *"jelaskan alur retry di hook.py kenapa bisa stall?"*):
  1. Helper / `hook.py` membaca maksimal `2` file/irisan terkait (`target_hints`, total `<= 8 KB` setelah *Secret Scrubber*).
  2. Membungkus prompt + cuplikan tersebut menjadi paket mandiri (*self-contained question*) dan melemparnya via `start_background_turn(..., model="thinking")` ke Web Relay.
  3. Menghemat pembacaan file berulang dan reasoning `high think` di Model Utama.

---

## 5. Komponen 4 — Stuck-Loop Escalation & Quota-Aware Shifting

Menghubungkan telemetri MITM (`usage.jsonl` + `quota_tracker.py`) dengan kolaborasi 3 tier:

### 5.1. Quota-Aware Auto-Shift
- Membaca snapshot terbaru `load_quota_state(mitm_dir)` / `load_codex_quota_state(mitm_dir)` (tanpa melakukan blocking network refresh di jalur hook):
  - Bila sisa kuota window 5-jam Model Utama **`<= 20%`** (dan mode Auto-Route aktif di `smart` / `aggressive`):
    - Perluas cakupan delegasi ke Web Relay (pertanyaan hibrid dan analisis arsitektur diprioritaskan ke `hybrid_pack` / `web_relay`).
    - Naikkan agresivitas offloading eksplorasi ke `flash_lite` dan ringkasan konteks.

### 5.2. Stuck-Loop Second Opinion (`auto_consult`)
- Sinyal **Stuck Loop** terdeteksi untuk `session_id` tertentu bila dalam `<= 120 detik` terakhir pada `usage.jsonl` terjadi:
  - `>= 2` turn berturut-turut dengan `turn_kind == "tool_error"`, **ATAU**
  - `>= 3` turn berturut-turut dengan `high_thoughts == True` tanpa hasil final / penyelesaian tool.
- Tindakan (maksimal 1x per episode stuck, ada cooldown `>= 3` turn):
  1. Helper merangkum *symptom + error terakhir + potongan konteks* menjadi query ringkas `<= 3 KB` (bebas secret).
  2. Dikirim ke Web Relay `thinking` (`relay_id = consult_<session_id>`).
  3. Hasil 2-3 hipotesis akar masalah disisipkan sebagai *advisory note* pada `PreInvocation` / pesan user berikutnya agar Model Utama langsung keluar dari loop tanpa membakar puluhan ribu `thoughts_tokens`.

---

## 6. Komponen 5 — Auto-Escalation Guard & Router Telemetry

1. **Auto-Escalation Guard**:
   - Jika Web Relay mengembalikan jawaban yang terdeteksi gagal mengakses konteks lokal (mis. menolak karena tidak bisa melihat file/workspace, atau `status in ("failed", "timed_out")` pada `fb_web_status`), `systemMessage` mengarahkan Model Utama langsung mengambil alih eksekusi menggunakan tool lokal dan menandai log sebagai `escalated_to_tools`.
2. **Skema `auto_route.jsonl` v2 (`web_relay_store.py`)**:
   - Menambahkan field opsional (kompatibel ke belakang dengan log lama):
     - `router_source`: `"fast_regex" | "helper_llm" | "quota_shift" | "stuck_consult"`
     - `web_model`: alias model Web Relay terpilih (`"fast" | "pro" | "thinking" | ...`)
     - `task_id`: ID task Web Relay jika `pre_dispatch` aktif
     - `outcome`: `"dispatched" | "web_answered" | "escalated_to_tools" | "web_failed" | "tools_kept"`
     - `router_ms`: latensi keputusan router dalam ms
3. **Kontrol & Observability Web UI (`dashboard.html` & `dashboard.py`)**:
   - Selector **Auto-Route Policy**: `Off | Smart (Hybrid) | Conservative (QA Only) | Aggressive (Quota Saver)`.
   - Dropdown **Auto-Route Model**: tambahkan opsi `Smart (Auto fast / pro / thinking)` sebagai default rekomendasi bila policy aktif.
   - Ringkasan kolaborasi di tab **Overview** & **Web Relay**: menampilkan sumber keputusan (`helper_llm`, `fast_regex`, `stuck_consult`), outcome (`web_answered` vs `escalated`), dan model Web Relay per turn.

---

## 7. Komponen 6 — Closed-Loop Auto-Interaction (`Shared Blackboard` + Async Coordinator)

Supaya **Helper**, **Web Relay**, dan **Model Utama** berinteraksi otomatis dua arah selama sesi berlangsung (bukan sekadar routing satu arah di prompt awal), ditambahkan arsitektur **Shared Session Blackboard** yang menghubungkan `hook.py` (pada semua step `invocationNum >= 0`), `mitm_pipeline.py`, dan `web_relay_client.py`.

### 7.1. Shared Session Blackboard (`collab/<session_key>.json`)
File JSON ter-lock (plus TTL cleanup otomatis) di `%LOCALAPPDATA%\frostbyte\collab\` yang menyimpan state hidup per sesi:
- `goal_summary`: ringkasan singkat tujuan user pada turn awal (diisi Helper).
- `pending_web_task`: `{ "task_id", "purpose": "qa|plan|consult|review", "model", "status", "hops_used", "max_hops": 2, "created_at" }`.
- `advisory_notes`: daftar catatan/hipotesis matang hasil Helper <-> Web Relay, masing-masing memiliki `{ "id", "source", "text", "ttl_sec": 180, "consumed": false }`.
- `tool_error_streak` & `high_thoughts_streak`: penghitung real-time dari telemetri `mitm_pipeline.py`.
- `last_consult_inv` & `escalation_flag`: cooldown agar tidak menyuntikkan nasihat berulang.

> **Kunci Arsitektur di `hook.py`**: Menghapus pembatasan kaku `if inv_num != 0: return {}` pada jalur pembacaan Blackboard. Untuk `inv_num >= 1`, `PreInvocation` **tidak memanggil LLM router lagi** (`< 25 ms`, local file read + non-blocking poll task) dan hanya menyuntikkan `advisory_notes` yang sudah matang (`consumed == false`) ke `systemMessage` step berikutnya.

### 7.2. Empat Loop Interaksi Otonom

```text
  User Prompt ──► [Hook Step 0]
                     ├──► Main Model langsung bekerja (tidak diblokir)
                     └──► [Async Coordinator]
                             │
                             ▼
                       Helper (Stage B + Context Packer + Secret Scrubber)
                             │
                             ├──► Web Relay (fast / pro / thinking)
                             │       │
                             │       ▼ (jika butuh slice lokal, max_hops = 2)
                             │    Helper baca slice read-only ─► balas ke Web Relay
                             │
                             ▼ (tulis hasil matang ke Shared Blackboard)
                  [Hook Step >= 1] ──► suntik ke Main Model sebelum step lanjut
```

1. **Loop A — Helper $\leftrightarrow$ Web Relay Autonomous Grounding (`max_hops = 2`)**:
   - Jika hasil `web_relay_client` mengandung permintaan file/definisi simbol atau klaim belum terverifikasi karena kurang konteks lokal, Coordinator menyuruh Helper mengekstrak `<= 2` irisan file read-only (`<= 6 KB`, lewat *Secret Scrubber*) dan otomatis mengirim `1` balasan lanjutan ke thread Web Relay yang sama (`conversation_id`, `parent_request_id`, `parent_response_id`) sebelum jawaban diserahkan ke Model Utama.
2. **Loop B — Non-Blocking Async Plan & Second Opinion (`Async Pre-Spin`)**:
   - Untuk task edit/debug kode multi-file, Model Utama **langsung eksekusi tool di Step 0** tanpa menunggu Web Relay.
   - Secara paralel di background, Helper memaketkan prompt + struktur modul relevan ke Web Relay `pro`/`thinking` untuk menyusun checklist risiko/arsitektur.
   - Saat Model Utama selesai membaca file dan masuk ke `invocationNum >= 1`, `PreInvocation` memeriksa Blackboard: begitu task selesai, checklist langsung disuntikkan ke `systemMessage` (**0 ms waiting penalty, 0 turn kurir**).
3. **Loop C — MITM-Triggered Watchdog (`tool_error` / `high_thoughts`)**:
   - `mitm_pipeline.py` memantau aliran request/response live; bila terdeteksi `>= 2` `tool_error` beruntun atau `>= 3` `high_thoughts` tanpa progres, MITM memicu worker background: Helper meringkas error + potongan fungsi (`<= 3 KB`), mengirim konsultasi ke Web Relay `thinking` (`relay_id = consult_<session_id>`), lalu menaruh 2–3 hipotesis ke `advisory_notes` di Blackboard agar diambil `PreInvocation` pada step berikutnya.
4. **Loop D — Post-Edit Sanity Review (Opsional, Cooldown Ketat)**:
   - Pada mode `smart`/`aggressive` dengan `auto_review=true`, setelah rangkaian edit multi-file selesai (terdeteksi dari ringkasan diff ringan `<= 4 KB`), Helper dapat meminta *quick sanity check* ke Web Relay `fast`/`pro` untuk menangkap regresi/edge case sebelum laporan akhir dikirim.

### 7.3. Rule Interlock (Anti-Noise & Anti-Conflict)
- Maksimal **1 `advisory_note` aktif** yang disuntikkan per `invocationNum`, segera ditandai `consumed = true`, dengan `ttl_sec = 180` agar saran lama tidak pernah mencemari topik baru.
- `PreInvocation` pada `inv_num >= 1` dibatasi keras `< 25 ms` (hanya read JSON Blackboard + poll non-blocking `task_*.json`; tidak pernah memblokir loop tool IDE).
- Jika `advisory_note` bertentangan dengan hasil observasi file terbaru atau task selesai lebih dulu oleh Model Utama, catatan otomatis kadaluarsa (*superseded*).

---

## 8. Rencana Implementasi Bertahap

1. **Fase 1 — Smart Model Selector, Helper Gatekeeper & Blackboard Foundation**:
   - Tambah `pick_smart_web_model()` + alias `"smart"` di `web_relay_client.py` & UI dropdown.
   - Tambah Stage A/B classifier + Helper JSON call (`quota_auth.json`, timeout `<= 1.8s`, fallback aman) di modul `src/frostbyte/smart_router.py`.
   - Tambah `src/frostbyte/collab_blackboard.py` (skema state sesi, file lock, TTL cleanup, single-consume advisory) + hubungkan ke `hook.py` (`inv_num == 0` dan non-blocking `inv_num >= 1` inject) + update `auto_route.jsonl` (`router_source`, `web_model`, `router_ms`) + unit tests.
2. **Fase 2 — Direct Pre-Dispatch, Context Packer & Helper $\leftrightarrow$ Web Relay Loop A/B**:
   - Tambah *Secret Scrubber* + *Context Packer* (`hybrid_pack`) + *Async Pre-Spin* / *Pre-Dispatch* `start_background_turn` dari `hook.py`.
   - Implementasi Coordinator Loop A (`max_hops = 2` grounding lokal read-only untuk Web Relay) dan Loop B (checklist/plan paralel untuk task coding besar) + Auto-Escalation jika Web Relay kurang konteks.
3. **Fase 3 — MITM Watchdog (Loop C/D), Quota-Aware Shift & Dashboard Controls**:
   - Hubungkan `mitm_pipeline.py` & `quota_tracker.py` (`remaining_pct <= 20%`, `tool_error >= 2`, `high_thoughts >= 3`) -> worker background Helper + Web Relay `thinking` consult ke Blackboard.
   - Tambahkan UI policy selector (`Off | Smart | Conservative | Aggressive`), toggle `auto_review`, dan panel kolaborasi 3-tier di `dashboard.py` & `dashboard.html` + verifikasi headless Brave CDP.

---

## 9. Kriteria Penerimaan (Acceptance Criteria)

- **Keamanan & Isolasi**:
  - Jika `quota_auth.json` kosong, helper timeout, atau cookie Web Relay expired, latency overhead `hook.py` pada `inv_num == 0` tetap `<= 2.0s` (`< 5 ms` untuk Stage A) dan pada `inv_num >= 1` selalu `< 25 ms`, serta tidak pernah menggagalkan turn Model Utama.
  - Payload yang mengandung secret tidak pernah terkirim ke `web_relay_client`.
  - Loop Helper $\leftrightarrow$ Web Relay dibatasi keras `max_hops <= 2` dan `advisory_note` berstatus single-consume + TTL.
- **Akurasi & Efisiensi**:
  - Prompt Q&A sederhana memakai `fast` (<3s), arsitektur/review memakai `pro`, debug/matematika memakai `thinking` saat model diset ke `smart`.
  - Pre-dispatch & Async Pre-Spin dari `hook.py` memangkas round-trip tool kurir (`fb_web_chat`) dan menyuntikkan plan/second opinion paralel tanpa memblokir eksekusi tool lokal.
- **Verifikasi**:
  - Seluruh unit tests (`python -m pytest -q`) lulus tanpa regresi pada test MITM/cache/Web Relay yang ada, ditambah test khusus untuk Stage A/B routing, Blackboard lifecycle (`inv_num >= 1`, TTL, consume once), Loop A `max_hops`, secret scrubber, quota-shift, stuck-loop consult, dan round-trip Web UI lewat headless Brave CDP.

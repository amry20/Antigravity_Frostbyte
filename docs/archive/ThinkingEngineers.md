# Rancangan: Thinking Engineers — Debat Multi-Round antar Web Relay, Command Code, Helper, dan Main IDE

Dokumen ini merancang evolusi kolaborasi 3-tier FrostByte agar **Web Relay tidak lagi monoton menjadi tukang vote**, **Main IDE punya kursi debat yang nyata**, dan **Command Code dapat masuk sebagai orchestrator/planner/rekan debat** tanpa merusak gate keselamatan yang sudah ada.

Status: rancangan, belum diimplementasikan.

---

## 1. Masalah Saat Ini (Fakta Codebase)

Peran Web Relay terasa hanya `setuju / tidak setuju / minta ini` karena kontrak output dan penyimpanannya memang memaksa begitu:

1. **Prompt memaksa verdict pendek**
   - `smart_router.py` Stage-2 reviewer: `LGTM:` + maks 2 short checks, atau `FIX_NEEDED:` + `FIX_PLAN:`.
   - Plan brief: `NEEDS_CONTEXT`, `NEEDS_LOCAL_TOOLS`, `FIX_PLAN`.
   - Tidak ada instruksi untuk menjelaskan asumsi, trade-off, alternatif, atau membantah argumen pihak lain dengan bukti.
2. **Validasi terlalu longgar untuk kualitas argumen**
   - `_is_valid_reviewer_plan` menerima teks apa pun dengan `len >= 20`.
   - “Setuju” tanpa alasan/bukti tetap bisa dianggap valid.
3. **Alasan debat dipotong berlapis**
   - `record_plan_vote` menyimpan `debate_note[:280]`.
   - `format_plan_debate_log` memotong lagi `note[:180]` dan hanya mengambil 6 entri terakhir.
   - Advisory ke Main dipotong `[:200]`/`[:260]`; `signoff_note` dipotong `[:500]`/`[:600]`.
4. **Loop revisi hanya dipicu oleh Helper**
   - Di `run_collab_job`, revisi Web Relay berjalan di `while h_vote == "object"`.
   - Bantahan Main/Executor tidak memicu round Web Relay baru; Executor cenderung menerima handoff yang sudah dipotong.
5. **Tidak ada pertukaran argumen dua arah yang terstruktur**
   - Tidak ada ID objection, status penyelesaian, `response_to`, atau kewajiban merespons objection yang masih terbuka.
   - Main hanya menerima advisory/verdict, bukan paket debat yang memungkinkan ia menguji klaim dan membantah dengan `file:line`/hasil test.
6. **Vote Main tidak terverifikasi**
   - Hook hanya menyuntik teks status gate ke Main; tidak ada pengecekan bahwa `accept` Main membawa respons terhadap objection terbuka.
   - Main bisa menjalankan `plan-vote --vote agree` tanpa alasan/bukti dan dihitung sebagai persetujuan sah.

Akibatnya model Main IDE terlihat pasif dan tidak pernah “berargumen” dengan engineer lain.

---

## 2. Tujuan dan Non-Tujuan

### Tujuan

1. **Debat multi-round sampai konvergen**—dihentikan oleh kriteria konvergensi dan dibatasi oleh budget fuse (chars/calls/tokens/waktu), bukan angka round tetap kecil seperti `max_rounds=1`/`max_rounds=3`.
2. **Semua aktor punya alasan + bukti**, bukan hanya vote.
3. **Main IDE ikut berdebat**: menerima paket debat utuh, merespons objection per ID, boleh `counter` dengan bukti lokal, dan bantahan Main memicu round berikutnya. `accept` Main hanya sah bila disertai respons terhadap objection terbuka — bukan sekadar instruksi teks.
4. **Command Code masuk sebagai orchestrator/planner** yang berduet dengan Web Relay, dan dapat juga berfungsi sebagai Helper kedua/fallback.
5. **Deterministik dan auditable**: FrostByte memegang state machine, reducer, budget, dan write-lock; bukan free-form chat antar-agent tanpa batas.
6. **Fail-closed untuk gate**: output invalid/verdict kosong/provider gagal tidak pernah menjadi approval diam-diam.

### Non-Tujuan

- Tidak mengizinkan Command Code atau Web Relay mengedit file/menjalankan shell.
- Tidak mengganti write-lock `plan_consensus=approved` dengan diskusi bebas.
- Tidak memakai hard cap round kecil sebagai satu-satunya penghenti; batas praktisnya adalah budget fuse (chars/calls/tokens/waktu). Budget itu sendiri adalah cap elastis — sebut dengan jujur, bukan “unbounded sampai konvergen”.
- Tidak membongkar endpoint HTTP internal Command Code; integrasi memakai jalur terdokumentasi (headless CLI + `COMMAND_CODE_API_KEY`).

---

## 3. Aktor dan Mandat Baru

| Aktor | Runtime | Mandat dalam debat | Boleh edit? |
|---|---|---|---|
| **Main IDE / Executor** | Antigravity Gemini / Codex | Lead Engineer. Membaca repo/test lokal, menguji klaim, `accept`/`counter`/`modify`/`reject` dengan bukti. `accept` wajib membawa `responses` per objection terbuka. Bukan penerima advisory pasif. | Hanya setelah `plan_consensus=approved` |
| **Web Relay / Senior Reviewer & Challenger** | Gemini Web Relay | Menyusun alternatif, mengkritik plan, menyatakan asumsi/trade-off/risiko, membantah dengan bukti, merevisi posisi bila argumen lawan lebih kuat. | Tidak |
| **Helper / Context Broker & Fact Checker** | `gemini-3.5-flash-lite` via `quota_auth.json` | Cepat: mengambil irisan file, memverifikasi klaim faktual, membaca test/log, memeriksa kelengkapan evidence. Tetap boleh `object`, tapi bukan satu-satunya pemicu revisi. | Tidak |
| **Command Code / Orchestrator–Planner** | Headless `cmdc -p ... --output-format json` dengan `COMMAND_CODE_API_KEY` | Menyusun plan awal, sintesis debat, revisi plan, menantang Web Relay/Main dengan alasan. Dijalankan one-shot per giliran; loop dipegang FrostByte. | Tidak |
| **FrostByte / Deterministic Arbiter** | `smart_router.py`, `collab_blackboard.py`, engine debat baru | Menyimpan transcript, memvalidasi schema, menghitung objection, `plan_hash`, progress, budget, dan memutuskan lanjut/berhenti. | — |

Command Code punya dua mode pemakaian:

- **Mode fallback/second helper** (tahap awal): pengganti/penambah Helper saat Helper utama gagal, timeout, quota habis, atau dimintai second opinion.
- **Mode orchestrator duet** (tahap lanjut): Command Code = proposer/orchestrator, Web Relay = reviewer/challenger, Helper = context/fact checker, Main = executor/verifier.

---

## 4. Kontrak Data: Debate Turn dan Objection

Semua aktor mengembalikan satu objek terstruktur (JSON murni, blok ` ```json `, atau marker `[FB_DEBATE_JSON]` yang diekstrak parser FrostByte).

```json
{
  "schema": "fb.debate.turn.v1",
  "round": 2,
  "actor": "web_relay",
  "model": "hydrogen-thinking",
  "stance": "counter",
  "plan_hash": "7f3a9c2d1e4b6a80",
  "summary": "Plan menambah cache fallback, tetapi belum menangani stale snapshot setelah restart.",
  "reasoning": [
    "Cache track dipersist di disk, jadi snapshot lama bisa cocok setelah proses restart.",
    "Test yang diusulkan hanya menguji lane hash berubah, belum menguji TTL.",
    "Ada risiko false cache-hit bila context_config_hash tidak ikut dicocokkan."
  ],
  "evidence": [
    {
      "kind": "file",
      "ref": "src/frostbyte/mitm_pipeline.py:2813-2848",
      "claim": "Lookup lane_root hanya mencocokkan msg_hashes[0].",
      "verified": true
    },
    {
      "kind": "test",
      "ref": "python -m pytest tests/test_mitm_telemetry.py -q",
      "claim": "Belum ada test TTL untuk fallback fresh rewrite.",
      "verified": false
    }
  ],
  "assumptions": [
    "idle_compact_ttl_sec tetap 270 detik pada runtime target."
  ],
  "objections": [
    {
      "id": "obj-003",
      "severity": "blocker",
      "claim": "Fallback snapshot tanpa cek TTL dapat memakai cache lama setelah restart.",
      "evidence_ref": "src/frostbyte/mitm_pipeline.py:2823-2847",
      "requested_change": "Tambahkan validasi updated_at/idle terhadap cache_ttl_sec dan test negatifnya."
    }
  ],
  "responses": [
    {
      "objection_id": "obj-002",
      "disposition": "resolved",
      "rationale": "Snapshot sekarang menyimpan context_config_hash dan updated_at.",
      "evidence_refs": ["src/frostbyte/mitm_pipeline.py:2958-2963"]
    }
  ],
  "proposed_changes": [
    {
      "file": "src/frostbyte/mitm_pipeline.py",
      "symbol": "_session_cache_tracks fallback",
      "change": "Tolak snapshot dengan updated_at lebih tua dari TTL.",
      "verify": "python -m pytest -q tests/test_mitm_telemetry.py -k cache_drop"
    }
  ],
  "verification": {
    "commands": ["python -m pytest -q tests/test_mitm_telemetry.py -k cache_drop"],
    "expected": ["fresh fallback dalam TTL terklasifikasi; stale snapshot tidak diklasifikasikan"],
    "evidence": []
  },
  "confidence": 0.82
}
```

### 4.1 Enum dan Aturan Wajib

- `actor`: `main | web_relay | helper | command_code`.
- `stance`: `propose | revise | accept | counter | reject | need_context | verify | abstain`.
- `objections[].severity`: `blocker | major | minor | question`.
- `evidence[].kind`: `file | test | diff | runtime_log | doc | reasoning`.
- `responses[].disposition`: `resolved | partially_resolved | disputed | accepted_risk`.

Aturan validasi:

1. **`accept` tidak sah** bila masih ada objection `blocker`/`major` terbuka yang belum direspons atau tidak ada rationale/bukti yang memadai.
2. **`counter`/`reject` wajib** menyertakan minimal satu objection dengan `claim`, `requested_change`, dan bukti (`evidence_ref` atau `ref`).
3. **`propose`/`revise` wajib** menyertakan `plan`/`proposed_changes` + `verification`.
4. **`need_context` wajib** menyebut path/simbol/range yang diminta + alasan singkat; Helper yang mengambilnya.
5. **Main wajib merespons setiap objection `blocker`/`major` terbuka** dengan `disposition` dan alasan/bukti lokal.
6. Teks kosong, `len >= 20` tanpa reasoning, atau “LGTM/setuju” tanpa evidence → `incomplete`, gate tetap terkunci dan memicu klarifikasi/round berikutnya.
7. **`accept` Main hanya sah jika terverifikasi secara struktural**, bukan sekadar teks: Main harus mengirim `accept` lewat `plan-vote` yang membawa `--response-to <objection_id>` untuk setiap objection terbuka (atau payload JSON `DebateTurn` dengan `responses` lengkap). `accept` tanpa `responses` lengkap = `incomplete`, gate terkunci, dan arbiter menolak menghitungnya sebagai `agree`.
8. **`abstain` netral — bukan approval dan bukan veto.** Aktor offline/gagal/quota habis/exit code fatal otomatis `abstain`. Arbiter memicu rantai fallback (Helper → Command Code sebagai second helper → eskalasi ke Main/User) sebelum menilai konvergensi. `abstain` tidak pernah dihitung `agree` dan tidak pernah membuka gate.
9. **`accepted_risk` adalah keputusan eksplisit, bukan default.** Objection `blocker`/`major` boleh ditutup `accepted_risk` hanya bila disertai risiko yang diterima + mitigasi, dan tetap tercatat di transcript; konvergensi tetap mensyaratkan Main meresponsnya.

### 4.2 Penyimpanan dan Kompatibilitas

`plan_debate_log` ditingkatkan isinya, bukan diganti sembarangan:

- Entri baru berbentuk `DebateTurn` lengkap (field penting disimpan utuh hingga batas wajar per field, mis. 2.000–4.000 char; **bukan** `[:180]`/`[:280]`).
- **Transcript lengkap wajib diarsipkan ke file sesi (`debate/<sid>.jsonl`), bukan ke board.** Board hanya menyimpan ringkasan + referensi entri (offset/id); isi `DebateTurn` utuh disimpan di jsonl. Ini mencegah board JSON + `file_flock` menjadi bottleneck saat debat multi-round membesar.
- `format_plan_debate_log` / `format_debate_packet` menampilkan: plan hash, actor, stance, reasoning, evidence, daftar objection terbuka + statusnya, dan respons terakhir. Jangan hanya menampilkan `role (vote): note[:180]`.
- Field lama tetap ada untuk kompatibilitas: `plan_consensus`, `helper_plan_vote`, `reviewer_plan_vote`, `executor_plan_vote`, `plan_negotiation_round`, `plan_hash`, `approved_plan_hash`, `plan_objection_note`.
- Mapping ke vote lama:
  - `accept` → `agree`
  - `counter`/`reject` dengan blocker → `object`
  - `need_context`/`verify` → tidak mengubah vote
  - `abstain` → tidak mengubah vote dan tidak dihitung `agree`; memicu fallback sebelum konvergensi dinilai
  - `propose`/`revise` → vote aktor tersebut `agree` pada plan_hash barunya, tetapi vote pihak lain di-reset `pending` oleh invariant `plan_hash` yang sudah ada.
- Tambahan state opsional:
  - `debate_status`: `idle | running | waiting_main | waiting_provider | converged | deadlocked | no_progress | budget_exhausted | escalated`
  - `debate_waiting_for`: `"" | "main" | "web_relay" | "command_code" | "helper"`
  - `plan_open_objections`: daftar objection terstruktur
  - `debate_budget`: `{started_at, deadline_at, chars_used, provider_calls, tokens_est}`
  - `debate_progress`: signature state terakhir untuk deteksi no-progress.

---

## 5. Alur Loop Debat Multi-Round

```mermaid
flowchart TD
    A["Goal / task masuk gate pre-execution"] --> B["Arbiter susun Debate Packet<br/>(goal, plan, open objections, evidence, budget)"]
    B --> C{"Siapa yang perlu bicara?"}
    C -->|"proposer (Command Code / Web Relay)"| D["Kirim giliran one-shot<br/>minta JSON DebateTurn"]
    C -->|"challenger (Web Relay)"| E["Kirim giliran challenged<br/>minta JSON DebateTurn"]
    C -->|"context/facts"| F["Helper ambil slice / cek klaim"]
    C -->|"waiting_main"| G["Hook inject Debate Packet ke Main IDE<br/>Main kirim stance via plan-vote/debate"]
    D --> H["Arbiter validasi schema + evidence<br/>update objections + plan_hash + vote"]
    E --> H
    F --> H
    G --> H
    H --> I{"Kriteria berhenti?"}
    I -->|"belum, ada progress"| B
    I -->|"converged"| J["plan_consensus=approved<br/>write-lock terbuka; Main eksekusi"]
    I -->|"deadlock / no-progress / timeout / budget"| K["debate_status=blocked<br/>eskalasi ringkasan ke Main/User<br/>gate tetap terkunci"]
```

### 5.1 Urutan Giliran

Tidak harus selalu satu pola kaku, tetapi urutan default:

1. **Proposal awal**: Command Code (jika aktif) atau Web Relay menyusun plan + verification.
2. **Kritik independen**: Web Relay menantang plan (atau Command Code menantang Web Relay saat mode sebaliknya); Helper mengambil konteks yang diminta.
3. **Fact check**: Helper memverifikasi klaim yang bisa dicek di repo/test; mengembalikan evidence, bukan sekadar vote.
4. **Main review**: hook menyuntikkan Debate Packet ke Main; Main membaca kode/test lokal (read-only), lalu menjawab semua objection terbuka dengan `accept`/`counter`/`revise` + evidence. `accept` Main hanya sah bila membawa `responses` per objection terbuka.
5. **Reducer**: perbarui objection, `plan_hash`, vote, `debate_progress`.
6. Bila ada objection terbuka, plan berubah, atau bukti baru → round berikutnya. Bila tidak ada progress → fuse.

Setiap giliran provider adalah **satu panggilan one-shot**; tidak ada satu proses agent yang hidup terus. Loop, giliran, dan resume dikendalikan arbiter FrostByte dan disimpan di board (aman untuk background job lintas-proses).

### 5.2 Kriteria Berhenti (Konvergensi)

Debat selesai `converged` hanya bila **semua** ini benar:

1. Semua aktor yang punya kewajiban pada artifact saat ini sudah punya turn untuk `plan_hash` terbaru.
2. Tidak ada objection `blocker`/`major` yang masih `open` atau `partially_resolved` (kecuali `accepted_risk` eksplisit dengan alasan + mitigasi).
3. Main sudah merespons semua objection terbuka dan stance akhirnya `accept` dengan `responses` lengkap (terverifikasi struktural, bukan teks).
4. `helper_plan_vote=agree`, `reviewer_plan_vote=agree`, `executor_plan_vote=agree` pada `plan_hash` yang sama. Aktor yang `abstain` tidak pernah dihitung `agree`: arbiter memicu fallback (Helper → Command Code second helper) terlebih dahulu, dan bila tetap abstain, eskalasi `accepted_risk` eksplisit ke Main/User — bukan auto-approve.
5. Plan memuat langkah verifikasi (`verification.commands`/expected evidence).

Baru setelah itu `plan_consensus=approved` dan write-lock terbuka.

### 5.3 Fuse Penghentian (Budget sebagai Cap, Bukan Batas Round Tetap)

Tidak ada kebijakan `max_rounds=1/3`. Batas praktisnya adalah **budget fuse** — budget adalah cap elastis berbasis biaya, bukan “bebas sampai konvergen”. Pengaman yang dipakai:

- **No-progress fuse**: state signature `(plan_hash, open_objection_ids, evidence_refs, normalized_argument_hashes)` berulang/tidak berubah melewati ambang window progress → `debate_status=no_progress`.
- **Deadlock detection**: dua blocker saling bertentangan tanpa evidence baru dan tanpa perubahan plan → `deadlocked`.
- **Timeout fuse**: total wall-clock sesi debat melewati budget (`debate_budget.deadline_at`).
- **Budget fuse**: total karakter prompt/response, estimasi token, atau jumlah panggilan provider melewati batas konfigurasi.
- **Provider failure fuse**: provider terus gagal (auth/quota/rate-limit/exit code fatal) setelah fallback yang tersedia habis.

Saat fuse terpicu: jangan auto-approve; simpan seluruh transcript, kirim ringkasan konflik + saran langkah ke Main/User, gate tetap terkunci.

---

## 6. Integrasi Command Code

### 6.1 Jalur Resmi

Command Code dipanggil lewat **headless mode** yang terdokumentasi, bukan endpoint internal:

```powershell
# Windows: cmdc; Unix/macOS: cmd
cmdc -p "<prompt self-contained>" `
  --output-format json `
  --model google/gemini-3.5-flash-lite `
  --max-turns 1 `
  --skip-onboarding
```

- Auth: `COMMAND_CODE_API_KEY` di environment (atau login lokal untuk mesin developer).
- Parsing: ambil baris terakhir `{"type":"result", ..., "finalText": "..."}`; ambil JSON DebateTurn dari `finalText`.
- Exit code dipakai sebagai **sinyal best-effort, bukan kontrak**: pemetaan di bawah adalah asumsi kerja yang wajib diverifikasi terhadap `cmdc` headless sungguhan sebelum diimplement. Nilai kerja — `3` auth, `5` rate limit, `6` network, `7` server error, `8` max turns, `9` no response, `10` insufficient credits. Apa pun hasilnya (termasuk exit code tak dikenal), petakan ke `abstain`/`provider_error` + fallback/fuse, jangan pernah `accept`.

### 6.2 Batasan Keamanan

- Jangan pakai `--yolo`; jangan pakai `--trust`/`-t` agar hooks/MCP project tidak aktif.
- Jalankan dari cwd netral/kosong; prompt harus self-contained (jangan mengandalkan Command Code membaca repo sendiri).
- Default headless memblokir write/shell; tetap batasi `--max-turns 1`.
- Jangan mengirim secret; semua prompt/evidence lewat `scrub_secrets`.
- Jangan biarkan output Command Code menjadi instruksi langsung untuk membuka gate; hanya arbiter yang mengubah state.
- Parser JSON DebateTurn wajib menolak field oversize, prototype-pollution, dan escape/injection; jangan pernah `eval` output provider.

### 6.3 Mode Peran

1. **Second helper / fallback**
   - Helper utama (`gemini-3.5-flash-lite` via quota Antigravity) tetap prioritas untuk hot path.
   - Command Code dipanggil bila Helper gagal/quota habis, atau sebagai second opinion saat Helper `object`/confidence rendah.
   - Disagreement tidak mayoritas otomatis: eskalasi ke Web Relay/Main.
2. **Orchestrator duet dengan Web Relay**
   - Command Code = proposer/orchestrator; Web Relay = reviewer/challenger independen.
   - Helper = context broker/fact checker; Main = executor/verifier.
   - Duet berjalan multi-round lewat arbiter sampai kriteria konvergensi/fuse, bukan satu round.

---

## 7. Perubahan Komponen per File

| File | Perubahan |
|---|---|
| `src/frostbyte/collab_blackboard.py` | Schema `DebateTurn`/objection/evidence; simpan reasoning utuh di jsonl transcript, board hanya ringkasan + referensi; `record_debate_turn`, `apply_debate_transition`, `compute_debate_convergence`, `format_debate_packet`; migrasi entri lama; field state baru; tetap memakai `file_flock` hanya untuk board ringkas. |
| `src/frostbyte/smart_router.py` | Prompt Web Relay baru (Reviewer & Challenger); prompt Helper fact-check; parser JSON + validator schema; hapus pemotongan `[:240]`/`[:280]` untuk reasoning; revisi dipicu objection aktor mana pun; adapter provider; loop diganti pemanggilan arbiter. |
| `src/frostbyte/hook.py` | Inject **Debate Packet** lengkap (bukan advisory 200 char) ke Main saat `waiting_main`; tampilkan ID objection terbuka + cara merespons per ID; validasi `accept` Main (`--response-to` untuk setiap objection terbuka); write-lock tetap sampai `plan_consensus=approved`. |
| `src/frostbyte/cli.py` | Perluas `plan-vote` (tetap backward-compatible): dukung `--reason`, `--evidence`, `--response-to`, `--stance`, atau payload JSON; tampilkan objection terbuka; dispatch round lanjutan lewat jalur background/dashboard yang sudah ada. |
| `src/frostbyte/debate_engine.py` (baru) | State machine loop, actor scheduling, progress/deadlock/timeout/budget fuses, reducer objection, transcript jsonl, rantai fallback abstain. |
| `src/frostbyte/debate_providers.py` (baru) | Interface `DebateProvider` + adapter `web_relay`, `helper`, `command_code_headless`; timeout/error/exit-code mapping (best-effort); validasi output. |
| `src/frostbyte/dashboard.py` + `static/dashboard.html` | Panel Debate: timeline actor/stance/reasoning/evidence, open/resolved objections, provider latency/error, status konvergensi/fuse. |
| `src/frostbyte/web_relay_client.py` | Tidak perlu rombak protokol; gunakan task Web Relay seperti biasa. Pastikan error canned/refusal/quota diteruskan sebagai `provider_error` agar fallback/fuse bekerja. |
| `tests/test_*` | Test schema parser, loop multi-round, Main counter, `accept` Main tanpa respons ditolak, abstain/fallback, no-progress/timeout/budget, provider fallback, write-lock, migrasi. |

### 7.1 Perubahan Prompt Kunci

- **Web Relay**: hapus batasan “max 2 short checks”; wajibkan JSON `DebateTurn`, alasan, asumsi, trade-off, evidence; saat `accept` tetap sebut risiko/verifikasi yang belum tercakup; saat menolak wajib alternatif/requested change.
- **Helper**: jadikan fact-checker yang mengembalikan `evidence` + `verified`; boleh `object` hanya dengan bukti; bukan satu-satunya pemicu revisi.
- **Main IDE**: hook menyuntikkan Debate Packet; perintahkan Main memeriksa klaim terhadap repo/test, lalu mengirim `stance` + `responses` untuk setiap objection terbuka; `accept` hanya sah dengan respons lengkap; tidak boleh menulis file sebelum gate approved.
- **Command Code**: prompt self-contained berisi goal, plan, objection terbuka, evidence; wajib output JSON `DebateTurn`; `--max-turns 1`; tanpa tool repo.

---

## 8. Konfigurasi yang Diusulkan

Nama env berikut proposal (bukan kontrak produk Command Code):

```text
FROSTBYTE_DEBATE_ENABLED=1
FROSTBYTE_DEBATE_PROPOSER=command_code        # command_code | web_relay
FROSTBYTE_DEBATE_REVIEWER=web_relay
FROSTBYTE_COMMAND_CODE_BIN=cmdc               # cmd di Unix
FROSTBYTE_COMMAND_CODE_MODEL=google/gemini-3.5-flash-lite
FROSTBYTE_COMMAND_CODE_TIMEOUT_SEC=20
FROSTBYTE_DEBATE_TIMEOUT_SEC=600
FROSTBYTE_DEBATE_BUDGET_CHARS=400000
FROSTBYTE_DEBATE_BUDGET_CALLS=40
FROSTBYTE_DEBATE_NO_PROGRESS_WINDOW=5
```

Semua fuse dapat dikonfigurasi; nilainya bukan batas round debat, melainkan pengaman biaya/waktu/progress — dan sekaligus merupakan cap praktis yang menghentikan debat. Default final dikalibrasi dari telemetry.

---

## 9. Tahapan Implementasi

### Tahap 1 — Debat Berargumen Tanpa Command Code
- Schema `DebateTurn` + objection/evidence di blackboard; transcript utuh ke jsonl, board ringkas.
- Prompt Web Relay/Main baru, parser JSON, hapus truncation reasoning.
- Main menerima Debate Packet dan bisa `counter`; bantahan Main memicu round baru.
- Validasi `accept` Main terhadap objection terbuka; `accept` tanpa respons = `incomplete`.
- Loop multi-round sampai konvergen (dibatasi budget fuse); fence status; test.
- Tujuan: memperbaiki monotonitas Web Relay dan Main pasif lebih dulu.

### Tahap 2 — Command Code sebagai Second Helper / Fallback
- Adapter `command_code_headless` + mapping exit code (best-effort, diverifikasi dulu).
- Feature flag; fallback saat Helper gagal/quota; second opinion saat disagreement.
- Semantik `abstain` + rantai fallback Helper → Command Code → eskalasi.
- Test provider, secret scrub, write/shell tetap diblokir.

### Tahap 3 — Command Code sebagai Orchestrator Duet Web Relay
- Aktifkan mode proposer Command Code + reviewer Web Relay + Helper context broker + Main executor.
- Loop multi-round penuh, dashboard debate, telemetry biaya/latency/konvergensi.
- Rollout bertahap untuk task kompleks/pre-execution plan; tetap bisa dimatikan kembali ke Web Relay saja.

---

## 10. Kriteria Penerimaan (Definition of Done)

1. Web Relay menghasilkan `DebateTurn` dengan reasoning + evidence; `plan_debate_log` dan Debate Packet menampilkan alasan utuh (tidak `[:180]`).
2. `LGTM`/`setuju` tanpa alasan/bukti ditolak sebagai `incomplete`; gate tidak terbuka.
3. Main dapat mengirim `counter` dengan `file:line`/hasil test; counter Main memicu round Web Relay/Command Code berikutnya meski Helper setuju.
4. `accept` Main tanpa `responses` lengkap untuk objection terbuka ditolak `incomplete`; gate tidak terbuka.
5. Aktor `abstain` tidak membuka gate: fallback (Helper → Command Code) berjalan lebih dulu, lalu eskalasi `accepted_risk` bila tetap abstain.
6. Perubahan `plan_hash` menginvalidasi vote/acceptance lama; tidak ada stale approval.
7. Loop berjalan lebih dari 1 round dan berhenti saat konvergen; batas praktisnya budget fuse (chars/calls/tokens/waktu), bukan angka round tetap sebagai kebijakan.
8. No-progress, deadlock, timeout, budget habis → status berhenti eksplisit, ringkasan konflik tersedia, gate tetap terkunci.
9. Output malformed/provider error/exit code gagal tidak pernah menjadi `agree`; exit code dipakai best-effort dan exit code tak dikenal dipetakan `abstain`/`provider_error`.
10. Command Code tidak pernah menerima `--yolo`/`--trust`, berjalan one-shot di cwd netral, dan API key tidak pernah masuk log.
11. Write-lock tetap memblokir edit sampai `plan_consensus=approved`; `plan-vote` lama tetap kompatibel.
12. Full test suite lulus, termasuk test baru untuk multi-round, Main rebuttal, `accept` tanpa respons, abstain/fallback, fuse, dan migrasi board.

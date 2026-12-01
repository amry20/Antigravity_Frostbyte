# AntigravityFrostByte (`frostbyte`) — Project Memory

Diperbarui: 2026-12-01. Status: aktif & teruji (`59/59` pytest pass).

## Apa ini
Penerus plugin `rtk` (v1.0.0, rtk-ai via WinGet) sebagai **hook PreToolUse** untuk agent Antigravity/Gemini CLI. Tujuan: menahan pertumbuhan token context dengan mengondensasi output tool **sebelum** masuk context, bukan memangkas rules.

## Motivasi
- Baseline prompt harus setipis mungkin; panel Customizations Antigravity sempat 5.112/20.000 token (sudah dipangkas: 15 plugin dihapus, GEMINI.md dikurus 923 → ~503 token).
- Context itu akumulatif — tiap turn menempel. Output tool panjang (build log, test dump, file besar) adalah sumber bengkak terbesar setelah rules.
- Pengalaman user: tiap kali agent berhenti bertanya → round-trip baru mengirim ulang seluruh history → mahal. Karena itu agent dibuat autonomous (lihat GEMINI.md rule 2).

## Batas rtk lama yang mau diatasi
1. Hanya menyadap `run_command` — `view_file`/`read_url_content` lolos.
2. Deterministik murni (regex) — pola output tak dikenal (JSON nested, ANSI, tabel) lolos tanpa kondensasi.
3. Timeout 10 detik, tanpa fallback cerdas.
4. Tanpa cache — command idempoten diproses ulang tiap kali.
5. Tanpa telemetri — penghematan tidak terukur.

## Desain inti (disepakati)
```
hook PreToolUse (frostbyte) → tangkap run_command, view_file, read_url_content
  Level 1: kondenser deterministik (dedup baris, potong ANSI, collapse whitespace, head/tail)
  Level 2 (belakangan): kondenser semantik LLM flash untuk output > N KB pola tak dikenal
  Cache: hash(cmd+cwd+size) → hasil, TTL
  Ledger: token_disimpan per command/sesi → perintah stats
```

## Keputusan teknis
- Bahasa: **Python 3.11** (single-window supervisor `frostbyte serve` memakai Windows Job Object `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` untuk mematikan `mitmdump` & Web UI saat CMD ditutup).
- **MITM Prefix Summarizer (V1/V1.5)**: `mitm_summarizer.py` memakai `_extract_response_text()` (unwrap dict `functionResponse.response` agar `select_key_lines()` berjalan pada payload teks, bukan diringkas menjadi `JSON object (1 keys): output`), `_condense_call_args()` V1.5 (`DEFAULT_CALL_ARG_TIER="content"`, `safe`→`content`→`all`, semantic anchor `path/lines/bytes/sha256`, `DEFAULT_CALL_ARG_BUDGET=260` & `DEFAULT_CALL_CONTENT_BUDGET=400`, plus `measure_reread_rate()` DoD), `select_key_lines()` (template dedup `[×N]` + TF-IDF/signal + MMR `λ=0.7`), frozen prefix `FrozenPrefixStore` (`max_entries=64`, LRU `touch()`, skip store untuk payload one-shot `len(parts) <= tail_parts` & turn `is_helper`), batching anti-cache-miss (`extend_min=12`, `extend_min_chars=36000`, `extend_force_chars=64000`), budget `900` chars untuk read-code tools (`read_file`/`view_file`/`sqz_read_file`/`get_code_snippet`), serta `tools/bench_mitm.py`.
- **CLI Cache & UI**: `cache.py` mendukung regex/argumen berkutip (`_strip_safe_quoted`); `dashboard.py` (`127.0.0.1:8787`) me-render `src/frostbyte/static/dashboard.html` dengan CLI + MITM metrics, breakdown, Savings Pulse, **Output & Thinking Tokens** (`usage.jsonl`, memisahkan Main Model vs IDE Helper & mendeteksi anomali `cache_drop`/`high_think`), dan toggle live Thinking Shaping (`POST /api/shaping` → `%LOCALAPPDATA%\frostbyte\mitm\shaping_config.json`, hot-reload di `frostbyte_mitm_addon.py`).
- **Output & Thinking Token Controls**: `mitm_telemetry.py` + `frostbyte_mitm_addon.py` menangkap `usageMetadata` secara pass-through (`response.stream` SSE / JSON) ke `%LOCALAPPDATA%\frostbyte\mitm\usage.jsonl`, memisahkan turn `is_helper` vs utama (`routine_tool` / `tool_error` / `reasoning`), mengaktifkan adaptive thinking (`FROSTBYTE_MITM_ADAPTIVE_THINKING=1`, `FROSTBYTE_MITM_ROUTINE_THINKING_LEVEL=LOW`, `FROSTBYTE_MITM_MAX_OUTPUT_TOKENS=32768`, dengan auto-fallback bila HTTP 400); `plugin/rules/AGENTS.md` menambahkan pedoman output ringkas & batching tool call.
- Hook plugin ditaruh di `~\.gemini\config\plugins\frostbyte\` (format hook + rules standar, client-agnostic: Gemini CLI & Antigravity).
- `rtk.exe` lama (winget rtk-ai) masih ada di mesin dan tidak dihapus — bisa jadi pembanding benchmark.

## Referensi
- Format hook plugin rtk lama: `hooks.json` PreToolUse matcher `run_command`, command = binary eksternal, timeout 10 dtk.
- Rules pendamping rtk lama: output dianggap hasil lengkap; re-run via `rtk bypass <cmd>` bila tak terpakai.
- Latar arsitektur thin-agent ada di memory sesi QwenWork (30 Nov 2026).

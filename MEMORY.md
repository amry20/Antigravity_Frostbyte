# AntigravityFrostByte (`frostbyte`) — Project Memory

Diperbarui: 2026-12-01. Status: aktif & teruji (`75/75` pytest pass).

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
- **MITM Prefix Summarizer (V1/V1.5 + Auto-Compact V2)**: `mitm_summarizer.py` memakai `_extract_response_text()`, `_condense_call_args()` V1.5 (`DEFAULT_CALL_ARG_TIER="content"`, `DEFAULT_CALL_ARG_BUDGET=260` & `DEFAULT_CALL_CONTENT_BUDGET=400`, plus `measure_reread_rate()` DoD), eager tail condensation bersyarat (`DEFAULT_TAIL_EAGER_MIN_CHARS=12_000` untuk `run_command`/`exec_command`/`shell_command`, melindungi `contents[-1]` dan mencegah cache bust ekor untuk output <12k chars), batch boundary lebih hemat cache (`DEFAULT_EXTEND_MIN=20`, `DEFAULT_EXTEND_MIN_CHARS=60_000`, `DEFAULT_EXTEND_FORCE_CHARS=120_000`), serta `FrozenPrefixStore` (`max_entries=64`, LRU `touch()`). **Auto-Compact V2** kini ON secara default (`DEFAULT_COMPACT_MIN_MESSAGES=40`, `DEFAULT_COMPACT_MIN_CHARS=140_000`, `DEFAULT_COMPACT_SUMMARY_BUDGET=8_000`) dan memicu epoch deterministik (`build_compaction_pair` → `(user_summary, model_ack)` di `compact_epochs.json`, key `(format_version, model, context_config_hash, raw_prefix_hash)`) hanya di batas turn `is_complete_compaction_boundary(contents)` dengan auto-disable jika HTTP 400.
- **CLI Cache & UI**: `cache.py` mendukung regex/argumen berkutip (`_strip_safe_quoted`); `dashboard.py` (`127.0.0.1:8787`) me-render `src/frostbyte/static/dashboard.html` dengan CLI + MITM metrics, `uncached_tokens`, **Output & Thinking Tokens** (`usage.jsonl`, memisahkan Main Model vs IDE Helper), serta toggle live **Thinking Shaping** & **Auto-Compact V2** (`POST /api/shaping` → `%LOCALAPPDATA%\frostbyte\mitm\shaping_config.json`, hot-reload di `frostbyte_mitm_addon.py`).
- **Output & Thinking Token Controls**: `mitm_telemetry.py` + `frostbyte_mitm_addon.py` menangkap `usageMetadata` secara pass-through (`response.stream` SSE / JSON) ke `%LOCALAPPDATA%\frostbyte\mitm\usage.jsonl`, memisahkan turn `is_helper` vs utama (`routine_tool` / `tool_error` / `reasoning`), mengaktifkan adaptive thinking (`FROSTBYTE_MITM_ADAPTIVE_THINKING=1`, `FROSTBYTE_MITM_ROUTINE_THINKING_LEVEL=LOW`, `FROSTBYTE_MITM_THINKING_BUDGET=4096`, `FROSTBYTE_MITM_MAX_OUTPUT_TOKENS=16384`, dengan auto-fallback bila HTTP 400); `plugin/rules/AGENTS.md` menambahkan pedoman output ringkas & batching tool call.
- Hook plugin ditaruh di `~\.gemini\config\plugins\frostbyte\` (format hook + rules standar, client-agnostic: Gemini CLI & Antigravity).
- `rtk.exe` lama (winget rtk-ai) masih ada di mesin dan tidak dihapus — bisa jadi pembanding benchmark.

## Referensi
- Format hook plugin rtk lama: `hooks.json` PreToolUse matcher `run_command`, command = binary eksternal, timeout 10 dtk.
- Rules pendamping rtk lama: output dianggap hasil lengkap; re-run via `rtk bypass <cmd>` bila tak terpakai.
- Latar arsitektur thin-agent ada di memory sesi QwenWork (30 Nov 2026).

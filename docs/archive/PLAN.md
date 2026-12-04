# Super RTK — Project Plan

## Tujuan
Menghemat token context agent dengan mengondensasi output tool (command & pembacaan file via `rtk2`) **sebelum** masuk percakapan. Terukur: ledger menjawab "berapa token dihemat per command".

> Catatan kontrak ([contract.md](contract.md)): Antigravity `PostToolUse` hanya menerima `{}` dan tidak bisa menulis ulang hasil tool bawaan. Karena itu intersepsi output langsung dilakukan pada `run_command` lewat `PreToolUse.overwrite.CommandLine`, sedangkan `view_file` ditangani lewat `rtk2 read` + guard opsional (`RTK2_GUARD_READS=1`).

## Fase 0 — Fondasi
- [x] Repo init, struktur folder (`src/rtk2/`, `plugin/`, `tests/`, `pyproject.toml`)
- [x] Protokol hook: baca JSON event dari stdin (`PreToolUse`), keluarkan output terkondensasi ke stdout (`overwrite.CommandLine`), exit code `0` fail-open
- [x] Format plugin: `plugin/` (`plugin.json`, `hooks.json`, `rules/AGENTS.md`, `scripts/hook_entry.py`) + `rtk2 install-plugin` ke `~\.gemini\config\plugins\super-rtk\`
- [x] Test harness: feed event JSON sintetis → assert hasil

## Fase 1 — Kondenser deterministik (MVP)
- [x] `condense(text) -> CondenseResult`:
  - [x] strip ANSI escape & `\r` progress overwrite
  - [x] dedup baris berurutan
  - [x] collapse whitespace berlebih
  - [x] head+tail dengan marker `… N lines omitted …` di tengah
  - [x] deteksi JSON/JSONL: summarize keys+count, sisakan error entries
  - [x] batas output configurable (`RTK2_MAX_BYTES`, default `4096`)
- [x] **Invasif minimal**: exit code, sinyal error, angka summary test dipertahankan
- [x] Cache: `hash(cmd + cwd)` → hasil + timestamp, TTL 5 menit, deteksi command idempoten
- [x] Ledger: append JSONL per sesi `{ts, session_id, cmd, cwd, raw_bytes, out_bytes, est_tokens_saved, exit_code, cached, strategy}`

## Fase 2 — Integrasi
- [x] Hook `run_command` (primary, `overwrite.CommandLine` via `--b64`)
- [x] Guard opsional `view_file` (>200 baris tanpa rentang baris, `RTK2_GUARD_READS=1`) + CLI `rtk2 read`
- [x] Rules pendamping tipis (`plugin/rules/AGENTS.md`)
- [x] Uji live di Antigravity (`PreToolUse` `overwrite.CommandLine` + `rtk2 exec` + `rtk2 stats`); `agy -p "/hooks"` terverifikasi (uji interaktif Gemini CLI standalone belum dijalankan) setelah `rtk2 install-plugin`

## Fase 3 — Kondenser semantik (LLM, opsional)
- [x] Output > `RTK2_LLM_MIN_BYTES` (jika `RTK2_LLM=1` & `GEMINI_API_KEY` ada) → ringkas via Gemini Flash
- [x] Fallback ke Level 1 bila LLM gagal/timeout (budget 3 dtk)
- [x] Prompt kondensi melarang membuang error/exit-code/fakta numerik

## Fase 4 — Perkakas
- [x] `rtk2 stats` — agregat ledger: hemat per hari, top command
- [x] `rtk2 bypass` — jalankan tanpa kondensi
- [x] `rtk2 flush` — bersihkan cache
- [x] `rtk2 install-plugin` & `rtk2 doctor` — instalasi & diagnostik plugin

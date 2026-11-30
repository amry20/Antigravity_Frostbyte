# Super RTK — Project Memory

Dibuat: 2026-11-30. Status: perencanaan (belum ada kode).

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
hook PreToolUse (rtk2) → tangkap run_command, view_file, read_url_content
  Level 1: kondenser deterministik (dedup baris, potong ANSI, collapse whitespace, head/tail)
  Level 2 (belakangan): kondenser semantik LLM flash untuk output > N KB pola tak dikenal
  Cache: hash(cmd+cwd+size) → hasil, TTL
  Ledger: token_disimpan per command/sesi → perintah stats
```

## Keputusan teknis
- Bahasa: **Python 3.11** (sudah terinstall; iterasi cepat; SDK google-antigravity 0.1.24 juga sudah ada). Go/Rust menyusul kalau butuh binary tunggal.
- Scope MVP: **Level 1 saja** — hook + kondenser deterministik + ledger. LLM (Level 2) setelah framework terbukti.
- Hook plugin ditaruh di `~\.gemini\config\plugins\super-rtk\` (format hook + rules standar, client-agnostic: Gemini CLI & Antigravity).
- `rtk.exe` lama (winget rtk-ai) masih ada di mesin dan tidak dihapus — bisa jadi pembanding benchmark.

## Referensi
- Format hook plugin rtk lama: `hooks.json` PreToolUse matcher `run_command`, command = binary eksternal, timeout 10 dtk.
- Rules pendamping rtk lama: output dianggap hasil lengkap; re-run via `rtk bypass <cmd>` bila tak terpakai.
- Latar arsitektur thin-agent ada di memory sesi QwenWork (30 Nov 2026).

# Super RTK (`rtk2`)

PreToolUse hook dan CLI condenser untuk Antigravity dan Gemini CLI yang meringkas output command sebelum masuk ke context percakapan, dilengkapi cache TTL idempoten dan ledger penghematan token.

## Arsitektur (Selaras [contract.md](contract.md))

- **Intersepsi `run_command`**: Hook `PreToolUse` menulis ulang `toolCall.args.CommandLine` melalui `overwrite` menjadi `rtk2 exec --b64 ...`, sehingga shell hanya mengembalikan output yang sudah dikondensasi.
- **Level 1 Kondenser Deterministik**: Strip ANSI/progress `\r`, dedup baris berurutan, collapse whitespace, ringkas JSON/JSONL (tetap menyisakan entri error), serta head+tail truncation dengan marker `… N lines omitted …` sambil menjaga error, exit code, dan angka summary test.
- **Level 2 Kondenser Semantik (Opsional)**: Aktif bila `RTK2_LLM=1` dan `GEMINI_API_KEY` tersedia untuk output besar, dengan batas timeout 3 detik dan fallback otomatis ke Level 1.
- **Cache & Ledger**: Cache TTL 5 menit untuk perintah read-only/idempoten (`hash(cmd + cwd)`) dan ledger JSONL per sesi untuk agregasi `rtk2 stats`.
- **`view_file` / `read_url_content`**: Sesuai `contract.md`, `PostToolUse` tidak bisa mengubah output tool bawaan. Secara default keduanya diizinkan; aktifkan `RTK2_GUARD_READS=1` bila ingin memblokir `view_file` file >200 baris tanpa rentang baris dan mengarahkannya ke `rtk2 read <path>`.

## Instalasi & Uji Cepat

```powershell
# Jalankan test suite
python -m unittest discover -s tests -v

# Pasang paket lokal (opsional jika ingin perintah `rtk2` di PATH)
uv pip install --system -e .

# Pasang bundle plugin self-contained ke ~/.gemini/config/plugins/super-rtk
python -m rtk2 install-plugin
python -m rtk2 doctor
```

## Perintah CLI

- `rtk2 hook` — Jalankan sebagai hook `PreToolUse` (stdin/stdout JSON).
- `rtk2 exec -- <cmd>` — Eksekusi command lewat kondenser, cache, dan ledger.
- `rtk2 bypass -- <cmd>` — Eksekusi langsung tanpa kondensasi.
- `rtk2 read <path> [--start N] [--end M]` — Baca dan kondensasi file lokal.
- `rtk2 stats [--json]` — Tampilkan ringkasan penghematan token dari ledger.
- `rtk2 flush` — Bersihkan cache.
- `rtk2 install-plugin` — Pasang/perbarui bundle plugin di `~/.gemini/config/plugins/super-rtk/`.
- `rtk2 doctor` — Cek status runtime dan validitas plugin.

## Variabel Lingkungan

| Variabel | Default | Fungsi |
|---|---|---|
| `RTK2_MAX_BYTES` | `4096` | Batas target ukuran output (bytes) |
| `RTK2_CACHE_TTL` | `300` | TTL cache command idempoten (detik) |
| `RTK2_DATA_DIR` | `%LOCALAPPDATA%\rtk2` / `PLUGIN_DATA` | Lokasi `cache/` dan `ledger.jsonl` |
| `RTK2_BYPASS` | `0` | `1` untuk melewati kondensasi |
| `RTK2_GUARD_READS` | `0` | `1` untuk memblokir `view_file` besar tanpa rentang baris |
| `RTK2_GUARD_READ_MAX_LINES` | `200` | Ambang batas baris untuk `RTK2_GUARD_READS` |
| `RTK2_LLM` | `0` | `1` untuk mengaktifkan kondenser Gemini Flash opsional |
| `RTK2_LLM_MIN_BYTES` | `8192` | Ukuran minimum output untuk memicu Level 2 |
| `RTK2_LLM_TIMEOUT` | `3.0` | Timeout request LLM (detik) |

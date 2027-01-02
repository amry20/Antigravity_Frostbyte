## [Executor — Temuan Lapangan 5 Sesi Real Non-Self-Host (`DPLL_Ultrasonic_Frequency_Tracking`), 2027-01-02]

1. **Path relatif pada shared MCP membuang Turn 1 di workspace non-self-host (4/5 sesi: `64e49655`, `62099da9`, `07254f21`, `72604d9c`):**
   - Head-Shot menampilkan path relatif (`src/main.cpp`, `src/eeprom_config.cpp`) di samping header `Workspace root: D:/Formulatrix/DPLL_Ultrasonic_Frequency_Tracking`.
   - Saat AI utama memanggil `fb_read_slices` / `fb_batch_search` / `fb_map` dengan path relatif, shared MCP server (`CWD = Super RTK`) mengembalikan `[error: file not found]` / `[path not found]` atau map `Super RTK`, sehingga membuang 1 turn + 2 tool call sebelum model beralih ke path absolut.
   - **Saran perbaikan:** (a) teruskan `_handoff["workspace"]` di `mcp_server.py` ke `read_slices` agar path relatif selesai ke workspace sesi asal; (b) pertimbangkan menampilkan path absolut atau catatan eksplisit path absolut saat workspace berbeda dari CWD MCP, serta mekanisme workspace handoff serupa untuk `fb_batch_search`/`fb_map`.

2. **Telemetri `workspace` pada event `anti_reread` dari shared MCP mencatat `Super RTK` alih-alih workspace sesi:**
   - Pada 7 event `narrow_tool_contract` dari sesi DPLL (`64e49655`, `07254f21`, `947065aa`), `headshot_events.jsonl` mencatat `"workspace": "Super RTK"`, `"workspace_path": "D:/National Seismic Instrument/AI/Super RTK"` karena `mcp_server.py` belum meneruskan `_handoff["workspace"]` ke `read_slices` / `append_anti_reread_event`.
   - **Saran perbaikan:** teruskan `workspace=_ar_ws` dari `resolve_mcp_read_handoff` ke `read_slices(..., anti_reread_workspace=_ar_ws)`.

3. **Telemetri `pack_usage_status="miss"` semu saat model langsung memakai kutipan verbatim Head-Shot tanpa membaca ulang:**
   - Pada Run 2 (`62099da9`) dan Run 5 (`72604d9c`), `gemini-4-hydrogen-tiered-high` memanfaatkan semua slice verbatim Head-Shot langsung untuk jawaban akhir dan hanya membaca celah yang belum tercakup (`main.cpp:L2368-L2416`), namun `pack_usage` tetap mencatat `pack_usage_status="miss"` dan `pack_used=false`.
   - **Saran perbaikan:** bedakan status `verbatim_consumed_no_reread` (atau pertimbangkan pembacaan celah komplementer pada file target + keberadaan sitasi verbatim) agar kepatuhan anti-re-read tidak dihitung sebagai `miss`.

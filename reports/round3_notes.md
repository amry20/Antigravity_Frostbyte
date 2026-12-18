# Round 3 Notes — Advisory Push & Context Slice Leaks

## Apa berubah
- **D1 (`src/frostbyte/smart_router.py:4043-4056`)**: `add_advisory_note(..., source="web_relay", purpose="mid_task_check")` kini menyetel `pull_only=True` (selaras dengan `run_mid_task_helper_check` di baris `2286-2298`). TTL `180.0`, isi badge, dan update `reviewer_summary` tidak berubah.
- **D2 (`src/frostbyte/hook.py:894`)**: `_plan_gate_instruction()` kini memanggil `collab_blackboard.format_debate_packet(board, compact=True)` sehingga body `content[:700]` dari `debate_shared_slices` tidak lagi disuntikkan ke prompt executor (hanya ref).
- **Tests**: `tests/test_smart_collab.py:1753-1776` diperbarui agar memeriksa kontrak pull-only (`pop_next_advisory_note` = `None`, `pull_advisory_notes` = 1); harness regresi baru di `tests/test_round3_leak_closure.py`.
- **Plugin sync**: `python -m frostbyte.cli install-plugin --no-mcp` dijalankan agar hook lokal terbarui.

## Apa yang TIDAK berubah
- Prompt relay di `src/frostbyte/debate_engine.py:796` tetap non-compact (`format_debate_packet(board)`) — panjang packet penuh tetap `2368` char.
- `Objections`, `Agreed contract`, `DEGRADED QUORUM`, dan `Verification` di `format_debate_packet()` tetap verbatim saat `compact=True` (`collab_blackboard.py:2932-2969`).
- Jalur bukti eksekusi (`kind=test` / `runtime_log`), quality floor, `.venv`, `CatGPT-Gateway-main`, dan board sesi lain tidak disentuh.

## Hasil terukur & catatan gap
- **D1**: `midcheck_push` turun `True` -> `False` (`pop_next_advisory_note` = `None`); `frostbyte advisory --sid <sid>` tetap mengembalikan note; `reviewer_summary` tetap ter-update.
- **D2**: Packet `format_debate_packet` turun `2368` -> `170` char (**-92.8%**). Full gate `hook._plan_gate_instruction` turun `4615` -> `2417` char (**-47.6%**); tidak mencapai target >=60% karena boilerplate instruksi `STEP 1`/`STEP 2` tetap ~2,2 KB (tidak dipangkas agar kontrak gate utuh).
- **Cost-report**: `cost-report --json` mengukur `debate_context_slices` yang disimpan di board untuk sesi relay aktif (`total_context_chars` naik `14940` -> `19036` hanya karena sesi ini sendiri menjalankan debate gate saat berjalan; sesi historis `4dd72009`/`9e23d960`/`3e04091f` tidak berubah).

## Risiko
- Executor tidak lagi menerima isi slice secara gratis di dalam gate instruction. Ini **benar** karena executor memiliki file langsung di workspace dan dapat membacanya on-demand via `read_file`/`fb_read_slices` dengan line range presisi, sementara relay tetap menerima isi slice penuh di packet non-compact.

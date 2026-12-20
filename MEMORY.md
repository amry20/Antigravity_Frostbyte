# AntigravityFrostByte (`frostbyte`) - Project Memory

Diperbarui: 2026-12-20. Status: aktif & teruji (`python -m pytest -q`, terakhir **968 passed**).

## Tujuan & Prinsip Inti
- Penerus `rtk` sebagai hook `PreToolUse` / `PreInvocation` / `PostInvocation` + MITM proxy + MCP server (`frostbyte mcp`) untuk menjaga context tetap tipis tanpa memangkas rules.
- **Tujuan Bokir**: hemat token dan mutu diskusi dikerjakan bersamaan, bukan salah satu. Ide di luar prompt dikembangkan lewat jalur ide terpisah (CIE), bukan scope creep diam-diam. Bokir tidak mau API berbayar sebagai jalur utama.
- **Autonomous Audit & Fix**: Saat audit/verifikasi menemukan bug nyata (non-destruktif), langsung perbaiki & verifikasi sebelum melapor.
- **Deploy Hook Wajib**: Setelah mengubah `src/frostbyte/`, jalankan `python -m frostbyte.cli install-plugin --no-mcp` agar hook `~/.gemini/config/plugins/frostbyte/` & `~/.gemini/config/hooks.json` ter-sync.

## Arsitektur Sekarang (native, tanpa web relay)
- **Executor**: model utama Antigravity pilihan pengguna.
- **Challenger / Blind / Ide**: `gemini-3-flash` native lewat jalur resmi Antigravity (`NativeFlashDebateProvider` di `debate_providers.py`). Aktor debat bernama **`challenger`** (dulu `web_relay`; migrasi baca state board lama dipertahankan).
- **Helper**: `gemini-3.5-flash-lite`, retriever/fact-checker saja, **bukan signatory** — objection-nya tetap memblokir, tapi ia tidak memberi sign-off.
- **Quality Mode selalu ON secara default** (`collab_blackboard.quality_mode()`). Opt-out hanya eksplisit: `FROSTBYTE_QUALITY_MODE=0` / `false` / `no` / `off`. Isinya: evidence pack besar, blind pre-analysis sebelum rencana executor, debat penuh hanya saat blind dan plan tidak sepakat (pemicu disagreement berbasis root cause), jalur ide CIE maksimal 3 ide per explore run, gate sitasi deterministik (sitasi `file:line` dicek terhadap evidence/file nyata, sitasi palsu diperbaiki non-LLM), dan `frostbyte accept` wajib PASS sebelum commit.
- **Supervisor** (`Start-FrostByte.bat`, `supervisor.py`, `cli.py`): Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) menutup `mitmdump` & Web UI saat CMD ditutup. Start tanpa flag CDP: `python -m frostbyte serve --port 8787 --mitm-port 8082 --launch-ide --kill-ide-on-exit` (flag `--auto-cdp-login`/`--cdp-refresh-minutes` sudah dihapus, commit `a97916c`).
- **MITM Prefix & Auto-Compact V2** (`mitm_summarizer.py`, `epoch_compactor.py`, `tail_condenser.py`, `mitm_pipeline.py`): `adaptive_thinking` OFF by default (`FROSTBYTE_MITM_ADAPTIVE_THINKING=0`) untuk mencegah cache miss; `max_output_tokens_cap=16384`, `thinking_budget_cap=4096`; Auto-Compact V2 (`DEFAULT_COMPACT_MIN_MESSAGES=96`, `DEFAULT_COMPACT_MIN_CHARS=360_000`); `PinnedSystemStore` & `ToolDescCache` menstabilkan `sys_hash` & `tools_hash`; dashboard `127.0.0.1:8787`.
- **ContextStore & MCP** (`context_store.py`, `sandbox.py`, `mcp_server.py`, `composite_tools.py`): SQLite FTS5 di `context.db`, output MCP di-cap, `detect_safe_mode()` meloloskan kredensial/PEM dan melarang caching saat `has_secrets=True`.

## Yang Sudah Dibuang / Dilarang Dihidupkan Lagi
- **Web relay dibuang sepenuhnya** pada commit `fc6a012` (logic, config, dashboard, test; -26.498 baris): provider relay, jalur sidecar/CDP, keepalive cookie, tool `fb_web_*`, subcommand `relay-doctor`/`relay-health`/`web-login`, tab dashboard Web Relay. **Jangan hidupkan lagi.** Alasan terbukti: mutu naik saat berhasil, tapi hanya menyelesaikan 3/10 tugas benchmark karena transport Gemini web tidak andal.
- Folder `gemini-web2api/` (binary/config/log) masih ada di project menunggu keputusan Bokir; **bukan bagian sistem** dan tidak boleh diandalkan.
- **Bridge Gemini web** (`D:\gemini-web-bridge-cli`, di luar project) dan **API eksternal OpenAI-compatible** hanya opt-in eksplisit (`FROSTBYTE_SYNTH_BACKEND=bridge|api`), terbukti tidak layak default: bridge 14/17 panggilan gagal `bridge_http_409` composer_dirty; API sintesis teruji B 15.70 vs A 20.75. Jangan panggil API bariska tanpa instruksi Bokir (peringatan rate-limit 1 dari 5 sudah diterima). Jangan pakai bridge saat Bokir memakai Gemini web bersamaan (kontaminasi sesi terbukti).

## Angka Terakhir (2026-12-20)
- Suite: **968 passed** (turun dari 1.145 karena test web relay dihapus, bukan regresi).
- Benchmark native agregat 20 tugas: kolaborasi B **18.88** vs model tunggal A **18.18** vs ablation C **19.08** (skala 25), biaya B sekitar **2.17x** A, valid 10/10 setiap run, sitasi final bersih.
- Kriteria "sempurna" **belum tercapai bersamaan**: B menang mayoritas, selisih B-A >= +2.0, biaya <= 2.0x, tanpa kekalahan telak. Akar tersisa: varians mutu model flash dan judge disagreement.
- Laporan: `reports/round10_no_relay_flash.md`, `reports/bench_native_final_report.md`, `reports/bench_native_v2_report.md`, `reports/bench_native_v3_report.md`, `reports/bench_native_perfect_report.md`, `reports/bench_bridge_v9_report.md`, `reports/bench_api_v10_report.md`, `reports/round11_remove_web_relay.md`.

## Catatan Operasional & Risiko
- Push dari sesi SSH gagal di Windows credential manager (`wincredman` butuh interaksi); Bokir push manual dengan `git push origin master`. Status push terakhir belum terkonfirmasi dari sesi SSH — cek `git status -sb` sebelum mengklaim sudah ter-push.
- Saat pembuangan web relay, `hook.py`, `smart_router.py`, `cache_report.py`, dan `condenser.py` sempat terdeteksi berubah di PC (kemungkinan engineer lain aktif) dan tertimpa sinkronisasi hasil kerja. Engineer terkait perlu mengecek ulang perubahan belum ter-commit di file-file itu.
- Path project mengandung spasi (`D:\National Seismic Instrument\AI\Super RTK`): quote path di setiap handoff; tool pihak ketiga/launcher/ekstensi browser dipasang di path tanpa spasi.
- Disiplin kerja: pisahkan task panjang dari sesi besar agar tidak memicu TTL cache drop ratusan ribu token setelah jeda idle manusia.
- **Compaction-on-Expiry** (`context_store.py:prune_expired_tool_outputs`, `mitm_pipeline.py`): aktif default (`FROSTBYTE_COMPACTION_ON_EXPIRY=1`, ambang `FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC=270`); cache hangat (<ambang) tidak memangkas history, idle >=ambang memangkas hanya `functionResponse` lama ke stub `ContextStore` yang bisa dibaca ulang. Analisis `usage.jsonl` (19.242 baris) membuktikan **TTL sliding** (hit 99,0% pada n=3.949 gap<240s, umur hingga 81m), namun `gemini-4-helium` drop 100% pada gap >=187s.

## Perintah Terverifikasi
- Test suite: `python -m pytest -q`
- Health check & hygiene: `python -m frostbyte.cli doctor`
- Sync plugin hook lokal: `python -m frostbyte.cli install-plugin --no-mcp`
- Jalankan server/proxy: `Start-FrostByte.bat` atau `python -m frostbyte serve --port 8787 --mitm-port 8082 --launch-ide --kill-ide-on-exit`

# AntigravityFrostByte (`frostbyte`) - Project Memory

Diperbarui: 2026-12-20. Status: aktif & teruji (`python -m pytest -q`, terakhir **998 passed**).

## Tujuan & Prinsip Inti
- Penerus `rtk` sebagai hook `PreToolUse` / `PreInvocation` / `PostInvocation` + MITM proxy + MCP server (`frostbyte mcp`) untuk menjaga context tetap tipis tanpa memangkas rules.
- **Tujuan Bokir**: hemat token dan mutu diskusi dikerjakan bersamaan, bukan salah satu. Ide di luar prompt dikembangkan lewat jalur ide terpisah (CIE), bukan scope creep diam-diam. Bokir tidak mau API berbayar sebagai jalur utama.
- **Autonomous Audit & Fix**: Saat audit/verifikasi menemukan bug nyata (non-destruktif), langsung perbaiki & verifikasi sebelum melapor.
- **Deploy Hook Wajib**: Setelah mengubah `src/frostbyte/`, jalankan `python -m frostbyte.cli install-plugin --no-mcp` agar hook `~/.gemini/config/plugins/frostbyte/` & `~/.gemini/config/hooks.json` ter-sync.

## Arsitektur Sekarang (native, tanpa web relay)
- **Executor**: model utama Antigravity pilihan pengguna.
- **Arsitektur default C (keputusan Bokir 2026-12-20)**: plan murni dari evidence penuh (repo_map compact 1.400 + slices, tanpa blind) lalu **verifier berevidence** `gemini-3-flash` native memeriksa klaim terhadap slice asli (`debate_engine.build_plan_prompt` / `build_verifier_prompt`, CONTRACT bersama, plan <=3.000 + evidence <=4.000 chars). Aktor flash bernama `challenger` di board lama, tetapi perannya verifier, bukan penyerang/proposer. **Blind/challenger penyerang/sintesis kolaborasi pensiun sebagai default**; hanya opt-in eksplisit `FROSTBYTE_ARCHITECTURE=collaboration` (atau `FROSTBYTE_COLLABORATION=1`), rollback adopsi lewat env yang sama.
- **Helper**: `gemini-3.5-flash-lite`, retriever/fact-checker saja, **bukan signatory** — objection-nya tetap memblokir, tapi ia tidak memberi sign-off.
- **Quality Mode selalu ON secara default** (`collab_blackboard.quality_mode()`). Opt-out hanya eksplisit: `FROSTBYTE_QUALITY_MODE=0` / `false` / `no` / `off`. Isinya: evidence pack besar, plan evidence-first + verifier berevidence (blind pre-analysis hanya di mode collaboration opt-in), jalur ide CIE maksimal 3 ide per explore run, gate sitasi deterministik (sitasi `file:line` dicek terhadap evidence/file nyata, sitasi palsu diperbaiki non-LLM), dan `frostbyte accept` wajib PASS sebelum commit.
- **Supervisor** (`Start-FrostByte.bat`, `supervisor.py`, `cli.py`): Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) menutup `mitmdump` & Web UI saat CMD ditutup. Start tanpa flag CDP: `python -m frostbyte serve --port 8787 --mitm-port 8082 --launch-ide --kill-ide-on-exit` (flag `--auto-cdp-login`/`--cdp-refresh-minutes` sudah dihapus, commit `a97916c`).
- **MITM Prefix & Auto-Compact V2** (`mitm_summarizer.py`, `epoch_compactor.py`, `tail_condenser.py`, `mitm_pipeline.py`): `adaptive_thinking` OFF by default (`FROSTBYTE_MITM_ADAPTIVE_THINKING=0`) untuk mencegah cache miss; `max_output_tokens_cap=16384`, `thinking_budget_cap=4096`; Auto-Compact V2 (`DEFAULT_COMPACT_MIN_MESSAGES=96`, `DEFAULT_COMPACT_MIN_CHARS=360_000`); `PinnedSystemStore` & `ToolDescCache` menstabilkan `sys_hash` & `tools_hash`; dashboard `127.0.0.1:8787`.
- **ContextStore & MCP** (`context_store.py`, `sandbox.py`, `mcp_server.py`, `composite_tools.py`): SQLite FTS5 di `context.db`, output MCP di-cap, `detect_safe_mode()` meloloskan kredensial/PEM dan melarang caching saat `has_secrets=True`.

## Yang Sudah Dibuang / Dilarang Dihidupkan Lagi
- **Web relay dibuang sepenuhnya** pada commit `fc6a012` (logic, config, dashboard, test; -26.498 baris): provider relay, jalur sidecar/CDP, keepalive cookie, tool `fb_web_*`, subcommand `relay-doctor`/`relay-health`/`web-login`, tab dashboard Web Relay. **Jangan hidupkan lagi.** Alasan terbukti: mutu naik saat berhasil, tapi hanya menyelesaikan 3/10 tugas benchmark karena transport Gemini web tidak andal.
- Folder `gemini-web2api/` (binary/config/log) masih ada di project menunggu keputusan Bokir; **bukan bagian sistem** dan tidak boleh diandalkan.
- **Bridge Gemini web** (`D:\gemini-web-bridge-cli`, di luar project) dan **API eksternal OpenAI-compatible** hanya opt-in eksplisit (`FROSTBYTE_SYNTH_BACKEND=bridge|api`), terbukti tidak layak default: bridge 14/17 panggilan gagal `bridge_http_409` composer_dirty; API sintesis teruji B 15.70 vs A 20.75. Jangan panggil API bariska tanpa instruksi Bokir (peringatan rate-limit 1 dari 5 sudah diterima). Jangan pakai bridge saat Bokir memakai Gemini web bersamaan (kontaminasi sesi terbukti).

## Angka Terakhir (2026-12-20)
- Suite: **998 passed**.
- Benchmark native: kolaborasi B kalah tiga run berturut-turut dari arm C (plan + verifier berevidence): v14 C **22.05** vs B **17.75**, v15 C **21.65** vs B **17.60**, v16 C **23.60** vs B **17.45** vs A **20.65** (C-A +2.95). v13 B menang hanya karena instruksi rubrik B-only yang tidak adil. Konfirmasi adopsi v17 (arm D = builder produksi): D **22.79** vs A **19.84** vs C **19.74** vs B **16.74**, wins D4/C2/B1/disagreement3, valid 10/10, sitasi D bersih.
- Biaya jujur: total prompt plan+verifier ~**2.08x** prompt A tunggal di benchmark (C lama 2.07x); angka ~1.08x adalah biaya **inkremental verifier saja** terhadap prompt plan. Di produksi plan adalah turn executor yang sudah berjalan, jadi tambahan nyata adalah panggilan verifier flash itu. Jangan klaim total 1.09x.
- Deadlock gate aktor pensiun diperbaiki (`5c8d9e1`, `fb416b5`): keadaan konsensus apa pun tidak memblokir tool; commit lolos bila accept terisi tanpa keberatan eksplisit; lock basi kedaluwarsa; Helper Finish Gate mati di Quality Mode. Sisa belum terbukti live: accept sesi tanpa plan (`plan_approved` kosong).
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

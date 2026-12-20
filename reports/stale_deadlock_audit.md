# Audit Stale State & Deadlock FrostByte (2026-12-20)

Prinsip: state basi tidak memblokir selamanya; konsensus apa pun tidak
memblokir tool; analisis baca-saja tidak diblokir; yang memblokir hanya
keselamatan deterministik yang masih berlaku (accept kosong/FAIL untuk
commit, keberatan eksplisit terbaru sesudah accept, perintah destruktif,
lock proses hidup). Arsitektur default = verifier (C); gate kolaborasi
hanya hidup pada opt-in FROSTBYTE_ARCHITECTURE=collaboration.

## Inventaris titik blokir

| State/gate | Ditulis oleh | Dibaca di | Kedaluwarsa / vonis |
|---|---|---|---|
| helper_signoff/reviewer_signoff | set_consensus_state, update_blackboard, edit guard | hook commit lock, compute_tri_consensus | DIperbaiki: timestamp sign-off; keberatan lebih tua dari accept PASS (atau legacy tanpa timestamp + accept PASS) lapsed via effective_signoffs; accept PASS membersihkan keberatan basi di board; helper objection advisory di arsitektur verifier |
| consensus / tri-consensus | set_consensus_state | post-invocation gate, commit lock | Konsensus tidak memblokir tool (fb416b5); post-invocation consensus force_continue hanya mode collaboration |
| plan_consensus / plan votes / contract signoffs | record_plan_vote, debate engine | write lock, plan gate instruction, accept plan_approved | Write lock + plan-gate instruction + accept plan check hanya mode collaboration; mode verifier tidak menunggu vote yang tidak ada |
| plan_open_objections | debate engine | active_open_objections, accept, write lock | Dissent window; legacy tanpa timestamp kini lapsed sesudah accept PASS atau board melewati grace |
| accepted_at / accept_report | cli accept | commit lock | Edit baru membersihkan accepted_at; accept FAIL mencabut PASS lama; accept PASS melapsedkan keberatan lama |
| pending_collab_job / pending_web_task | router/hook dispatch | write lock, board load | TTL 45 dtk; keduanya direkonsiliasi saat load_blackboard |
| debate_step_lease | debate engine | lease acquire | TTL lease, reclaimable sesudah expiry |
| task_active / last_route / diff approved | hook/board | post-invocation, terminal gate lama | Terminal gate dibuang (fb416b5); task_active dibersihkan post-invocation |
| circuit breaker no_diff | hook session guard | pre-tool | Hanya loop tool+argumen identik (2ad574a); streak sesi basi lapsed via FROSTBYTE_GUARD_SESSION_TTL (default 300 dtk) |
| discovery guard / read dedup | hook session guard | pre-tool | TTL read dedup 180 dtk; discovery streak lapsed bersama session guard TTL |
| repeat failing command | ledger | pre-tool run_command | TTL sesi + reset saat edit; hanya perintah identik gagal beruntun |
| destructive command | runner guard | pre-tool | Sengaja dibiarkan: keselamatan deterministik, escape via frostbyte bypass sesudah konfirmasi pengguna |
| escalation_flag | board | commit/write lock | Escape hatch yang membuka gate, bukan pengunci |
| session epoch / cache track / tail frozen | MITM pipeline | compaction/cache | Tidak memblokir tool; hanya memengaruhi konteks/cache |
| post_invocation retries | hook state file | anti-stall force_continue | Hanya membatasi force_continue, tidak memblokir tool; stale retry menekan bantuan, bukan mengunci aksi |
| _resolve_gate_sid board basi | board sesi lain | write lock sid fallback | Mode verifier: tidak resolve board kolaborasi sama sekali |

## Kelas deadlock hari ini dan regresinya

1. Consensus pending aktor pensiun (5c8d9e1) — tests/test_deadlock_fixes.py
2. Terminal gate consensus approved mengunci (fb416b5) — test lgtm records
3. Circuit breaker diff-only memblokir analisis (2ad574a) — test circuit
4. Stale helper_signoff=objected sesudah accept PASS — tests/test_stale_deadlock_audit.py

## Sengaja dibiarkan

- Perintah destruktif tetap ditolak tanpa konfirmasi/bypass.
- Commit tanpa accept PASS tetap ditolak bila ada kerja.
- Keberatan reviewer segar sesudah accept PASS tetap memblokir commit
  sampai diselesaikan atau accept diulang sesudah perbaikan.
- Gate kolaborasi penuh tetap hidup pada opt-in collaboration, dengan
  kedaluwarsa stale yang sama.

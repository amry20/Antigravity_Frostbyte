# Kontrak Arsitektur: Pre-Execution 3-Party Plan Consensus State Machine

Dokumen ini menetapkan **kontrak formal** untuk mekanisme **Pre-Execution 3-Party Plan Consensus State Machine** di **AntigravityFrostByte (`Super RTK`)**, lengkap dengan pemetaan implementasi kode aktual dan audit deviasi (*gap analysis*) terhadap kontrak.

---

## 1. Mandat & Prinsip Dasar

1. **Larangan Keputusan Sepihak (*No Unilateral Execution*):** Tidak satu pun pihak (`Helper`, `Senior Reviewer`, maupun `Executor`) boleh menyetujui rencana eksekusi secara sepihak atau langsung memodifikasi file sebelum **ketiga pihak** menyatakan `agree` pada revisi rencana yang sama.
2. **Single Source of Truth:** Seluruh status voting, putaran negosiasi, alasan penolakan, dan pengikatan hash rencana disimpan atomik di blackboard sesi (`src/frostbyte/collab_blackboard.py`) di bawah `file_flock` (`.json` + `.lock`).
3. **Hash-Bound Consensus:** Persetujuan terikat pada digest rencana (`plan_hash` / `approved_plan_hash`). Setiap perubahan isi rencana wajib membatalkan persetujuan lama (*stale approval invalidation*).
4. **Pemisahan Eksekusi:**
   - **Pre-Execution Plan Consensus** mengunci hak tulis file **sebelum** kode diubah.
   - **Post-Fix Diff Consensus** (Stage-2: `consensus`, `approved_diff_hash`, `executor_verified`, `reviewer_signoff`, `helper_signoff`) memvalidasi hasil perubahan **setelah** file diubah/dites.

---

## 2. Aktor & Mandat Peran

| Role ID | Agen / Runtime | Mandat di Fase Pre-Execution | Field Suara |
| :--- | :--- | :--- | :--- |
| `helper` | **Operations & Router** (`gemini-3.5-flash-lite` via `validate_plan_with_helper`) | Menguji kelayakan proposal terhadap `prompt_goal`, kelengkapan file target, dan langkah verifikasi; memberi suara `agree` atau `object` + alasan. | `helper_plan_vote` |
| `reviewer` | **Senior Reviewer** (Gemini Web Relay via `run_collab_job`) | Menyusun `FIX_PLAN` / proposal awal dan merevisi proposal bila Helper atau Executor mengajukan keberatan (`object`). | `reviewer_plan_vote` |
| `executor` | **Lead Engineer / Main IDE** (via `hook.py` & `python -m frostbyte.cli plan-vote`) | Memverifikasi kelayakan teknis & risiko regresi di repo lokal; memberi suara `agree` untuk membuka write-lock atau `object` untuk memicu re-negotiation. | `executor_plan_vote` |

Nilai valid per suara: `"pending"` | `"agree"` | `"object"` (atau `"rejected"` yang diperlakukan setara penolakan pada `compute_plan_consensus`).

---

## 3. Skema State Blackboard

Sumber skema: `src/frostbyte/collab_blackboard.py:107-115` (`_empty_board`).

| Field | Tipe | Default | Semantik Kontrak |
| :--- | :--- | :--- | :--- |
| `plan_consensus` | `str` | `"none"` | Status agregat state machine: `"none"`, `"negotiating"`, `"approved"`, atau `"rejected"`. |
| `helper_plan_vote` | `str` | `"pending"` | Suara Role 1 (`Helper`). |
| `reviewer_plan_vote` | `str` | `"pending"` | Suara Role 2 (`Senior Reviewer`). |
| `executor_plan_vote` | `str` | `"pending"` | Suara Role 3 (`Executor`). |
| `plan_negotiation_round` | `int` | `0` | Penghitung putaran negosiasi rencana (`>= 0`). |
| `plan_hash` | `str` | `""` | Digest 16-hex SHA-256 atas teks rencana ternormalisasi whitespace (`compute_plan_hash`). |
| `approved_plan_hash` | `str` | `""` | Hash rencana yang tercatat saat ketiga pihak bersamaan berstatus `"agree"`. |
| `plan_objection_note` | `str` | `""` | Catatan keberatan terbaru (maks. 400 karakter). |

---

## 4. State Machine & Invariant Transisi

### 4.1 Diagram State

```text
   [goal baru / reset_plan_consensus]
                   |
                   v
                (none)  <-- semua vote = pending
                   |
     [>=1 pihak agree, belum semua agree, tidak ada object/rejected]
                   v
             (negotiating) <------------------------+
              |         ^                           |
  [ada vote   |         | [revisi plan_hash baru    | [ada vote
   object/    |         |  atau semua vote di-reset |  agree baru
   rejected]  |         |  lalu ada agree baru]     |  tanpa object]
              v         |                           |
            (rejected) -+                           |
              |                                     |
              | [revisi selesai + semua 3 vote = agree + plan_hash cocok]
              v                                     |
            (approved) -----------------------------+
                       [plan_hash berubah pada record_plan_vote]
```

### 4.2 Fungsi Evaluasi Deterministik (`src/frostbyte/collab_blackboard.py:252-293`)

1. **Normalisasi Hash (`compute_plan_hash`, baris 252-259):**
   - Whitespace diruntuhkan (`" ".join(plan_text.split())`); string kosong menghasilkan `""`; selain itu `sha256[:16]`.
2. **Komputasi Konsensus (`compute_plan_consensus`, baris 262-281):**
   - Jika salah satu dari `(helper_plan_vote, reviewer_plan_vote, executor_plan_vote)` bernilai `"object"` atau `"rejected"` -> `"rejected"`.
   - Jika ketiganya `"agree"`:
     - Bila `plan_hash` dan `approved_plan_hash` keduanya non-kosong dan **berbeda** -> `"negotiating"` (stale approval tidak sah).
     - Selain itu -> `"approved"`.
   - Jika minimal satu pihak `"agree"` (dan tidak ada penolakan) -> `"negotiating"`.
   - Selain itu -> `"none"`.
3. **Pemeriksaan Kelayakan Eksekusi (`is_plan_approved`, baris 284-292):**
   - Mengembalikan `True` hanya bila `compute_plan_consensus(board) == "approved"` **dan** (jika argumen `plan_hash` diberikan serta `approved_plan_hash` terisi) `approved_plan_hash == plan_hash`.

### 4.3 Mutasi Atomik (`record_plan_vote` & `reset_plan_consensus`)

1. **`record_plan_vote(session_key, ...)` (`collab_blackboard.py:320-365`):**
   - Berjalan di dalam `file_flock(lpath)`.
   - **Invariant Auto-Invalidasi Hash (baris 337-345):** Jika `plan_hash` baru diberikan dan `new_h != old_h` (keduanya non-kosong), ketiga suara (`helper_plan_vote`, `reviewer_plan_vote`, `executor_plan_vote`) dan `approved_plan_hash` wajib di-reset menjadi `"pending"` / `""` sebelum suara baru dari panggilan ini diterapkan.
   - **Invariant Penguncian Approval (baris 356-361):** `approved_plan_hash` hanya diisi dari `plan_hash` jika dan hanya jika ketiga suara sama dengan `"agree"`.
   - `plan_consensus` selalu dihitung ulang melalui `compute_plan_consensus(b)`.
2. **`reset_plan_consensus(session_key, ...)` (`collab_blackboard.py:295-317`):**
   - Mereset `plan_consensus="none"`, ketiga vote `"pending"`, `plan_negotiation_round=0`, `approved_plan_hash=""`, dan `plan_objection_note=""`.

---

## 5. Kontrak Integrasi End-to-End (Implementasi Saat Ini)

| Tahap | Komponen & Lokasi Kode | Kontrak Perilaku |
| :--- | :--- | :--- |
| **1. Penyusunan & Tantangan Rencana (`Reviewer <-> Helper`)** | `src/frostbyte/smart_router.py:2633-2698`, `3250-3288` (`run_collab_job`, `validate_plan_with_helper`) | Ketika Web Relay menyelesaikan task ber-`purpose` `"plan"`, `"qa"`, atau `"hybrid_pack"` (dengan `FIX_PLAN:` atau panjang `>= 240` char, dan bukan `NEEDS_CONTEXT:`), `Helper` menilai proposal. Jika Helper `"object"` dan `hops_used < max_hops`, sistem mencatat `reviewer_vote="agree"`, `helper_vote="object"`, lalu mengirim `[Helper Pre-Execution Objection \| Round N]` ke Web Relay untuk revisi dan menguji ulang via `validate_plan_with_helper`. Hasil akhir dicatat dengan `executor_vote="pending"`. |
| **2. Penyimpanan Rencana untuk Handoff** | `src/frostbyte/smart_router.py:2820-2832` (`set_last_audit_plan`) | Jika balasan Web Relay bukan `LGTM`, bukan `mid_task_check` OK, dan bukan keluhan truncation, rencana disimpan ke `last_audit_plan` dengan `ttl_sec=600.0`. |
| **3. Handoff ke Executor** | `src/frostbyte/hook.py:2605-2632` (`handle_pre_invocation`, `route == "tools"`) | `pop_last_audit_plan(rid)` menyuntikkan pesan `[FrostByte Mini-Team Handoff \| Executor Turn]` yang memerintahkan Executor memverifikasi kelayakan lalu menjalankan `python -m frostbyte.cli plan-vote --sid <rid> --vote agree` sebelum menulis patch. |
| **4. Write-Lock Gate (`PreToolUse`)** | `src/frostbyte/hook.py:487-540` (`_check_collab_write_lock`), dipanggil di `hook.py:1566` (`fb_apply_edits` non-`dry_run`) dan `hook.py:1781` (`_WRITE_TOOL_NAMES`) | Memblokir alat mutasi file (`decision="deny"`) bila gate pre-execution belum terlewati atau task Web Relay peninjau masih berjalan (`status="running"`). |
| **5. CLI Vote & Executor Objection** | `src/frostbyte/cli.py:128-134`, `533-589` (`plan-vote`) | Menerima `--sid`, `--vote {agree,object}`, `--role {executor,helper,reviewer}`, `--reason`, `--plan-hash`. Jika `--role executor --vote object` (di luar pytest), CLI memicu job Web Relay revisi untuk putaran berikutnya. |
| **6. Test Kontrak** | `tests/test_smart_collab.py:4576-4633` (`test_pre_execution_three_party_plan_consensus_gate`) | Memverifikasi transisi `none -> rejected -> negotiating -> approved`, pemblokiran `_check_collab_write_lock`, `plan-vote --vote agree`, invalidasi ketika `plan_hash` berubah (`h1 -> h2`), dan `plan-vote --vote object --reason ...`. |

---

## 6. Audit Celah Arsitektur (Gap Analysis Terhadap Kode Aktual)

Pemeriksaan langsung pada `src/frostbyte/` menunjukkan bahwa meskipun unit test state dasar lulus, **implementasi runtime saat ini masih memiliki 5 celah nyata** yang dapat melemahkan jaminan kontrak 3-pihak:

1. **Celah Bypass Write-Lock Ketika Status `rejected` (`src/frostbyte/hook.py:499-511`) [Kritis]**
   - **Kode Aktual:**
     ```python
     if (
         str(board.get("plan_consensus") or "none") in ("negotiating", "rejected")
         and int(board.get("plan_negotiation_round") or 0) >= 1
         and str(board.get("executor_plan_vote") or "pending") != "agree"
     ):
     ```
   - **Dampak:** Jika `helper_plan_vote == "object"` (sehingga `plan_consensus == "rejected"`), lalu Executor memaksa menjalankan `plan-vote --sid <sid> --vote agree`, maka `executor_plan_vote` menjadi `"agree"` sementara `plan_consensus` tetap `"rejected"`. Karena kondisi ke-3 (`executor_plan_vote != "agree"`) menjadi `False`, **write-lock terbuka meskipun Helper/Reviewer masih menolak**.
   - **Syarat Kontrak Seharusnya:** Jika `plan_negotiation_round >= 1` atau `plan_consensus != "none"`, mutasi hanya diizinkan bila `collab_blackboard.is_plan_approved(board)` bernilai `True` (ketiga pihak wajib `"agree"` dan hash cocok).

2. **Reset Paksa `goal_now != prev_goal` Menghapus Vote Sebelum Handoff (`src/frostbyte/hook.py:2498-2516` vs `2605-2632`) [Kritis]**
   - **Kode Aktual:** Pada `handle_pre_invocation`, setiap kali string `goal_now != prev_goal`, `hook.py:2504-2511` langsung mereset `plan_consensus="none"`, `helper_plan_vote="pending"`, `reviewer_plan_vote="pending"`, `plan_negotiation_round=0`, dan `plan_hash=""` ke blackboard **sebelum** baris `2605` memanggil `pop_last_audit_plan(rid)`.
   - **Dampak:** Pada Turn 1 (`web_relay`), Reviewer & Helper sudah mencatat vote dan menyimpan `last_audit_plan`. Pada Turn 2 ketika user mengetik perintah lanjutan seperti `"terapkan"` (`route="tools"`), `goal_now != prev_goal` menghapus vote Helper & Reviewer menjadi `"pending"` dan `plan_consensus="none"`, padahal pesan di `hook.py:2627` memberitahu Executor bahwa *"Helper & Reviewer have voted"*. Akibatnya write-lock di `hook.py:499-503` tidak aktif pada turn eksekusi tersebut.
   - **Syarat Kontrak Seharusnya:** Follow-up prompt untuk tugas yang sama (`is_followup_msg` / `primary_goal_now == prev_primary`) atau transisi yang membawa `last_audit_plan` aktif tidak boleh mereset `plan_consensus` & vote pra-eksekusi.

3. **Jendela Tanpa Lock Saat `plan_prespin` Asinkron (`src/frostbyte/hook.py:499-520`, `2634-2658`) [Sedang]**
   - **Kode Aktual:** Saat `route == "tools"` memicu `plan_prespin` di latar belakang, `last_route` bernilai `"tools"`, `plan_consensus` masih `"none"`, dan `plan_negotiation_round == 0`.
   - **Dampak:** `_check_collab_write_lock` tidak memblokir `pending_web_task` (karena baris `514` mensyaratkan `last_route in ("web_relay", "hybrid_pack")`), dan tidak memblokir `plan_consensus` (karena baris `500-501` hanya memblokir `negotiating`/`rejected` dengan `round >= 1`). Executor bisa menulis file sebelum proposal `prespin` selesai disusun/divoting.
   - **Syarat Kontrak Seharusnya:** Tugas `tools` yang memiliki `plan_prespin` atau `pending_web_task(purpose="plan", status="running")` harus menahan write-lock hingga `plan_consensus == "approved"` atau prespin gagal/escalation aktif.

4. **Negosiasi `Helper <-> Reviewer` Terbatas 1 Putaran & `reviewer_vote` Hardcoded (`src/frostbyte/smart_router.py:2648-2698`) [Sedang]**
   - **Kode Aktual:** Keberatan Helper hanya diproses satu kali menggunakan `if h_vote == "object"` (bukan loop hingga `max_hops`), dan setelah revisi tunggal selesai (atau bahkan jika `validate_plan_with_helper` timeout -> `"pending"`, atau tetap `"object"`), baris `2690-2698` langsung memanggil `record_plan_vote(..., reviewer_vote="agree", helper_vote=h_vote, executor_vote="pending")`. Selain itu `reviewer_vote="agree"` ditetapkan otomatis tanpa memeriksa apakah respons Web Relay benar-benar memuat rencana atau gagal/kosong saat revisi.
   - **Syarat Kontrak Seharusnya:** Putaran revisi `Helper <-> Reviewer` berjalan iteratif hingga `h_vote == "agree"` atau `hops_used >= max_hops`; dan jika `h_vote` tetap `"object"` / `"pending"`, status tidak boleh dianggap siap disetujui hanya oleh Executor.

5. **Thread Daemon pada Re-Negotiation CLI (`src/frostbyte/cli.py:554-573` & `smart_router.py:3159-3163`) [Kritis]**
   - **Kode Aktual:** Saat Executor menjalankan `python -m frostbyte.cli plan-vote --sid <sid> --vote object --reason ...`, `cli.py:554` memanggil `smart_router.trigger_collab_job_thread(...)` yang membuat `threading.Thread(..., daemon=True)`, lalu `cli.py:589` langsung mengembalikan `0` dan mengakhiri proses Python CLI.
   - **Dampak:** Karena proses CLI segera berakhir dan thread bersifat daemon, pekerjaan revisi Web Relay akan terputus (*killed on interpreter exit*) sebelum selesai bernegosiasi dengan Helper.
   - **Syarat Kontrak Seharusnya:** Pemicu re-negotiation dari CLI harus didispatch ke Dashboard Server (`/api/collab/...`) atau dijalankan via detached subprocess (`smart_router.trigger_collab_job_async(..., allow_subprocess=True)`).

---

## 7. Pembaruan Implementasi (Multi-Round Debate & Cross-Critique)

Seluruh 5 celah historis pada bagian 6 sudah ditutup pada implementasi aktual (`hook.py`, `smart_router.py`, `cli.py`, `collab_blackboard.py`) dan dilengkapi mekanisme diskusi interaktif 3-pihak:

1. **Riwayat Debat Persisten (`plan_debate_log`):** `collab_blackboard.py` menyimpan jejak putaran suara/sanggahan (`round`, `role`, `vote`, `note`, `plan_hash`, `ts`) maksimal 12 entri via `record_plan_vote()` dan menampilkannya lewat `format_plan_debate_log()` ke `validate_plan_with_helper()`, revisi Web Relay (`run_collab_job` & `cli.py plan-vote`), serta `[FrostByte Mini-Team Handoff]`.
2. **Pengetatan `helper_direct`:** `smart_router.classify_prompt_hybrid()` memperluas `_ALL_THREE_TEAM_RE` (`3 engineer`, `3-party`, `tektokan`, `diskusi tim`, `roundtable`) dan melarang `helper_direct` memotong pertanyaan diskusi 3-pihak, audit arsitektur, atau prompt yang merujuk file/dokumen repo.
3. **Cross-Critique pada `tri_role_qa`:** `hook.py` kini mengizinkan dan mengarahkan Executor memverifikasi klaim Helper/Reviewer terhadap kode/test lokal serta melakukan 1–2 putaran sanggahan balik ke `fb-web-relay` bila ada celah atau ketidaksepakatan sebelum merangkum `[4. Konsensus Diskusi 3-Engineer]`.

---

## 7. Invariant Uji Kontrak (Definition of Done)

Sebelum arsitektur ini dinyatakan *hardened* sepenuhnya, seluruh kondisi berikut wajib teruji otomatis di `tests/test_smart_collab.py`:

1. **No Override When Rejected:** `plan-vote --role executor --vote agree` saat `helper_plan_vote == "object"` **harus tetap mengunci** `_check_collab_write_lock(sid)` (`decision == "deny"`).
2. **Handoff Vote Preservation:** Turn follow-up (`"terapkan"` / `route == "tools"`) yang mem-pop `last_audit_plan` **tidak boleh mereset** `helper_plan_vote` / `reviewer_plan_vote` / `plan_hash` yang baru dihasilkan pada turn sebelumnya.
3. **Prespin Write-Lock:** Saat `pending_web_task` aktif dengan `purpose == "plan"`, write tool ditahan sampai konsensus selesai atau task gagal/timeout.
4. **Detached Re-Negotiation:** `cli.py plan-vote --role executor --vote object` mendelegasikan revisi melalui proses persisten / subprocess detached (`allow_subprocess=True`), bukan daemon thread di proses CLI yang langsung exit.
5. **Hash Mismatch Rejection:** Perubahan `plan_hash` secara otomatis mereset seluruh vote menjadi `"pending"`, mengosongkan `approved_plan_hash`, dan menolak eksekusi sampai ketiga pihak menyetujui hash baru.

# Round 5 — Quality Mode (FROSTBYTE_QUALITY_MODE=1)

Opt-in profile. Lean remains the default; QM only changes behaviour when the env var is set.

## Yang berubah saat QM aktif

| Area | Lean | Quality Mode |
|---|---|---|
| Tier relay untuk kerja penalaran | bisa `fast/low` (plan/hybrid) | minimum `pro/medium`; `thinking/high` bila ada hint; `post_fix_review` tidak lagi fast hanya karena diff-nya file test |
| Evidence pack debate | 24.000 char / 6 slice / 3 hop / 900s | **96.000 char / 16 slice / 8 hop / 1.800s** |
| Slice baru di delta prompt | 600 char | **2.000 char** |
| Turn format | JSON saja, `reasoning<=2`, `evidence<=3` | `analysis` bebas (>=200 kata) **sebelum** verdict, `reasoning<=5`, `evidence<=8` |
| Helper (flash-lite) | boleh accept/resolve, ikut sign-off | **retrieval-only**: tidak menandatangani, tidak menahan gate; objection-nya tetap memblokir lewat `active_open_objections()` |
| Confidence gate | helper ikut dinilai | helper di-waive (bukan voter) |

## Implementasi

- `collab_blackboard.quality_mode()`, `_votes_all_agree()` (QM-aware), `normalize_debate_turn` menerima `analysis`, `validate_debate_turn` mewajibkan `quality_analysis_missing` bila <120 char pada propose/revise/counter/reject.
- `compute_plan_consensus` / `compute_debate_convergence` / quality gate: helper bukan signatory saat QM.
- `debate_engine.debate_config_from_env()`: default QM membesar; `_build_delta_prompt` / `_build_full_debate_prompt` meminta `analysis` dan memberi ruang reasoning lebih besar.
- `smart_router.pick_smart_web_model()`: floor `pro` untuk `plan`/`hybrid_pack`/`post_fix_review` saat QM; `qa`/`mid_task_check` tetap `fast/low`.

## Verifikasi

- `python -m pytest -q` → **1.106 passed** (8 test baru di `tests/test_quality_mode.py`).
- Probe: dengan QM, plan+test → `pro/medium`, config `(96000,16,8)`, helper `object` tidak menahan approval, delta prompt memuat `analysis` + `reasoning<=5`.

## Belum (ronde berikut)

- Blind independent round (tiap aktor menjawab sebelum melihat blackboard).
- Verifier eksternal (repro/test) sebagai penentu akhir, bukan confidence.
- Benchmark 10 tugas vs single model kuat — tanpa ini klaim "mendekati tier atas" belum terbukti.
- Biaya QM (token/latency/quota) belum diukur; 96k char dan pro/thinking bisa memakan slot relay lebih banyak.
# Memory — FrostByte / Super RTK

Aturan main proyek (wajib dipatuhi Executor, Reviewer, dan User) ada di file yang diimpor di bawah ini. Baca dan patuhi seluruhnya sebelum bertindak — termasuk aturan test, aturan PASS/HOLD, aturan sesi real dengan Gemini 4 Helium, dan larangan mengakali uji.
@./Rules.md
@[Rules](Rules.md)

## Ringkasan cepat
## Ringkasan cepat
- Review di `Reviewer Chat.md`: baca tail sebelum menulis, jangan hapus entri pihak lain.
- **Executor wajib selalu membaca `Head-shot Feedback.md`** sebelum memulai/melanjutkan perbaikan atau loop real test Head-Shot.
- Klaim tanpa bukti = belum terjadi; PASS/hijau **hanya lewat real test sesi IDE nyata** (bukti peringkat 1). Suite test deterministik, stub, mock, replay hanya guard regresi — tidak pernah menjadi dasar PASS/hijau.
- **Head-Shot wajib punya gate kepatuhan pintar (`Rules.md §5.1`):** injeksi systemMessage saja tidak cukup (~50% kepatuhan); gate PreToolUse stateful+fail-open wajib ada, dan false-block dihitung FAIL.
- Jangan commit/push kecuali diminta user; jangan hapus Prompt Polish/`prompt_improve.py`, `tactical_briefing.py`, BYOM selector.

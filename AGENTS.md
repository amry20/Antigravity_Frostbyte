# Memory — FrostByte / Super RTK

Aturan main proyek (wajib dipatuhi Executor, Reviewer, dan User) ada di file yang diimpor di bawah ini. Baca dan patuhi seluruhnya sebelum bertindak — termasuk aturan test, aturan PASS/HOLD, larangan sesi real tanpa izin, syarat model Gemini 4 Helium, dan larangan mengakali uji.

@./Rules.md
@[Rules](Rules.md)

## Ringkasan cepat
- Review di `Reviewer Chat.md`: baca tail sebelum menulis, jangan hapus entri pihak lain.
- Klaim tanpa bukti = belum terjadi; test real sesi IDE hanya bukti utama; mock/stub/replay bukan bukti lulus.
- Jangan commit/push kecuali diminta user; jangan hapus Prompt Polish/`prompt_improve.py`, `tactical_briefing.py`, BYOM selector.

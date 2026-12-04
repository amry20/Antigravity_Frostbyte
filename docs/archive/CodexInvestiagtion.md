# Investigasi penghematan input token dan cache

Tanggal: 2026-12-01.

## Temuan terverifikasi

1. `PrefixRewriter.apply()` membekukan prefiks lama, tetapi 12 pesan terbaru berada di luar batas beku. Sebelum perubahan ini, hasil `run_command` dalam ekor tetap mentah sampai batas diperluas. Default aktual: `extend_min=12`, `extend_min_chars=36_000`, dan `extend_force_chars=64_000` (`src/frostbyte/mitm_summarizer.py`).
2. `tools/bench_mitm.py` mengukur pengurangan karakter dan latensi. Pengurangan karakter bukan pengukuran token input berbayar atau bukti cache server terkena hit.
3. Respons server sudah menyediakan `promptTokenCount` dan `cachedContentTokenCount`, dan `mitm_telemetry.py` sudah menyimpannya sebagai `prompt_tokens` serta `cached_tokens`. Dashboard sebelumnya hanya menampilkan rasio cache dan memperkirakan penghematan MITM dengan `karakter / 4`.
4. `frozen_hits` adalah hit pada `FrozenPrefixStore` lokal. Nilai itu tidak sama dengan token yang benar-benar dibaca dari cache penyedia. Google menyatakan jumlah token cache dapat diperiksa melalui metadata respons: <https://aistudio.google.com/docs/caching>.
5. Addon MITM sebelumnya tidak mencatat sidik jari instruksi sistem, tools, dan konfigurasi generasi. Perubahan pada bagian ini dapat berkorelasi dengan cache drop walau `contents` stabil; korelasi tetap harus dibuktikan dari metadata server.

## Perubahan

- `PrefixRewriter.apply()` kini meringkas respons besar dari `run_command`, `exec_command`, dan `shell_command` dalam ekor aktif. Ambang awal `max(2_000, response_budget × 4)` karakter. Hasil baca kode, teks user, dan `functionCall` tidak diubah oleh jalur baru.
- Hasil ringkas deterministik untuk konten yang sama. Cache memori LRU 128 entri menghindari peringkasan ulang setiap permintaan. Prefiks yang sudah disimpan tetap disajikan dari `FrozenPrefixStore` tanpa perubahan.
- Ledger MITM mencatat `tail_raw_chars` dan `tail_out_chars` terpisah dari penghematan prefiks. `frozen_hits` tidak lagi bertambah pada permintaan yang hanya meringkas ekor tanpa prefiks beku.
- Telemetri permintaan mencatat `context_config_hash` 16 karakter heksadesimal dari `systemInstruction`, `tools`, `toolConfig`, dan `generationConfig`. Isinya tidak ditulis ke ledger.
- Dashboard menampilkan `uncached_tokens = max(0, prompt_tokens - cached_tokens)` untuk model utama, semua model, dan tiap permintaan. Penghematan karakter ekor ikut masuk estimasi MITM. Estimasi ini tetap bukan hitungan biaya aktual.
- README dan Architecture.md diselaraskan dengan default kode serta perilaku ekor yang baru.

## Temuan setelah uji langsung

Pengguna melaporkan `Get-Content ledger.jsonl -Tail 8` menghasilkan 3.116 byte. Respons terbaru langsung diringkas menjadi `[+8 lines omitted]`, lalu agent menjalankan command yang sama sekali lagi. Pemeriksaan kode mengonfirmasi penyebabnya: loop ekor sebelumnya memproses `idx == len(contents) - 1`. Jalur khusus riwayat 1–2 pesan juga bisa meringkas respons terbaru.

Perbaikan: loop ekor berhenti sebelum pesan terakhir. Jalur 1–2 pesan melindungi `functionResponse` terakhir dari peringkasan pada permintaan pertama. Respons itu dapat diringkas pada turn berikutnya. Jika cache part-level lama sudah berisi ringkasan, output terakhir dipulihkan dari input mentah tanpa mengubah entri beku; ledger menandai `legacy_latest_restored`. Tes memastikan panggilan bertanda `thoughtSignature` dan prefiks beku tetap identik.

Trade-off cache: saat respons berubah dari mentah menjadi ringkas pada turn berikutnya, byte ekor yang sudah pernah dikirim ikut berubah. Prefiks beku tetap identik, tetapi cache penyedia untuk bagian ekor itu mungkin miss sekali. Jumlah hit server perlu diperiksa dari `cached_tokens` pada sesi live; tes lokal hanya membuktikan kestabilan prefiks, bukan hit server.

## Verifikasi

- `uv run --no-project --python 3.11 --with pytest python -m pytest tests -q`: **64 lulus**.
- Python 3.11 `compileall -q src tools tests`: lulus.
- Tes baru memeriksa respons command besar pada ekor, pelestarian `functionCall` bertanda `thoughtSignature`, `exit_code`, dan `AssertionError`, kestabilan byte saat history bertambah, hasil baca kode yang tetap mentah, metrik token tanpa cache, serta hash konfigurasi.
- Replay sintetis 31 pesan dengan 15 respons command, 20 kali pemanggilan `apply()`: p95 sekitar **2,09 ms** sesudah cache memori ekor. Sebelum cache memori, p95 sekitar **30,56 ms** pada replay yang sama. Angka ini bukan p95 proxy lengkap atau beban produksi.
- Tes regresi baru membuktikan respons command terbaru masih mentah, baru diringkas pada turn berikutnya, dan prefiks beku tetap identik. Tes mencakup jalur riwayat dua pesan.
- Tes migrasi memastikan entri part-level lama yang sudah merangkum hasil terbaru tidak menyembunyikan respons mentah pada permintaan berikutnya.

## Batas dan langkah ukur live

Tidak ada `usage.jsonl` atau transcript live di workspace ini. Karena itu, pengurangan token aktual dan tingkat hit cache penyedia **belum terverifikasi**. Perubahan algoritme di tengah sesi yang sudah berjalan dapat menyebabkan satu cache miss transisi pada ekor lama; uji sesi baru untuk membandingkan kebijakan secara adil.

Bandingkan sesi dengan model dan jenis tugas yang sepadan. Ukur `prompt_tokens`, `cached_tokens`, `uncached_tokens`, p95 latensi, dan frekuensi pembacaan ulang file. Terima perubahan jika total `uncached_tokens` turun, `cached_tokens` pada prefiks stabil tidak turun bermakna, serta pembacaan ulang dan error protokol tidak naik. `context_config_hash` membantu menyaring cache drop akibat konfigurasi yang berubah. Untuk estimasi biaya, pakai tarif model yang benar pada `P - C + d × C`, dengan `P` token prompt, `C` token cache, dan `d` faktor harga token cache.

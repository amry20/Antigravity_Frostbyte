Implementasi pelacakan kuota Antigravity terpusat di [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py) dan dipanggil dari alur MITM di [mitm_pipeline.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py) serta dikonsumsi oleh dashboard di [dashboard.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/dashboard.py).

---

### 1. Normalisasi Nilai Sisa Kuota
Normalisasi dilakukan pada level ekstraksi fraksi, konversi ke persentase, dan sanitasi state persisten:

- **Ekstraksi fraksi (`_extract_remaining_fraction`, [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L191-L213)):**
  - Membaca kandidat nilai berurutan dari:
    1. `obj["remainingFraction"]`
    2. `obj["remaining"]` (jika `dict`: `remainingFraction` lalu `value`; jika `int`/`float`: langsung nilainya)
    3. `obj["quotaInfo"]["remainingFraction"]`
  - Mengabaikan nilai `bool`.
  - Untuk nilai numerik (`int`/`float`) pertama yang valid:
    - Jika `0.0 <= frac <= 1.0`, dipakai langsung sebagai fraksi.
    - Jika `1.0 < frac <= 100.0`, dianggap bernilai persen dan dibagi `100.0` (`frac / 100.0`).
    - Nilai di luar `[0.0, 100.0]` diabaikan.
- **Konversi ke persentase (`_normalize_bucket` [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L241-L282) & `extract_antigravity_quota` [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L379-L385)):**
  - Jika `frac is None` dan `reset_at` juga kosong, bucket/model dilewati.
  - Jika `frac` tersedia:
    - `remaining_pct = round(max(0.0, min(100.0, frac * 100.0)), 1)` (di-clamp `[0.0, 100.0]`, 1 angka desimal).
    - `used_pct = round(100.0 - remaining_pct, 1)`.
- **Sanitasi saat memuat state (`_sanitize_quota_state` [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L112-L120) & `_to_float_or_none` [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L721-L727)):**
  - Nilai `remaining_pct` / `used_pct` divalidasi non-`bool`, `math.isfinite`, dibulatkan 1 desimal, dan hanya diterima bila berada di rentang `0.0 <= fval <= 100.0`.

---

### 2. Klasifikasi Jendela Reset 5-Jam vs Mingguan & Prioritas Sinyal
Ditangani oleh `_classify_quota_window` ([quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L216-L238)) dengan dua pola regex ([quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L25-L26)):
- `_QUOTA_5H_RE`: `(?i)(?:\b5\s*h(?:our)?s?\b|five[-_\s]?hour|short[-_\s]?term|\bsession\b)`
- `_QUOTA_1W_RE`: `(?i)(?:\b1\s*w(?:eek)?\b|\b7\s*d(?:ay)?s?\b|weekly|long[-_\s]?term)`

**Urutan prioritas sinyal:**
1. **Identitas teks (otoritatif, dicek sebelum waktu reset):**
   - Mengecek secara berurutan `bucket_id`, lalu `label`, lalu `description`.
   - Pada setiap teks, **`_QUOTA_1W_RE` dicek lebih dulu daripada `_QUOTA_5H_RE`** ([quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L226-L230)). Ini mencegah deskripsi mingguan yang memuat sisa waktu seperti `"weekly limit ... refresh in 4 days, 5 hours"` salah terklasifikasi sebagai `5h`, sekaligus mencegah bucket mingguan yang hampir habis waktunya (`< 6,5` jam tersisa) tertukar menjadi `5h`.
2. **Selisih waktu `reset_at` terhadap `now_dt` (fallback):**
   - Hanya dipakai jika tidak ada teks yang cocok dengan regex.
   - `reset_at` diparsing ke UTC via `_parse_rfc3339` ([quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L176-L188)), lalu dihitung `delta_hours = (reset_dt - now_dt).total_seconds() / 3600.0`:
     - `0.0 < delta_hours <= 6.5` → `"5h"`
     - `6.5 < delta_hours <= 192.0` (8 hari) → `"1w"`
3. **Fallback akhir:** jika tidak ada yang cocok, mengembalikan `"other"`.

Saat `merge_quota_state` berjalan, seluruh bucket dan model direklasifikasi ulang pada `now_dt` (kecuali bucket dengan `window_locked` truthy); jika hasil reklasifikasi `"other"` tetapi bucket/model sudah punya `window` sebelumnya, nilai lama dipertahankan ([quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L506-L540)).

---

### 3. Penggabungan Tangkapan Endpoint ke State Persisten
Alurnya adalah `extract_antigravity_quota` → `merge_quota_state` → `save_quota_state` (dipicu dari `MitmPipeline.process_response` di [mitm_pipeline.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py#L4749-L4755) maupun `refresh_antigravity_quota` di [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L700-L708)):

1. **Ekstraksi per jenis endpoint (`extract_antigravity_quota`, [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L314-L430)):**
   - Membuka `payload["response"]` jika berupa `dict`.
   - `retrieveUserQuotaSummary` (atau payload berfield `groups`/`buckets`) → dinormalisasi via `_normalize_bucket` ke `result["groups"]`.
   - `fetchAvailableModels` (atau payload berfield `models`) → memfilter model aktif yang punya `quotaInfo` dan mengurutkannya berdasarkan `(remaining_pct asc, display_name)` ke `result["models"]`.
   - `loadCodeAssist` (atau `paidTier`/`currentTier`/`cloudaicompanionProject`/`availableCredits`) → mengekstrak info tier dan kredit via `_extract_credits_list` ([quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L285-L311)) ke `result["tier"]`.

2. **Merge parsial & komputasi meter (`merge_quota_state`, [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L467-L571)):**
   - Memuat/menyanitasi state lama dengan `_sanitize_quota_state(existing)`.
   - Memperbarui `updated_at` dan daftar `sources_seen` (unik, dipindah ke belakang, maksimal 8 entri terakhir).
   - **Merge parsial per blok:** `tier` di-merge per key hanya jika nilainya bukan `""`, `None`, atau `[]`; `groups` dan `models` masing-masing hanya menimpa bagiannya sendiri (dengan timestamp `groups_updated_at` / `models_updated_at`) sehingga tangkapan dari satu endpoint tidak menghapus data endpoint lain.
   - **Isolasi pool Gemini (`is_gemini`):** jika terdapat bucket/model dengan kata `"gemini"` di `group_name`, `display_name`, atau `bucket_id`, perhitungan meter ringkasan (`five_hour` / `one_week`) hanya mengambil pool Gemini agar jendela Gemini yang absen tidak tertimpa kuota Claude/GPT, sementara `state["groups"]` dan `state["models"]` tetap menyimpan semua pool.
   - **Prioritas sumber meter:** bucket `groups` dari `retrieveUserQuotaSummary` menjadi sumber otoritatif (`b_5h = g_5h or m_5h`, `b_1w = g_1w or m_1w`); `models` dari `fetchAvailableModels` hanya dipakai sebagai fallback bila belum ada group bucket untuk jendela tersebut.
   - **Ringkasan meter (`_summarize_window_meter`, [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L433-L464)):** memilih bucket aktif (`not disabled` dan `remaining_pct is not None`) dengan **`remaining_pct` terendah (paling ketat)**, menghitung `used_pct`, membentuk label, dan menyimpan maksimal 12 bucket (`active[:12]`).

3. **Persistensi (`save_quota_state` [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L164-L173) & `record_quota_history` [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L730-L780)):**
   - Menulis `quota_state.json` secara atomik lewat `atomic_write_json`.
   - Menambah baris ke `quota_history.jsonl` lewat `record_quota_history` (dilewati jika `five_hour_rem` dan `one_week_rem` keduanya `None`, atau jika seluruh nilai kuota/reset/kredit identik dengan baris terakhir dalam jeda `< min_interval_seconds`, default `300.0` detik).

---

### 4. Perhitungan Metrik dari Riwayat Kuota
Seluruh analitik jendela 5-jam dihitung di `summarize_quota_history(history, current_state, now_ts)` ([quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L805-L962)), menggunakan riwayat terurut kronologis dari `load_quota_history` ([quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L783-L802)):

1. **Penentuan `window_start` & `window_points` ([quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L826-L877)):**
   - Setiap titik histori ditandai `is_reset = True` bila `five_hour_reset` berubah dari titik sebelumnya **atau** `five_hour_rem` naik `>= 5.0` poin persen.
   - `window_start` ditetapkan sebagai `cur_reset_dt - 5 jam` jika `reset_at` saat ini tersedia; jika tidak, dicari dari titik terakhir dengan `is_reset == True`, atau fallback ke titik paling awal.
   - `window_points` memfilter titik dengan `five_hour_rem is not None`, waktu `>= window_start - 60 detik`, serta `five_hour_reset` yang tidak bertentangan dengan `cur_reset_str`.

2. **Pemakaian jam pertama pasca-reset (`first_hour_after_reset`, [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L895-L919)):**
   - Batas akhir jam pertama: `one_hr_end = window_start + 1 jam`.
   - `in_first_hr` = titik di `window_points` dengan `dt <= one_hr_end`.
   - Jika `in_first_hr` ada:
     - `baseline_rem = 100.0` jika `cur_reset_dt` diketahui, atau `in_first_hr[0]["five_hour_rem"]` jika tidak.
     - `used_pct = round(max(0.0, baseline_rem - in_first_hr[-1]["five_hour_rem"]), 1)`.
   - Jika `in_first_hr` kosong tetapi `cur_rem is not None` dan `elapsed_since_start_min <= 60.0`:
     - `used_pct = round(max(0.0, 100.0 - cur_rem), 1)`.
   - Menyertakan `ongoing = (now_dt < one_hr_end)` dan `elapsed_minutes` (maks `60.0`).

3. **Pemakaian 1 jam terakhir (`last_1h_used_pct`, [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L943-L954)):**
   - Target waktu referensi: `target_dt = now_dt - 1 jam`.
   - Mencari kandidat pada `window_points` yang berumur antara `180` detik (3 menit) hingga `5400` detik (90 menit) sebelum `now_dt`, lalu memilih yang paling dekat dengan `target_dt`.
   - `last_1h_used_pct = round(max(0.0, ref_rem - cur_rem), 1)`.

4. **Burn rate per jam & proyeksi aman sebelum reset (`since_reset`, [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L920-L941)):**
   - Memerlukan `window_start` dan `cur_rem`:
     - `total_used = round(max(0.0, 100.0 - cur_rem), 1)`
     - `elapsed_hrs = elapsed_since_start_min / 60.0`
   - **Burn rate per jam (`burn_rate_per_hour`):**
     - Dihitung `round(total_used / elapsed_hrs, 1)` bila `elapsed_hrs >= 0.05` jam (minimal 3 menit sejak awal jendela); jika kurang, bernilai `None`.
   - **Proyeksi habis & status aman (`projected_empty_minutes`, `safe_before_reset`):**
     - Jika `burn > 0.0`:
       - `projected_empty_minutes = round((cur_rem / burn) * 60.0, 1)`
       - Jika `cur_reset_dt` ada, `rem_to_reset_min = max(0.0, (cur_reset_dt - now_dt).total_seconds() / 60.0)`, dan `safe_before_reset = (projected_empty_minutes >= rem_to_reset_min)`.
     - Jika `burn == 0.0` dan `cur_reset_dt` ada: `projected_empty_minutes = None` dan `safe_before_reset = True`.

*(Sebagai pelengkap laporan CLI/status tanpa histori, `build_quota_report` di [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1688-L1784) membungkus `quota_state.json` dengan status `missing`/`corrupt`/`never_captured`/`stale`/`fresh` dan umur snapshot.)*
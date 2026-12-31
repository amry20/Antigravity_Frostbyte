Pelacakan kuota Antigravity diimplementasikan terutama di [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py), dengan integrasi tangkapan trafik di [mitm_pipeline.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py) dan konsumsi metrik oleh [dashboard.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/dashboard.py).

---

### 1. Normalisasi Nilai Sisa Kuota
* **Ekstraksi fraksi sisa** — [`_extract_remaining_fraction`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L191-L213) mencari kandidat nilai secara berurutan dari:
  1. `obj["remainingFraction"]`
  2. `obj["remaining"]["remainingFraction"]` dan `obj["remaining"]["value"]` (jika `remaining` berupa `dict`), atau `obj["remaining"]` langsung (jika numerik)
  3. `obj["quotaInfo"]["remainingFraction"]`
  
  Nilai `bool` diabaikan. Jika angka berada di `0.0 <= frac <= 1.0`, nilainya dipakai sebagai fraksi; jika `1.0 < frac <= 100.0` (payload mengirim persentase), nilainya dinormalisasi dengan `frac / 100.0`.
* **Konversi ke persentase** — Di [`_normalize_bucket`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L241-L282) (untuk `groups`/`buckets`) dan [`extract_antigravity_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L361-L409) (untuk `models` pada `fetchAvailableModels`):
  * `remaining_pct = round(max(0.0, min(100.0, frac * 100.0)), 1)`
  * `used_pct = round(100.0 - remaining_pct, 1)`
  * Entri yang sama sekali tidak punya fraksi maupun `resetTime` dibuang (`if frac is None and not reset_at: continue` / `return None`), dan model dengan `disabled: true` dilewati.
* **Sanitasi saat baca dari disk** — [`_sanitize_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L76-L148) dan [`_to_float_or_none`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L721-L727) hanya menerima angka `float` finite (bukan `bool`) pada rentang `[0.0, 100.0]` dan membulatkannya ke 1 desimal.

---

### 2. Klasifikasi Jendela Reset 5-Jam vs Mingguan (dan Prioritas Sinyal)
Klasifikasi dilakukan oleh [`_classify_quota_window`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L216-L238) menggunakan dua regex modul:
* [`_QUOTA_1W_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L26): `(?i)(?:\b1\s*w(?:eek)?\b|\b7\s*d(?:ay)?s?\b|weekly|long[-_\s]?term)`
* [`_QUOTA_5H_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L25): `(?i)(?:\b5\s*h(?:our)?s?\b|five[-_\s]?hour|short[-_\s]?term|\bsession\b)`

**Urutan prioritas sinyalnya:**
1. **Identitas teks (prioritas utama):** Mengecek tuple `(bucket_id, label, description)` secara berurutan. Pada setiap string, `_QUOTA_1W_RE` dicek lebih dulu (mengembalikan `"1w"`), baru `_QUOTA_5H_RE` (mengembalikan `"5h"`). Teks identitas diprioritaskan di atas waktu reset karena deskripsi/waktu reset dapat mengandung countdown singkat pada kuota mingguan (misalnya sisa `< 6,5` jam menjelang reset mingguan), dan kecocokan pada `bucket_id`/`label` menang atas teks countdown di `description`.
2. **Delta `reset_at` terhadap `now_dt` (fallback):** Jika tidak ada kecocokan regex, `reset_at` diparsing lewat [`_parse_rfc3339`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L176-L188) dan dihitung `delta_hours = (reset_dt - now_dt).total_seconds() / 3600.0`:
   * `0.0 < delta_hours <= 6.5` → `"5h"`
   * `6.5 < delta_hours <= 192.0` (hingga 8 hari) → `"1w"`
3. **Lainnya:** Mengembalikan `"other"`.

Saat penggabungan di [`merge_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L498-L541), bucket grup (kecuali yang bertanda `window_locked`) dan model diklasifikasi ulang terhadap timestamp saat itu; hasil `"other"` tidak menimpa label `window` yang sudah ada sebelumnya.

---

### 3. Penggabungan Tangkapan Endpoint ke State Persisten
* **Pemicu tangkapan**
  * **Pasif (MITM):** [`MitmPipeline.process_request`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py#L2715-L2723) mencocokkan [`QUOTA_PATH_HINTS`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py#L136) (`"retrieveuserquotasummary"`, `"fetchavailablemodels"`, `"loadcodeassist"`) dan menyimpan kredensial/header via `_capture_quota_auth` → [`save_quota_auth`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L589-L611) ke `quota_auth.json`. Di [`MitmPipeline.process_response`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py#L4731-L4767), respons HTTP `200` JSON diekstrak, di-merge ke state lama, lalu disimpan.
  * **Aktif (Polling):** [`refresh_antigravity_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L624-L718) memakai konteks auth di `quota_auth.json` untuk memanggil `/v1internal:retrieveUserQuotaSummary` dan `/v1internal:fetchAvailableModels`, lalu menjalankan alur ekstrak → merge → simpan yang sama.
* **Ekstraksi per endpoint ([`extract_antigravity_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L314-L430)):**
  * `retrieveUserQuotaSummary` / `groups` / `buckets` → mengisi `result["groups"]` (memakai `_normalize_bucket`).
  * `fetchAvailableModels` / `models` → mengisi `result["models"]` (diurutkan dari `remaining_pct` terendah).
  * `loadCodeAssist` / `paidTier` / `currentTier` → mengisi `result["tier"]` termasuk daftar kredit dari [`_extract_credits_list`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L285-L311) dan total `credits_remaining`.
* **Penggabungan ([`merge_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L467-L571)):**
  1. Memuat/mensanitasi state lama dengan `_sanitize_quota_state`, memperbarui `updated_at`, dan menyimpan hingga 8 sumber terakhir di `sources_seen`.
  2. Melakukan **partial merge non-destruktif**: `tier` hanya menimpa field yang tidak kosong (`not in ("", None, [])`); `groups` dan `models` hanya diperbarui (beserta `groups_updated_at` / `models_updated_at`) jika payload update benar-benar membawa list masing-masing.
  3. **Isolasi pool Gemini** (`is_gemini` pada L546-L552): jika terdapat bucket/model yang mengandung `"gemini"` pada `group_name`, `display_name`, atau `bucket_id`, seluruh kandidat meter difilter hanya ke pool Gemini agar kuota model pihak ketiga (Claude/GPT) tidak mengisi meter Gemini yang kosong.
  4. **Prioritas sumber meter:** Bucket dari `groups` (`retrieveUserQuotaSummary`) selalu diutamakan; `models` (`fetchAvailableModels`) hanya menjadi fallback bila tidak ada bucket grup untuk jendela tersebut (`b_5h = g_5h or m_5h`, `b_1w = g_1w or m_1w`).
  5. **Ringkasan meter ([`_summarize_window_meter`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L433-L464)):** Memilih bucket aktif (`not disabled` dan `remaining_pct is not None`) dengan **`remaining_pct` paling kecil** (`tightest = min(active, ...)`), menghitung `used_pct`, menyusun label `"{group} · {display_name}"`, dan menyimpan maksimal 12 bucket aktif (`active[:12]`).
* **Persistensi ([`save_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L164-L173) & [`record_quota_history`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L730-L780)):**
  * Menulis `quota_state.json` secara atomik via `atomic_write_json`.
  * Menambahkan snapshot ke `quota_history.jsonl` selama `five_hour_rem` atau `one_week_rem` tidak `None`. Jika nilai `five_hour_rem`, `five_hour_reset`, `one_week_rem`, `one_week_reset`, dan `credits_remaining` identik dengan baris terakhir serta selisih waktunya `< 300.0` detik (`min_interval_seconds`), penulisan riwayat di-dedup (dilewati).

---

### 4. Perhitungan Statistik & Proyeksi dari Riwayat Kuota
Riwayat dimuat oleh [`load_quota_history`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L783-L802) (default `limit=240` entri, diurutkan kronologis) lalu dihitung oleh [`summarize_quota_history`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L805-L962) (dipanggil dari [`collect_metrics`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/dashboard.py#L952-L956)):

1. **Deteksi jendela aktif (`window_start` & `window_points`):**
   * Setiap titik riwayat ditandai `is_reset = True` bila `five_hour_reset` berubah dibanding titik sebelumnya **atau** `five_hour_rem` naik `>= 5.0` poin persen.
   * `window_start` dihitung sebagai `cur_reset_dt - 5 jam` jika `reset_at` saat ini tersedia; jika tidak, memakai timestamp titik `is_reset` terakhir (atau titik paling awal `points[0]`).
   * `window_points` mengambil titik dengan `dt >= window_start - 60 detik` yang `five_hour_reset`-nya cocok dengan `cur_reset_str` saat ini (jika keduanya ada).

2. **Pemakaian jam pertama pasca-reset (`first_hour_after_reset`):**
   * Mengambil semua `window_points` hingga `one_hr_end = window_start + 1 jam` (`in_first_hr`).
   * Jika `in_first_hr` ada:
     * `baseline_rem = 100.0` bila `cur_reset_dt` diketahui, atau `in_first_hr[0].five_hour_rem` bila tidak diketahui.
     * `used_pct = round(max(0.0, baseline_rem - in_first_hr[-1].five_hour_rem), 1)`.
   * Fallback jika belum ada titik di `in_first_hr`, `cur_rem` tersedia, dan waktu sejak reset `<= 60` menit: `used_pct = round(max(0.0, 100.0 - cur_rem), 1)` dengan `ongoing = True`.

3. **Pemakaian 1 jam terakhir (`last_1h_used_pct`):**
   * Menetapkan `target_dt = now_dt - 1 jam`.
   * Mencari titik pada `window_points` yang berumur antara **3 menit hingga 90 menit** sebelum `now_dt` (`180.0 <= age_sec <= 5400.0`), lalu memilih titik yang paling dekat ke `target_dt`.
   * Menghitung `round(max(0.0, ref_rem - cur_rem), 1)` (atau `None` bila tidak ada titik pembanding dalam rentang tersebut).

4. **Burn rate per jam (`since_reset.burn_rate_per_hour`):**
   * `total_used = round(max(0.0, 100.0 - cur_rem), 1)`
   * `elapsed_hrs = max(0.0, (now_dt - window_start).total_seconds() / 60.0) / 60.0`
   * Jika `elapsed_hrs >= 0.05` (minimal 3 menit sejak `window_start`), dihitung `burn = round(total_used / elapsed_hrs, 1)`; jika kurang dari 3 menit, bernilai `None` untuk menghindari lonjakan pembagi kecil.

5. **Proyeksi aman sebelum reset (`since_reset.projected_empty_minutes` & `safe_before_reset`):**
   * Jika `burn > 0.0`:
     * `projected_empty_minutes = round((cur_rem / burn) * 60.0, 1)`
     * Jika `cur_reset_dt` tersedia: `rem_to_reset_min = max(0.0, (cur_reset_dt - now_dt).total_seconds() / 60.0)`, dan `safe_before_reset = (projected_empty_minutes >= rem_to_reset_min)`.
   * Jika `burn == 0.0` dan `cur_reset_dt` tersedia: `safe_before_reset = True` (dengan `projected_empty_minutes = None`).
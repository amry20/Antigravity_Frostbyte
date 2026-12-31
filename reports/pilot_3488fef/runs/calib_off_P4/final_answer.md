Berdasarkan implementasi aktual di [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py) dan pipeline tangkapan MITM di [mitm_pipeline.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py), berikut mekanisme pelacakan kuota Antigravity secara teknis:

---

### 1. Normalisasi Nilai Sisa Kuota
- **Ekstraksi fraksi mentah** dilakukan oleh [`_extract_remaining_fraction`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L191-L213) dengan urutan kandidat field:
  1. `obj["remainingFraction"]`
  2. `obj["remaining"]["remainingFraction"]` atau `obj["remaining"]["value"]` (jika `remaining` berupa `dict`), atau `obj["remaining"]` langsung (jika numerik)
  3. `obj["quotaInfo"]["remainingFraction"]`
- **Aturan skala & tipe**:
  - Nilai `bool` diabaikan.
  - Jika angka berada pada `[0.0, 1.0]`, langsung dipakai sebagai fraksi.
  - Jika berada pada `(1.0, 100.0]`, dianggap persen dan dinormalisasi dengan membagi `100.0` (`frac / 100.0`).
  - Nilai di luar `[0.0, 100.0]` diabaikan (`None` jika tidak ada kandidat valid).
- **Konversi ke persentase** dilakukan di [`_normalize_bucket`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L241-L282) (untuk `groups`/`buckets`) dan di [`extract_antigravity_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L382-L383) (untuk `models`):
  - `remaining_pct = round(max(0.0, min(100.0, frac * 100.0)), 1)`
  - `used_pct = round(100.0 - rem_pct, 1)`
  - Bucket/model yang tidak punya fraksi maupun `resetTime` dilewati.
- Saat membaca state dari disk, [`_sanitize_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L112-L120) melalui [`_to_float_or_none`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L721-L727) memastikan nilai `remaining_pct` dan `used_pct` finite (bukan `bool`/`NaN`/`Inf`), berada di `[0.0, 100.0]`, dan dibulatkan 1 desimal.

---

### 2. Klasifikasi Jendela Reset 5-Jam vs Mingguan (dan Prioritas Sinyalnya)
Ditangani oleh [`_classify_quota_window`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L216-L238) dengan dua tingkat prioritas:

1. **Prioritas 1 — Identitas Teks (Authoritative)**
   Fungsi memeriksa tiga string secara berurutan: `bucket_id` → `label` (`"{group_name} {display_name}"` untuk bucket, atau `displayName`/`label`/`model_id` untuk model) → `description` (`tagDescription`/`tagTitle` untuk model).
   Pada tiap string, regex mingguan dicek **lebih dulu** daripada regex 5-jam agar teks deskripsi seperti `"weekly limit ... refresh in 4 days, 5 hours"` tidak salah terklasifikasi sebagai `5h`:
   - [`_QUOTA_1W_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L26) (`\b1\s*w(?:eek)?\b|\b7\s*d(?:ay)?s?\b|weekly|long[-_\s]?term`) → `"1w"`
   - [`_QUOTA_5H_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L25) (`\b5\s*h(?:our)?s?\b|five[-_\s]?hour|short[-_\s]?term|\bsession\b`) → `"5h"`

2. **Prioritas 2 — Fallback Selisih Waktu `reset_at`**
   Hanya jika tidak ada teks yang cocok, `reset_at` diparsing via [`_parse_rfc3339`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L176-L188) dan dihitung `delta_hours = (reset_dt - now_dt).total_seconds() / 3600.0`:
   - `0.0 < delta_hours <= 6.5` → `"5h"`
   - `6.5 < delta_hours <= 192.0` (8 hari) → `"1w"`
   - Selain itu (atau `reset_at` kosong/invalid) → `"other"`.

---

### 3. Penggabungan Hasil Tangkapan Endpoint ke State Persisten
1. **Penangkapan & Ekstraksi**:
   - Di [mitm_pipeline.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py#L136), endpoint yang cocok dengan `QUOTA_PATH_HINTS` (`retrieveuserquotasummary`, `fetchavailablemodels`, `loadcodeassist`) ditandai sebagai `frostbyte_quota_endpoint` ([L2718-L2723](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py#L2718-L2723)) lalu diproses di [L4749-L4754](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py#L4749-L4754) (jalur refresh aktif juga ada di [`refresh_antigravity_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L624-L718)).
   - [`extract_antigravity_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L314-L430) membaca `payload["response"]` (atau `payload`) dan menghasilkan patch berisi:
     - `groups`: dari `retrieveUserQuotaSummary` / field `groups` atau `buckets` (tiap bucket dinormalisasi via `_normalize_bucket`).
     - `models`: dari `fetchAvailableModels` / field `models` (mengabaikan model `disabled`, lalu diurutkan berdasarkan `remaining_pct` terendah dan `display_name`).
     - `tier`: dari `loadCodeAssist` / `paidTier` / `currentTier` / `availableCredits` (kredit diekstrak oleh [`_extract_credits_list`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L285-L311)).

2. **Penggabungan (`merge_quota_state`)**:
   [`merge_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L467-L571) menggabungkan `update` ke `existing` (yang disanitasi memakai [`default_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L29-L65) / `_sanitize_quota_state`):
   - **Metadata & partial update**: `updated_at` diset ke `captured_at`; `source` dipindah ke akhir `sources_seen` (maksimal 8 sumber terakhir). Field `tier` di-merge secara selektif (hanya menimpa key jika nilai baru bukan `""`, `None`, atau `[]`). `groups` (+ `groups_updated_at`) dan `models` (+ `models_updated_at`) hanya diperbarui jika payload update memuat key tersebut sehingga data dari endpoint lain tetap bertahan.
   - **Reklasifikasi ulang**: Seluruh bucket pada `state["groups"]` (kecuali yang berstatus `window_locked`) dan `state["models"]` diklasifikasi ulang terhadap `now_dt` agar jendela waktu tetap aktual; hasil `"other"` tidak menimpa label jendela lama yang sudah valid.
   - **Isolasi pool Gemini vs pihak ketiga**: Jika ada minimal satu bucket/model yang mengandung `"gemini"` pada `group_name`, `display_name`, atau `bucket_id` (helper [`is_gemini`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L546-L552)), maka bucket non-Gemini (mis. Claude/GPT) disaring keluar dari perhitungan meter ringkasan agar jendela Gemini yang kosong tidak terisi kuota model lain, sementara `state["groups"]` dan `state["models"]` tetap menyimpan semua pool.
   - **Prioritas sumber meter (`groups` vs `models`)**: `retrieveUserQuotaSummary` (`group_buckets`) dianggap otoritatif untuk masing-masing jendela; `fetchAvailableModels` (`model_buckets`) hanya dipakai sebagai fallback bila `group_buckets` untuk jendela tersebut kosong (`b_5h = g_5h or m_5h`, `b_1w = g_1w or m_1w` di [L561-L567](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L561-L567)).
   - **Pemilihan nilai meter**: [`_summarize_window_meter`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L433-L464) menyaring bucket aktif (`not disabled` dan `remaining_pct is not None`) lalu memilih bucket paling ketat (`min(..., key=remaining_pct)`) untuk mengisi `state["five_hour"]` dan `state["one_week"]` (menyimpan hingga 12 bucket).

3. **Persistensi State & Riwayat**:
   - [`save_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L164-L173) menulis `quota_state.json` secara atomik (`atomic_write_json`) lalu memanggil [`record_quota_history`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L730-L780).
   - `record_quota_history` menulis snapshot ke `quota_history.jsonl` (`append_jsonl`), tetapi melakukan deduplikasi (melewati penulisan) jika nilai `five_hour_rem`, `five_hour_reset`, `one_week_rem`, `one_week_reset`, dan `credits_remaining` identik dengan entri terakhir dan selisih waktunya `< min_interval_seconds` (default `300.0` detik).
   - Riwayat dimuat dan diurutkan kronologis oleh [`load_quota_history`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L783-L802) (default `limit=240`).

---

### 4. Perhitungan Metrik dari Riwayat Kuota
Semua metrik tren 5-jam dihitung oleh [`summarize_quota_history`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L805-L962) (dipanggil di [dashboard.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/dashboard.py#L956)):

1. **Deteksi Reset & Penentuan Jendela Aktif (`window_start` & `window_points`)** ([L818-L877](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L818-L877)):
   - Setiap titik histori ditandai `is_reset = True` jika `five_hour_reset` berubah dibanding titik sebelumnya, atau `five_hour_rem` naik `>= 5.0` poin persen.
   - `cur_rem` dan `cur_reset_str` diambil dari `current_state["five_hour"]` (fallback ke titik histori terakhir).
   - `window_start` dihitung sebagai `cur_reset_dt - timedelta(hours=5)` jika `cur_reset_dt` valid; jika tidak ada, mundur mencari titik terakhir dengan `is_reset == True`, atau fallback ke titik paling awal `points[0]`.
   - `window_points` hanya menyimpan titik dengan `five_hour_rem is not None` yang waktunya `>= window_start - 60 detik` dan (jika `cur_reset_str` ada) memiliki `five_hour_reset` yang cocok dengan `cur_reset_str`.

2. **Pemakaian Jam Pertama Pasca-Reset (`first_hour_after_reset`, [L895-L918](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L895-L918))**:
   - Batas akhir jam pertama: `one_hr_end = window_start + timedelta(hours=1)`. `in_first_hr` berisi `window_points` dengan `dt <= one_hr_end`.
   - Jika `in_first_hr` ada:
     - `baseline_rem = 100.0` jika `cur_reset_dt is not None`, selain itu memakai `in_first_hr[0][1]["five_hour_rem"]`.
     - `used_pct = round(max(0.0, baseline_rem - float(in_first_hr[-1][1]["five_hour_rem"])), 1)`.
     - `ongoing = now_dt < one_hr_end`, `elapsed_minutes = round(min(60.0, elapsed_since_start_min), 1)`.
   - Jika `in_first_hr` kosong namun jendela masih di jam pertama (`elapsed_since_start_min <= 60.0`) dan `cur_rem` tersedia:
     - `used_pct = round(max(0.0, 100.0 - float(cur_rem)), 1)`, `ongoing = True`.

3. **Pemakaian 1 Jam Terakhir (`last_1h_used_pct`, [L943-L954](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L943-L954))**:
   - Mencari titik referensi di `window_points` yang paling dekat dengan `target_dt = now_dt - timedelta(hours=1)`, dengan syarat umur titik terhadap `now_dt` berada di antara **180 detik (3 menit)** hingga **5400 detik (90 menit)**.
   - Jika ditemukan kandidat terdekat (`ref_rem`), hasilnya `round(max(0.0, ref_rem - float(cur_rem)), 1)` (atau `None` jika tidak ada titik pada rentang umur tersebut).

4. **Burn Rate per Jam & Proyeksi Aman Sebelum Reset (`since_reset`, [L920-L941](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L920-L941))**:
   - `total_used = round(max(0.0, 100.0 - float(cur_rem)), 1)` dan `elapsed_hrs = elapsed_since_start_min / 60.0`.
   - **Burn rate per jam (`burn_rate_per_hour`)**: `round(total_used / elapsed_hrs, 1)` jika `elapsed_hrs >= 0.05` (minimal 3 menit berjalan); jika lebih singkat maka `None`.
   - **Proyeksi habis & status aman (`projected_empty_minutes`, `safe_before_reset`)**:
     - Jika `burn > 0.0`: `projected_empty_minutes = round((float(cur_rem) / burn) * 60.0, 1)`. Bila `cur_reset_dt` tersedia, dihitung `rem_to_reset_min = max(0.0, (cur_reset_dt - now_dt).total_seconds() / 60.0)` dan `safe_before_reset = (projected_empty_minutes >= rem_to_reset_min)`.
     - Jika `burn == 0.0` dan `cur_reset_dt` tersedia: `safe_before_reset = True` (dengan `projected_empty_minutes = None`).
Pelacakan kuota Antigravity diimplementasikan di [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py) dan dipanggil dari pipeline MITM di [mitm_pipeline.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py) maupun polling aktif di [`refresh_antigravity_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L624-L718).

---

### 1. Normalisasi Nilai Sisa Kuota

Normalisasi payload respons CloudCode dilakukan oleh [`extract_antigravity_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L314-L430) bersama helper berikut:

- **Ekstraksi fraksi sisa — [`_extract_remaining_fraction`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L191-L213)**
  - Memeriksa kandidat nilai secara berurutan dari `obj["remainingFraction"]`, `obj["remaining"]` (baik dict dengan key `remainingFraction`/`value` maupun angka langsung), dan `obj["quotaInfo"]["remainingFraction"]`.
  - Mengabaikan nilai `bool`. Nilai dalam rentang `0.0 <= frac <= 1.0` dipakai langsung; nilai `1.0 < frac <= 100.0` dibagi `100.0` agar menjadi fraksi `0..1`.
- **Normalisasi bucket grup — [`_normalize_bucket`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L241-L282)**
  - Mengambil `reset_at` dari `resetTime` (atau `quotaInfo.resetTime`), `bucket_id` (`bucketId`/`id`), `display_name`, `description`, dan `disabled`. Bucket diabaikan bila fraksi dan `reset_at` sama-sama kosong.
  - Mengonversi fraksi ke persentase dengan clamp `[0.0, 100.0]` dan pembulatan 1 desimal:
    - `remaining_pct = round(max(0.0, min(100.0, frac * 100.0)), 1)`
    - `used_pct = round(100.0 - rem_pct, 1)`
- **Penanganan tiga bentuk endpoint di [`extract_antigravity_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L331-L429)**
  - Membuka wrapper `payload["response"]` jika berupa `dict`.
  - `retrieveUserQuotaSummary` (atau payload berfield `groups` / `buckets`): menormalkan tiap bucket ke `result["groups"]`.
  - `fetchAvailableModels` (atau payload berfield `models` dict/list): mengabaikan model `disabled`, membaca `quotaInfo` tiap model, menghitung `remaining_pct`/`used_pct`, lalu mengurutkan `result["models"]` berdasarkan `remaining_pct` terendah.
  - `loadCodeAssist` (atau payload berfield `paidTier` / `currentTier`): mengekstrak info tier (`id`, `name`, `description`, `project`) dan daftar kredit via [`_extract_credits_list`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L285-L311) lalu menjumlahkan `credits_remaining`.
- **Ringkasan meter per jendela — [`_summarize_window_meter`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L433-L464)**
  - Menyaring bucket yang tidak `disabled` dan memiliki `remaining_pct` non-`None`.
  - Memilih bucket paling ketat (`min(active, key=lambda b: float(b["remaining_pct"]))`), menghitung `used_pct = round(max(0.0, 100.0 - rem_pct), 1)`, membentuk `label` (`"{grp} · {disp}"` bila `grp` belum termuat di `disp`), dan menyimpan maksimal `active[:12]`.

---

### 2. Klasifikasi Jendela Reset 5-Jam vs Mingguan & Prioritas Sinyalnya

Klasifikasi dilakukan di [`_classify_quota_window`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L216-L238) menggunakan regex [`_QUOTA_5H_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L25) dan [`_QUOTA_1W_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L26) serta parser waktu [`_parse_rfc3339`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L176-L188).

Urutan prioritas sinyalnya:
1. **Identitas teks (prioritas tertinggi)** — melakukan iterasi berurutan pada `(bucket_id, label, description)`. Untuk tiap teks:
   - Cek [`_QUOTA_1W_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L26) (`1w`, `7d`/`7 days`, `weekly`, `long-term`) lebih dulu → kembalikan `"1w"`.
   - Baru cek [`_QUOTA_5H_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L25) (`5h`/`5 hours`, `five-hour`, `short-term`, `session`) → kembalikan `"5h"`.
   - Alasan desainnya dijelaskan di komentar fungsi: identitas selalu otoritatif karena `description` sering memuat teks hitung mundur seperti `"weekly limit ... refresh in 4 days, 5 hours"` yang tidak merepresentasikan durasi jendela, dan pengecekan `1w` sebelum `5h` mencegah angka jam pada countdown mengalahkan label `weekly`.
2. **Fallback selisih `reset_at` terhadap `now_dt`** — jika tidak ada kecocokan regex, `delta_hours = (reset_dt - now_dt).total_seconds() / 3600.0`:
   - `0.0 < delta_hours <= 6.5` → `"5h"`
   - `6.5 < delta_hours <= 192.0` (8 hari) → `"1w"`
3. **Lainnya** → `"other"`.

Saat [`merge_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L498-L541) berjalan, bucket grup (selain yang bertanda `window_locked`) dan model diklasifikasikan ulang terhadap timestamp terkini; bila hasil baru `"other"` dan bucket/model sudah punya nilai `window`, klasifikasi lama dipertahankan.

---

### 3. Penggabungan Hasil Tangkapan Endpoint ke State Persisten

Alur tangkapan berjalan melalui [`MitmPipeline.process_response`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py#L4749-L4755) (saat respons JSON HTTP 200 diterima) atau [`refresh_antigravity_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L700-L708):
1. `extract_antigravity_quota(...)` mengekstrak update terstruktur.
2. [`load_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L151-L161) membaca `quota_state.json` dan menormalkannya lewat [`_sanitize_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L76-L148) (atau mengembalikan [`default_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L29-L65) jika hilang/rusak).
3. [`merge_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L467-L571) menggabungkan state:
   - Memperbarui `updated_at` dan menjaga daftar `sources_seen` unik (maksimal 8 entri terakhir).
   - **Tier merge parsial**: hanya menimpa field `tier` yang nilainya bukan `""`, `None`, atau `[]`, sehingga tangkapan dari endpoint kuota tidak menghapus info tier dari `loadCodeAssist`.
   - Memperbarui `groups` (+ `groups_updated_at`) dan `models` (+ `models_updated_at`) bila ada pada update.
   - **Isolasi pool Gemini**: jika ada bucket pada `group_buckets + model_buckets` yang mengandung `"gemini"` pada `group_name`, `display_name`, atau `bucket_id`, maka `group_buckets` dan `model_buckets` disaring hanya ke bucket Gemini agar meter ringkasan 5h/1w tidak tercampur kuota model pihak ketiga (mis. Claude/GPT).
   - **Prioritas sumber per jendela**: `b_5h = g_5h or m_5h` dan `b_1w = g_1w or m_1w`. Bucket grup dari `retrieveUserQuotaSummary` selalu diutamakan; `models` dari `fetchAvailableModels` hanya dipakai sebagai fallback ketika grup tidak memiliki jendela tersebut.
   - Menghitung ulang `state["five_hour"]` dan `state["one_week"]` via [`_summarize_window_meter`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L433-L464).
4. [`save_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L164-L173) menulis `quota_state.json` secara atomik via `atomic_write_json`, lalu memanggil [`record_quota_history`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L730-L780) untuk menulis snapshot ke `quota_history.jsonl` (dengan deduplikasi: jika `five_hour_rem`, `five_hour_reset`, `one_week_rem`, `one_week_reset`, dan `credits_remaining` sama persis dengan entri terakhir dan selisih waktunya `< min_interval_seconds` [default `300.0` detik], penulisan dilewati).

*(Untuk pelaporan status dan kedaluwarsa state persisten, [`build_quota_report`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1688-L1784) dan [`_build_window_report`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1638-L1685) mengevaluasi `capture_status`, `expired`, dan `stale`.)*

---

### 4. Analitik Riwayat Kuota

Riwayat dimuat dan diurutkan berdasarkan timestamp `ts` oleh [`load_quota_history`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L783-L802), kemudian dianalisis di [`summarize_quota_history`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L805-L962):

#### Penentuan awal jendela (`window_start`) & titik jendela aktif (`window_points`)
- Saat membangun `points`, sebuah titik ditandai `is_reset = True` bila `five_hour_reset` berubah dari titik sebelumnya **atau** `five_hour_rem` melonjak naik `>= 5.0` poin persen.
- `window_start` diambil dari `cur_reset_dt - timedelta(hours=5)` jika `reset_at` jendela 5-jam aktif tersedia; bila tidak, dicari titik `is_reset` terbaru dari belakang, atau fallback ke titik pertama di riwayat.
- `window_points` berisi titik yang memiliki `five_hour_rem`, memenuhi `dt >= window_start - timedelta(seconds=60)`, dan `five_hour_reset`-nya tidak bertentangan dengan `cur_reset_str`.

#### a. Pemakaian jam pertama pasca-reset (`first_hour_after_reset`)
- Menentukan batas `one_hr_end = window_start + timedelta(hours=1)` dan menyaring `in_first_hr` (`dt <= one_hr_end`) dari `window_points` ([L895-L918](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L895-L918)).
- Jika `in_first_hr` ada:
  - `baseline_rem = 100.0` bila `cur_reset_dt` diketahui, atau `float(in_first_hr[0][1]["five_hour_rem"])` bila tidak.
  - `used_pct = round(max(0.0, baseline_rem - float(in_first_hr[-1][1]["five_hour_rem"])), 1)`.
  - `ongoing = now_dt < one_hr_end` dan `elapsed_minutes = round(min(60.0, elapsed_since_start_min), 1)`.
- Fallback jika `in_first_hr` kosong tetapi `cur_rem is not None` dan `elapsed_since_start_min <= 60.0`: `used_pct = round(max(0.0, 100.0 - float(cur_rem)), 1)` dengan `ongoing = True`.

#### b. Pemakaian 1 jam terakhir (`last_1h_used_pct`)
- Dihitung bila `cur_rem is not None` dan minimal ada 1 titik di `window_points` ([L943-L955](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L943-L955)).
- Menetapkan `target_dt = now_dt - timedelta(hours=1)` dan mencari kandidat di `window_points` yang berumur antara `180.0` detik (3 menit) hingga `5400.0` detik (90 menit) sebelum `now_dt`.
- Memilih titik dengan `abs((dt - target_dt).total_seconds())` terkecil sebagai referensi (`ref_rem`), lalu menghitung:
  - `last_1h_used_pct = round(max(0.0, ref_rem - float(cur_rem)), 1)`.

#### c. Burn rate per jam (`since_reset["burn_rate_per_hour"]`)
- Dihitung bila `window_start` dan `cur_rem` tersedia ([L920-L923](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L920-L923)):
  - `total_used = round(max(0.0, 100.0 - float(cur_rem)), 1)`
  - `elapsed_hrs = elapsed_since_start_min / 60.0`
  - Jika `elapsed_hrs >= 0.05` (minimal 3 menit sejak `window_start`), `burn_rate_per_hour = round(total_used / elapsed_hrs, 1)`; jika belum mencapai 3 menit, bernilai `None`.

#### d. Proyeksi aman sebelum reset (`since_reset["projected_empty_minutes"]` & `since_reset["safe_before_reset"]`)
- Dihitung pada blok [L924-L941](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L924-L941):
  - Jika `burn > 0.0`:
    - `projected_empty_minutes = round((float(cur_rem) / burn) * 60.0, 1)`
    - Jika `cur_reset_dt` diketahui: `rem_to_reset_min = max(0.0, (cur_reset_dt - now_dt).total_seconds() / 60.0)`, dan `safe_before_reset = proj_empty_min >= rem_to_reset_min`.
  - Jika `burn == 0.0` dan `cur_reset_dt` diketahui: `safe_before_reset = True` (dengan `projected_empty_minutes = None`).
Berdasarkan kode aktual di repositori ini, seluruh logika pelacakan kuota Antigravity terpusat di [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py) dan dipanggil dari pipeline MITM serta dashboard.

---

### 1. Normalisasi Nilai Sisa Kuota

Normalisasi dilakukan saat ekstraksi respons endpoint CloudCode dan divalidasi ulang saat sanitasi/pelaporan:

- **Ekstraksi fraksi sisa — [`_extract_remaining_fraction`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L191-L213)**:
  - Mengumpulkan kandidat nilai secara berurutan dari:
    1. `obj.get("remainingFraction")`
    2. `obj.get("remaining")` (jika `dict`: cek `remainingFraction` lalu `value`; jika numerik: langsung dipakai)
    3. `obj.get("quotaInfo").get("remainingFraction")`
  - Mengabaikan `bool`, lalu mengecek angka:
    - Rentang `[0.0, 1.0]` dipertahankan sebagai fraksi (`frac`).
    - Rentang `(1.0, 100.0]` dibagi `100.0` (`frac / 100.0`) untuk menormalisasi nilai yang sudah berskala persen menjadi fraksi.
    - Di luar rentang tersebut diabaikan; jika tidak ada kandidat valid, mengembalikan `None`.
- **Konversi ke persen — [`_normalize_bucket`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L241-L282) & [`extract_antigravity_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L314-L430)**:
  - `remaining_pct = round(max(0.0, min(100.0, frac * 100.0)), 1)` (di-*clamp* ke `[0.0, 100.0]`, 1 angka desimal).
  - `used_pct = round(100.0 - remaining_pct, 1)`.
  - Pada `extract_antigravity_quota`, struktur payload dipetakan sesuai endpoint:
    - `retrieveUserQuotaSummary` / `groups` / `buckets` → dinormalisasi lewat `_normalize_bucket(...)` (bucket dilewati jika `frac is None` dan `resetTime` kosong).
    - `fetchAvailableModels` / `models` (dict/list) → melewati item `disabled`, membaca `quotaInfo`, menghitung `remaining_pct`/`used_pct`, lalu mengurutkan `models` berdasarkan `(remaining_pct, display_name)`.
    - `loadCodeAssist` / `paidTier` / `currentTier` → mengekstrak tier dan menjumlahkan kredit lewat [`_extract_credits_list`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L285-L311).
- **Sanitasi & konsistensi — [`_sanitize_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L76-L148), [`_to_float_or_none`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L721-L727), & [`_build_window_report`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1638-L1685)**:
  - Nilai non-finite atau di luar `[0.0, 100.0]` ditolak (`None`). Jika jendela `available` hanya punya salah satu dari `remaining_pct` atau `used_pct`, sisi pasangannya dihitung ulang dari `100.0 - nilai`.

---

### 2. Klasifikasi Jendela Reset 5-Jam vs Mingguan (dan Prioritas Sinyal)

Ditangani oleh [`_classify_quota_window`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L216-L238) menggunakan pola regex [`_QUOTA_5H_RE` dan `_QUOTA_1W_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L25-L26):

1. **Prioritas 1 — Identitas teks (authoritative)**, memeriksa `bucket_id` → `label` → `description` secara berurutan:
   - Pada setiap field teks, [`_QUOTA_1W_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L26) (`1w`, `1 week`, `7d`, `7 days`, `weekly`, `long-term`) dicek **lebih dulu** dan langsung mengembalikan `"1w"`.
   - Berikutnya [`_QUOTA_5H_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L25) (`5h`, `5 hour(s)`, `five-hour`, `short-term`, `session`) mengembalikan `"5h"`.
   - Urutan ini mencegah deskripsi berisi countdown seperti `"weekly limit ... refresh in 4 days, 5 hours"` salah terklasifikasi sebagai `"5h"` karena kecocokan `"1w"`/`"weekly"` maupun field `bucket_id`/`label` menang terlebih dahulu.
2. **Prioritas 2 — Fallback selisih waktu reset (`reset_at - now_dt`)**:
   - Jika tidak ada regex yang cocok, `reset_at` diparsing dengan [`_parse_rfc3339`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L176-L188) dan dihitung `delta_hours = (reset_dt - now_dt).total_seconds() / 3600.0`:
     - `0.0 < delta_hours <= 6.5` → `"5h"`
     - `6.5 < delta_hours <= 192.0` (maks 8 hari) → `"1w"`
     - Selain itu (atau `reset_at` kosong/invalid/sudah lewat) → `"other"`.

---

### 3. Penggabungan Hasil Tangkapan Endpoint ke State Persisten

- **Titik masuk capture**:
  - Pasif di [`MitmPipeline.process_response`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/mitm_pipeline.py#L4749-L4767): memanggil `extract_antigravity_quota` → `merge_quota_state(load_quota_state(m_dir), q_upd)` → `save_quota_state(m_dir, merged_q)`.
  - Aktif di [`refresh_antigravity_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L624-L718): menggunakan kredensial cache dari `quota_auth.json` ([`load_quota_auth`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L574-L586)) untuk menembak `/v1internal:retrieveUserQuotaSummary` dan `/v1internal:fetchAvailableModels`, lalu menjalankan alur `extract` → `merge` → `save`.
- **Logika merge — [`merge_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L467-L571)**:
  1. Memuat/mensanitasi state lama dengan `_sanitize_quota_state(existing)` (berbasis [`default_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L29-L65)).
  2. Memperbarui `updated_at` dan menjaga `sources_seen` unik (maks 8 sumber terakhir).
  3. **Partial update per segmen**: `tier` di-merge per key (hanya field tidak kosong/`None`/`[]` yang menimpa), `groups` hanya diganti bila `update` membawa `groups`, dan `models` hanya diganti bila `update` membawa `models` — sehingga tangkapan `fetchAvailableModels` tidak menghapus `groups` yang sudah ada.
  4. **Reklasifikasi ulang**: seluruh bucket `groups` (kecuali yang memiliki `window_locked=True`; diperbarui bila `classified != "other"` atau `window` kosong) dan seluruh `models` diklasifikasi ulang terhadap `now_dt` agar klasifikasi jendela tetap segar.
  5. **Isolasi pool Gemini (`is_gemini`)**: bila ada bucket dengan kata `"gemini"` di `group_name`, `display_name`, atau `bucket_id`, maka `group_buckets` dan `model_buckets` disaring hanya ke pool Gemini untuk perhitungan meter overview (pool non-Gemini seperti Claude/GPT tidak mengisi meter Gemini yang kosong, sementara data mentah `groups`/`models` tetap disimpan).
  6. **Prioritas `groups` atas `models`**: untuk masing-masing jendela `"5h"` dan `"1w"`, dipilih `g_5h or m_5h` dan `g_1w or m_1w` — `retrieveUserQuotaSummary` (`groups`) bersifat otoritatif; `fetchAvailableModels` hanya fallback jika bucket group tidak tersedia.
  7. **Agregasi meter — [`_summarize_window_meter`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L433-L464)**: mengambil bucket aktif (`not disabled` dan `remaining_pct is not None`), memilih bucket dengan sisa paling kecil (`tightest = min(..., key=lambda b: float(b["remaining_pct"]))`), menghitung `used_pct`, membentuk `label` (`"{grp} · {disp}"`), dan menyimpan maksimal 12 bucket aktif.
- **Persistensi — [`load_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L151-L161), [`save_quota_state`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L164-L173), [`record_quota_history`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L730-L780), & [`load_quota_history`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L783-L802)**:
  - `save_quota_state` menulis `quota_state.json` secara atomik via `atomic_write_json`, lalu memanggil `record_quota_history` untuk menambah baris ke `quota_history.jsonl` via `append_jsonl`.
  - `record_quota_history` melewatkan entri jika `five_hour_rem` dan `one_week_rem` sama-sama `None`, atau jika nilai (`five_hour_rem`, `five_hour_reset`, `one_week_rem`, `one_week_reset`, `credits_remaining`) identik dengan entri terakhir dan jeda waktunya `< 300.0` detik (`min_interval_seconds`).

---

### 4. Analitik dari Riwayat Kuota

Seluruh metrik dihitung oleh [`summarize_quota_history`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L805-L962) (dipanggil di [`collect_metrics`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/dashboard.py#L954-L956) dan dirender oleh [dashboard.html](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/static/dashboard.html#L5695-L5805)):

- **Deteksi reset & `window_start` jendela 5-jam aktif**:
  - Setiap titik histori ditandai `is_reset = True` jika `five_hour_reset` berubah dari titik sebelumnya atau `five_hour_rem` melonjak naik `>= 5.0` poin persen.
  - `window_start` diutamakan dari `cur_reset_dt - timedelta(hours=5)` (menggunakan `five_hour.reset_at` dari `current_state` atau titik terakhir). Jika `cur_reset_dt` tidak ada, dicari titik terakhir dengan `is_reset=True`, atau fallback ke titik paling awal.
  - `window_points` berisi titik-titik dengan `five_hour_rem` valid sejak `window_start - 60s` yang `five_hour_reset`-nya cocok dengan `cur_reset_str` (jika tersedia).

- **Pemakaian jam pertama pasca-reset (`first_hour_after_reset`)**:
  - Batas akhir jam pertama: `one_hr_end = window_start + timedelta(hours=1)`.
  - `elapsed_since_start_min = max(0.0, (now_dt - window_start).total_seconds() / 60.0)`.
  - Jika ada sampel `in_first_hr` (`dt <= one_hr_end`):
    - `baseline_rem = 100.0` jika `cur_reset_dt` diketahui, atau `in_first_hr[0]["five_hour_rem"]` jika tidak.
    - `used_pct = round(max(0.0, baseline_rem - last_rem_1h), 1)` menggunakan sampel terakhir di jam pertama.
    - `ongoing = now_dt < one_hr_end`, `elapsed_minutes = round(min(60.0, elapsed_since_start_min), 1)`.
  - Fallback jika belum ada titik di `in_first_hr` tetapi `cur_rem is not None` dan `elapsed_since_start_min <= 60.0`:
    - `used_pct = round(max(0.0, 100.0 - cur_rem), 1)`, `ongoing = True`.

- **Pemakaian 1 jam terakhir (`last_1h_used_pct`)**:
  - Membutuhkan `cur_rem is not None` dan minimal 1 titik pada `window_points`.
  - Menetapkan `target_dt = now_dt - timedelta(hours=1)`, lalu mencari kandidat titik dalam `window_points` dengan umur antara `180` detik (3 menit) hingga `5400` detik (90 menit) sebelum `now_dt`.
  - Memilih titik dengan `abs((dt - target_dt).total_seconds())` terkecil sebagai referensi (`ref_rem`), lalu menghitung:
    - `last_1h_used_pct = round(max(0.0, ref_rem - float(cur_rem)), 1)`.
  - Jika tidak ada titik pada rentang 3–90 menit tersebut, hasilnya `None`.

- **Burn rate per jam (`since_reset.burn_rate_per_hour`)**:
  - `total_used = round(max(0.0, 100.0 - float(cur_rem)), 1)`.
  - `elapsed_hrs = elapsed_since_start_min / 60.0`.
  - Jika `elapsed_hrs >= 0.05` (~3 menit sejak `window_start`), `burn_rate_per_hour = round(total_used / elapsed_hrs, 1)`; jika belum mencapai ambang tersebut, `None`.

- **Proyeksi aman sebelum reset (`since_reset.projected_empty_minutes` & `since_reset.safe_before_reset`)**:
  - Jika `burn_rate_per_hour > 0.0`:
    - `projected_empty_minutes = round((float(cur_rem) / burn_rate_per_hour) * 60.0, 1)` (estimasi menit hingga sisa kuota mencapai `0%`).
    - Jika `cur_reset_dt` tersedia: `rem_to_reset_min = max(0.0, (cur_reset_dt - now_dt).total_seconds() / 60.0)` dan `safe_before_reset = projected_empty_minutes >= rem_to_reset_min`.
  - Jika `burn_rate_per_hour == 0.0` dan `cur_reset_dt` tersedia: `safe_before_reset = True` (dengan `projected_empty_minutes = None`).
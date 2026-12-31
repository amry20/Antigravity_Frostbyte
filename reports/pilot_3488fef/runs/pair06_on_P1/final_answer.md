Berikut penjelasan teknis alur autentikasi OAuth ChatGPT Codex beserta mekanisme PKCE, penguncian lintas proses, ekstraksi JWT, dan perhitungan kuota 5-jam/mingguan berdasarkan kode aktual di repositori ini.

---

### 1. Pembuatan Pasangan PKCE & Alur OAuth Browser
Diimplementasikan di [chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py):

- **Encoding Base64URL tanpa padding — [`_b64url_no_pad`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L110-L111):**
  Meng-encode byte memakai `base64.urlsafe_b64encode(data)` lalu membuang karakter padding `=` (`.rstrip(b"=")`).
- **Generator PKCE — [`make_pkce_pair`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L114-L118):**
  1. `verifier = _b64url_no_pad(secrets.token_bytes(32))` (32 byte acak kriptografis).
  2. `challenge = _b64url_no_pad(hashlib.sha256(verifier.encode("ascii")).digest())` (metode `S256`).
- **Alur Login Browser — [`ChatGPTAuthManager.start_browser_login`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1096-L1243):**
  1. Menemukan `auth_ep` dan `token_ep` via [`_discover_oidc_endpoints`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L491-L510).
  2. Menghasilkan `(verifier, challenge) = make_pkce_pair()` serta `state = _b64url_no_pad(secrets.token_bytes(24))`.
  3. Menyusun `login_url` dengan parameter `client_id=CODEX_OAUTH_CLIENT_ID` (`"app_EMoamEEZ73f0CkXaXp7hrann"`), `redirect_uri=CODEX_REDIRECT_URI` (`"http://localhost:1455/auth/callback"`), `scope="openid profile email offline_access"`, `code_challenge_method="S256"`, `code_challenge=challenge`, `state=state`, `codex_cli_simplified_flow="true"`, dan `originator=CODEX_ORIGINATOR` (`"codex_cli_rs"`).
  4. Menjalankan server callback lokal `ThreadingHTTPServer(("127.0.0.1", 1455), _CallbackHandler)`.
  5. Di [`_CallbackHandler.do_GET`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1142-L1205), callback memvalidasi path `/auth/callback`, keberadaan `code`, dan kesamaan `state` menggunakan `secrets.compare_digest(cb_state, state)`. Kemudian mengirim POST form ke `token_ep` via [`_post_form_json`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L513-L535) berisi `grant_type="authorization_code"`, `code`, `client_id`, `code_verifier=verifier`, dan `redirect_uri`.

---

### 2. Penguncian Penyimpanan Akun Lintas Proses
File store akun (`byom_chatgpt_auth.json` via [`ChatGPTAuthManager.store_path`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L558-L560)) diamankan oleh context manager [`_account_store_lock`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L64-L99) dengan dua lapisan sinkronisasi:

1. **Intra-proses (antar-thread):**
   Path dinormalisasi (`os.path.normcase(str(path.resolve()))`) lalu dipetakan di kamus global `_STORE_LOCKS` yang dilindungi `_STORE_LOCKS_GUARD` (`threading.Lock()`) untuk memperoleh `threading.RLock()` per file store.
2. **Lintas-proses (advisory file lock pada sidecar `.lock`):**
   - Membuka `lock_path = path.with_suffix(path.suffix + ".lock")` dengan mode `"a+b"` (menolak jika `lock_path.is_symlink()`). File `.lock` sengaja **tidak pernah di-unlink** agar proses yang mengantre tetap memegang inode yang sama.
   - **Windows (`os.name == "nt"`):** Jika ukuran file masih 0 (`fh.seek(0, os.SEEK_END) == 0`), menulis `b"\0"` dan `flush()`, lalu mengunci 1 byte awal (`fh.seek(0)`) dengan `msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)` dan membukanya di `finally` dengan `msvcrt.LK_UNLCK`.
   - **POSIX (`os.name == "posix"`):** Menggunakan `fcntl.flock(fh.fileno(), fcntl.LOCK_EX)` dan melepasnya dengan `fcntl.LOCK_UN`.
3. **Penulisan atomik & anti-race refresh token:**
   - [`ChatGPTAuthManager._save_pool_doc_unlocked`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L597-L625) menolak symlink pada `store_path`, menulis JSON ke file sementara (`tempfile.mkstemp`), lalu melakukan `os.replace(tmp_name, path)` dengan retry hingga 4 kali (`winerror in {5, 32, 33}`) untuk menghindari bentrok reader singkat di Windows, serta menyetel mode `0o600`.
   - Seluruh operasi mutasi (`set_pool_mode`, `save_account`, `select_account`, `mark_account_cooldown`, `set_account_enabled`, `reorder_accounts`, `reset_account_cooldown`, `remove_account`, `logout`) memakai `_account_store_lock`.
   - Pada [`ChatGPTAuthManager.get_valid_token_with_account`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1036-L1094), sesudah masuk `_account_store_lock`, akun dimuat ulang dari disk dan dibandingkan dengan snapshot `observed` sebelumnya: jika proses/instance lain sudah merotasi token, flag `force_refresh` dimatikan agar tidak memakai ulang refresh token lama.
   - Penyimpanan cache kuota ([`save_cached_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L878-L912)) dan state tracker Codex ([`sync_codex_quota_from_byom`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1420-L1428)) juga memakai lock lintas proses [`file_flock`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/collab_blackboard.py#L87-L89).

---

### 3. Ekstraksi Metadata dari Token JWT
Ditangani oleh [`extract_openai_jwt_claims`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L121-L148) dan [`ChatGPTAuthManager._build_account_from_tokens`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L944-L981):

- **Decoding payload tanpa verifikasi signature (`extract_openai_jwt_claims`):**
  1. Memecah string JWT berdasarkan `"."`; jika bukan 3 bagian, mengembalikan `{}`.
  2. Mengambil segmen payload (`parts[1]`), menambahkan padding `"="` hingga kelipatan 4, lalu mendecode via `base64.urlsafe_b64decode` dan mem-parse JSON.
  3. Membaca klaim top-level dan dua namespace khusus OpenAI:
     - `https://api.openai.com/auth` → `chatgpt_account_id` dan `chatgpt_plan_type` (menjadi `plan_type`).
     - `https://api.openai.com/profile` → fallback untuk `email` dan `name` bila tidak tersedia di root payload.
     - Root payload → `sub`, `email`, `name`, dan `exp`.
- **Pembentukan objek `ChatGPTAccount` (`_build_account_from_tokens`):**
  1. Mengekstrak klaim dari `access_token` terlebih dahulu, lalu fallback ke `id_token` (`id_claims`) untuk `sub`, `email`, `name`, `chatgpt_account_id` (atau argumen `account_id` eksplisit), `plan_type`, dan `exp`.
  2. Menghitung `expires_at_ms`: prioritas dari `exp * 1000`, jika tidak ada memakai `now_ms + expires_in * 1000`, dan fallback terakhir `now_ms + 55 * 60 * 1000` (55 menit). Refresh otomatis dipicu di [`get_valid_token_with_account`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1059) bila `now_ms + CLOCK_SKEW_MS >= acc.expires_at_ms` (`CLOCK_SKEW_MS = 5 * 60 * 1000`).
  3. Menurunkan `id` akun deterministik `chatgpt-codex-<10_hex_sha256>` dari `subject or cgpt_acc or email or access_token`.

---

### 4. Perhitungan Kuota 5-Jam & Mingguan (Payload Endpoint Usage vs. Header Live)

Terdapat dua jalur pemrosesan yang saling terhubung: normalisasi BYOM di [`chatgpt_auth.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py) dan normalisasi/sinkronisasi state terpadu di [`quota_tracker.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py).

#### A. Jalur BYOM (`src/frostbyte/byom/chatgpt_auth.py`)
Keduanya bermuara ke [`_build_quota_window`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L172-L211):
- **Sisa kuota:** `used_pct` di-clamp ke `[0.0, 100.0]`, lalu `remaining_percent = round(max(0.0, 100.0 - used_pct), 2)` dan `remaining_fraction = round(rem_pct / 100.0, 4)`.
- **Waktu reset:** Jika `reset_at > 0` dan `reset_after_seconds <= 0`, maka `reset_after = max(0, reset_at - now_ts)`. Sebaliknya jika `reset_after > 0` dan `reset_at <= 0`, maka `reset_at = now_ts + reset_after`. Diformat ke UTC ISO-8601 lewat [`_epoch_to_iso_utc`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L163-L169).
- **Label jendela:** Jika `limit_window_seconds >= 86400 * 5` (≥ 5 hari) → `"Weekly"`; jika `0 < win_sec <= 86400` → `f"{max(1, round(win_sec / 3600))}-Hour"` (18.000 dtk → `"5-Hour"`); jika kosong → memakai `default_label`.

Perbedaan sumber inputnya:
1. **Dari payload endpoint usage (`wham/usage`):**
   - [`ChatGPTAuthManager.fetch_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1274-L1319) memanggil `GET https://chatgpt.com/backend-api/wham/usage` (dengan cache TTL `max_age_sec=60.0` dan retry refresh token jika HTTP 401), lalu memanggil [`parse_chatgpt_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L214-L237).
   - `parse_chatgpt_quota` mengambil `doc["rate_limit"]`: memetakan `primary_window` (`default_label="5-Hour"`) ke `"primary"` dan `secondary_window` (`default_label="Weekly"`) ke `"secondary"`, serta menyalin `allowed`, `limit_reached`, `email`, `plan_type`, dan `credits` (`source = "wham/usage"`).
2. **Dari header respons live (`x-codex-*`):**
   - Ketika gateway BYOM menerima respons dari upstream Codex di [`gateway.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L1112-L1114), ia memanggil [`ChatGPTAuthManager.update_quota_from_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L913-L921), yang meneruskan `resp.headers` beserta cache lama (`load_cached_quota()`) ke [`parse_codex_quota_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L240-L312).
   - `parse_codex_quota_headers` menyaring header berawalan `x-codex-` (case-insensitive) untuk prefix `"primary"` (`"5-Hour"`) dan `"secondary"` (`"Weekly"`):
     - `x-codex-{prefix}-used-percent` (wajib ada agar slot dihitung).
     - `x-codex-{prefix}-window-minutes` → dikonversi menjadi `limit_window_seconds = int(float(win_min) * 60)`.
     - `x-codex-{prefix}-reset-after-seconds` dan `x-codex-{prefix}-reset-at`.
   - Hasil tiap slot di-merge ke `existing` (sehingga bila header hanya mengirim salah satu slot, slot lainnya dari cache tetap dipertahankan). Status `limit_reached` dihitung ulang sebagai `bool(p_rem <= 0 or s_rem <= 0)` (`allowed = not limit_reached`) dengan `source = "codex-headers"`.
- Saat cache dibaca ([`load_cached_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L866-L876)), [`_refresh_window_countdowns`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L315-L329) menghitung ulang `reset_after_seconds = max(0, reset_at - now)`. Saat disimpan via [`save_cached_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L878-L912), data juga disinkronkan ke `quota_tracker` lewat `sync_codex_quota_from_byom`.

#### B. Jalur Tracker Terpadu (`src/frostbyte/quota_tracker.py`)
- [`extract_codex_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1195-L1360) menormalisasi payload `wham/usage` maupun WebSocket `rateLimits` (`rate_limit` / `rateLimits`, `code_review_rate_limit`, `additional_rate_limits`), serta fallback ke header HTTP via [`_extract_codex_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1139-L1192) (memakai `x-codex-{slot}-used-percent`, `x-codex-{slot}-window-minutes`, `x-codex-{slot}-reset-at`, `x-codex-{slot}-reset-after-seconds`, `x-codex-plan-type`, dan `x-codex-credits-*`). Jika `body` sudah menghasilkan `groups`, maka `groups` dari `headers` tidak menimpa `groups` dari `body`.
- Pembentukan bucket dilakukan oleh [`_build_codex_window_bucket`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1047-L1111) (pembulatan 1 desimal `used_pct` & `remaining_pct`) bersama:
  - [`_classify_codex_window`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1029-L1044): `window_seconds <= 21600.0` (≤ 6 jam) diklasifikasikan `"5h"` (`"5-Hour Window"`); `window_seconds >= 172800.0` (≥ 2 hari) → `"1w"` (`"1-Week Window"`); lainnya `"other"`; jika durasi tidak ada, fallback ke `slot_name` (`"primary"` → `"5h"`, `"secondary"` → `"1w"`).
  - [`_normalize_codex_reset_at`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1007-L1026): menerima epoch (`> 1_000_000_000`), string RFC3339, atau `now_dt + timedelta(seconds=reset_after_seconds)`.
- [`sync_codex_quota_from_byom`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1420-L1500) (`_sync_codex_quota_from_byom_locked`) mengonversi `byom_quota` ke format `{"rate_limit": {"primary_window": ..., "secondary_window": ...}}`, memanggil `extract_codex_quota`, dan menyimpannya via `merge_quota_state` sambil menjaga *strict monotonic freshness* (menolak pembaruan yang `fetched_at`-nya lebih lama daripada `updated_at` yang sudah tersimpan pada tier yang sama).
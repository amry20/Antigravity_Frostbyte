Alur autentikasi OAuth ChatGPT Codex dan pelacakan kuotanya berpusat di [chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py), dengan integrasi pembaruan header live dari [gateway.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py) dan sinkronisasi state kuota ke [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py).

---

### 1. Pembuatan Pasangan PKCE & Alur OAuth Browser
* **Helper encoding & generator PKCE:**
  * [`_b64url_no_pad`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L110-L111) mengenkode `bytes` menjadi Base64 URL-safe tanpa padding `=`.
  * [`make_pkce_pair`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L114-L118) membuat `verifier` dari 32 byte acak kriptografis (`secrets.token_bytes(32)`) yang di-encode dengan `_b64url_no_pad`, lalu menghitung `challenge` sebagai SHA-256 dari `verifier` (ASCII) yang juga di-encode Base64URL tanpa padding (`S256`).
* **Alur login browser di [`ChatGPTAuthManager.start_browser_login`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1096-L1243):**
  1. Memvalidasi dan menemukan endpoint OIDC (`authorization_endpoint`, `token_endpoint`) lewat [`_discover_oidc_endpoints`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L491-L510) terhadap `DEFAULT_OPENAI_ISSUER` (`https://auth.openai.com`) yang dijaga oleh [`_approved_endpoint`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L102-L107).
  2. Memanggil `make_pkce_pair()` untuk mendapatkan `(verifier, challenge)` dan membuat `state` acak 24 byte via `_b64url_no_pad(secrets.token_bytes(24))`.
  3. Menyusun `login_url` dengan parameter `client_id=CODEX_OAUTH_CLIENT_ID` (`app_EMoamEEZ73f0CkXaXp7hrann`), `response_type="code"`, `redirect_uri=CODEX_REDIRECT_URI` (`http://localhost:1455/auth/callback`), `scope="openid profile email offline_access"`, `state`, `code_challenge_method="S256"`, `code_challenge=challenge`, `id_token_add_organizations="true"`, `codex_cli_simplified_flow="true"`, dan `originator=CODEX_ORIGINATOR` (`codex_cli_rs`).
  4. Menjalankan `ThreadingHTTPServer` lokal pada `127.0.0.1:1455` (`_CallbackHandler`) di thread daemon `_serve_until_done`.
  5. Saat callback `GET /auth/callback` diterima ([`_CallbackHandler.do_GET`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1142-L1205)), handler memvalidasi `code` dan mencocokkan `state` secara constant-time (`secrets.compare_digest(cb_state, state)`), lalu menukar `code` ke `token_ep` lewat [`_post_form_json`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L513-L535) dengan `grant_type="authorization_code"` dan `code_verifier=verifier`.

---

### 2. Penguncian Penyimpanan Akun Lintas Proses
* **Mekanisme lock dua lapis di [`_account_store_lock`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L64-L99):**
  1. **Intra-proses (antar-thread & reentrant):** Path file dinormalisasi (`os.path.normcase(str(path.resolve()))`) sebagai kunci pada registry global `_STORE_LOCKS` yang dilindungi `_STORE_LOCKS_GUARD` (`threading.Lock`), lalu mengambil `threading.RLock()` per file.
  2. **Lintas-proses (advisory file lock):** Membuka file sidecar `<store_path>.lock` (`byom_chatgpt_auth.json.lock`) dalam mode `"a+b"` dan menolak symlink (`lock_path.is_symlink()`).
     * **Windows (`os.name == "nt"`):** Jika ukuran file 0, menulis 1 byte `\0` lalu `flush()`, seek ke byte 0, dan melakukan lock blocking 1 byte dengan `msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)` (dilepas dengan `LK_UNLCK` di blok `finally`).
     * **POSIX (`os.name == "posix"`):** Menggunakan `fcntl.flock(fh.fileno(), fcntl.LOCK_EX)` dan melepasnya dengan `LOCK_UN` di `finally`.
     * File `.lock` sengaja tidak pernah dihapus agar proses yang menunggu tetap mengacu pada inode yang sama.
* **Penulisan atomik & sinkronisasi rotasi token:**
  * [`ChatGPTAuthManager._save_pool_doc_unlocked`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L597-L625) menulis JSON ke file sementara (`tempfile.mkstemp`) di direktori yang sama, lalu mengganti `byom_chatgpt_auth.json` via `os.replace` (dengan retry hingga 4 kali untuk Windows `PermissionError` winerror `5`, `32`, `33`) serta mengatur izin `0o600`.
  * `_account_store_lock(self.store_path)` membungkus `set_pool_mode`, `save_account`, `select_account`, `mark_account_cooldown`, `set_account_enabled`, `reorder_accounts`, `reset_account_cooldown`, `remove_account`, `logout`, dan [`get_valid_token_with_account`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1036-L1094).
  * Khusus di `get_valid_token_with_account`, akun dibaca sebelum lock (`observed`), lalu dibaca ulang di dalam `_account_store_lock`. Jika `force_refresh=True` tetapi isi akun di disk sudah berbeda dari `observed` (menandakan proses/instance lain baru saja merotasi token), `force_refresh` dibatalkan (`False`); bila tetap kedaluwarsa (`now_ms + CLOCK_SKEW_MS >= acc.expires_at_ms`, dengan `CLOCK_SKEW_MS` 5 menit), refresh token dijalankan di bawah lock dan disimpan via [`_save_account_unlocked`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L667-L690).
  * *(Untuk cache kuota terpisah `byom_chatgpt_quota.json` dan state kuota Codex, penguncian lintas-proses memakai [`file_flock`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/collab_blackboard.py#L87-L131).)*

---

### 3. Ekstraksi Metadata dari Token JWT
* **Dekoder klaim di [`extract_openai_jwt_claims`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L121-L148):**
  * Memecah token menjadi 3 bagian (`header.payload.signature`) tanpa verifikasi kriptografis, menambahkan padding `=` pada segmen payload (`parts[1]`), melakukan `base64.urlsafe_b64decode`, lalu mem-parse JSON.
  * Mengambil dua namespace klaim OpenAI: `https://api.openai.com/auth` (`auth_ns`) dan `https://api.openai.com/profile` (`profile_ns`), lalu mengekstrak:
    * `sub`: `doc.get("sub")`
    * `email`: `doc.get("email")` atau `profile_ns.get("email")`
    * `name`: `doc.get("name")` atau `profile_ns.get("name")`
    * `chatgpt_account_id`: `auth_ns.get("chatgpt_account_id")`
    * `plan_type`: `auth_ns.get("chatgpt_plan_type")`
    * `exp`: `int(doc.get("exp") or 0)`
* **Pembuatan objek akun di [`ChatGPTAuthManager._build_account_from_tokens`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L944-L981):**
  * Memanggil `extract_openai_jwt_claims` pada `access_token` dan `id_token` (prioritas klaim `access_token`, fallback ke `id_token`; untuk `chatgpt_account_id`, parameter eksplisit `account_id` diprioritaskan).
  * Menghitung `expires_at_ms` dari `exp` JWT (`exp_unix * 1000`), atau fallback ke `now_ms + expires_in * 1000`, atau default `55` menit (`now_ms + 55 * 60 * 1000`).
  * Membentuk ID akun deterministik `chatgpt-codex-<10 hex SHA-256>` dari `subject or cgpt_acc or email or access_token`.

---

### 4. Perhitungan Kuota 5-Jam dan Mingguan

#### Inti Kalkulasi Jendela Kuota ([`_build_quota_window`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L172-L211))
Baik jalur payload maupun header memakai `_build_quota_window`:
* `used_percent`: di-clamp ke `[0.0, 100.0]` dan dibulatkan 2 desimal.
* `remaining_percent`: `round(max(0.0, 100.0 - used_pct), 2)` serta `remaining_fraction = round(rem_pct / 100.0, 4)`.
* `reset_at` & `reset_after_seconds`: saling diturunkan terhadap `now_ts` (jika hanya `reset_at` yang ada → `reset_after = max(0, reset_at - now_ts)`; jika hanya `reset_after_seconds` → `reset_at = now_ts + reset_after`), ditambah format UTC ISO-8601 via [`_epoch_to_iso_utc`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L163-L169).
* **Penentuan label (`5-Hour` vs `Weekly`):** Jika `limit_window_seconds >= 86400 * 5` (≥ 5 hari) → `"Weekly"`; jika `0 < limit_window_seconds <= 86400` → `f"{max(1, round(win_sec / 3600))}-Hour"` (18.000 detik → `"5-Hour"`); selain itu memakai `default_label`.

#### A. Dari Payload Endpoint Usage (`wham/usage`)
* [`ChatGPTAuthManager.fetch_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1274-L1319) mengirim `GET` ke `DEFAULT_CHATGPT_USAGE_URL` (`https://chatgpt.com/backend-api/wham/usage`) dengan Bearer token dan header Codex dari [`apply_codex_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L151-L160) (memakai cache `byom_chatgpt_quota.json` selama `< 60.0` detik jika `force=False`, dan auto-refresh token satu kali saat HTTP `401`).
* [`parse_chatgpt_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L214-L237) memetakan objek `rate_limit`:
  * `rate_limit.primary_window` → `primary` (`default_label="5-Hour"`).
  * `rate_limit.secondary_window` → `secondary` (`default_label="Weekly"`).
  * Mengambil pula `allowed`, `limit_reached`, `email`, `plan_type`, dan `credits`, dengan `source="wham/usage"`.
* Saat cache dibaca kembali lewat [`load_cached_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L866-L876), [`_refresh_window_countdowns`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L315-L329) menghitung ulang `reset_after_seconds = max(0, reset_at - now)` terhadap waktu saat ini.

#### B. Dari Header Respons Live
* Pada jalur proxy BYOM di [gateway.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L1112-L1116), setiap respons dari backend Codex memanggil [`ChatGPTAuthManager.update_quota_from_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L913-L921).
* Fungsi tersebut memuat cache kuota sebelumnya (`existing = self.load_cached_quota()`) dan memanggil [`parse_codex_quota_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L240-L312):
  * Menyaring header berawalan `x-codex-` (case-insensitive), lalu lewat helper internal `_from_prefix` memproses `primary` (`"5-Hour"`) dan `secondary` (`"Weekly"`):
    * `x-codex-{prefix}-used-percent` → `used_percent` (wajib ada)
    * `x-codex-{prefix}-window-minutes` → `limit_window_seconds = int(float(win_min) * 60)`
    * `x-codex-{prefix}-reset-after-seconds` → `reset_after_seconds`
    * `x-codex-{prefix}-reset-at` → `reset_at`
  * Hasil `_build_quota_window` digabungkan secara parsial ke `existing` (hanya mengganti slot `primary` / `secondary` yang muncul di header), lalu menghitung ulang `limit_reached = (p_rem <= 0 or s_rem <= 0)`, `allowed = not limit_reached`, `fetched_at = now`, dan `source = "codex-headers"`.
* Hasilnya disimpan lewat [`save_cached_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L878-L912) (yang menolak pembaruan dengan `fetched_at` lebih tua untuk akun/plan yang sama).

#### C. Sinkronisasi ke Tracker Kuota Utama
* Setelah menyimpan `byom_chatgpt_quota.json`, `save_cached_quota` memanggil [`sync_codex_quota_from_byom`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1420-L1500) (di bawah lock [`file_flock`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/collab_blackboard.py#L87-L131) milik tracker Codex).
* [`_sync_codex_quota_from_byom_locked`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1431-L1500) menjaga monotonic freshness terhadap `updated_at`, mengonversi `primary`/`secondary` menjadi format `rate_limit`, lalu memanggil [`extract_codex_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1195-L1360) → [`_build_codex_window_bucket`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1047-L1111) dan [`_classify_codex_window`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1029-L1044) untuk memetakan jendela ke `"5h"` (`window_seconds <= 21600.0` atau slot `primary`) dan `"1w"` (`window_seconds >= 172800.0` atau slot `secondary`). Di modul yang sama juga tersedia [`_extract_codex_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1139-L1192) untuk mem-parse header `x-codex-*` secara langsung pada jalur tracker/MITM.
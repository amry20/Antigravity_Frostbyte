Berdasarkan kode aktual pada repo ini, alur autentikasi OAuth ChatGPT Codex serta pelacakan kuotanya berpusat di [chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py), dengan integrasi ke [gateway.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py), [collab_blackboard.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/collab_blackboard.py), dan [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py).

---

### 1. Pembuatan Pasangan PKCE & Alur OAuth Browser
Implementasi berada di [chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py):

- **Encoding Base64url tanpa padding** — [`_b64url_no_pad`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L110-L111) menggunakan `base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")`.
- **Generasi PKCE** — [`make_pkce_pair`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L114-L118):
  - `verifier`: 32 byte acak dari `secrets.token_bytes(32)` yang di-encode via `_b64url_no_pad`.
  - `challenge`: hash `hashlib.sha256(verifier.encode("ascii")).digest()` yang juga di-encode via `_b64url_no_pad` (metode `S256`).
- **Orkestrasi Login Browser** — [`ChatGPTAuthManager.start_browser_login`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1096-L1243):
  1. Memanggil [`_discover_oidc_endpoints`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L491-L510) terhadap `https://auth.openai.com/.well-known/openid-configuration` (divalidasi dengan [`_approved_endpoint`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L102-L107), fallback ke `/oauth/authorize` dan `/oauth/token`).
  2. Menghasilkan `(verifier, challenge)` dan `state` acak (`_b64url_no_pad(secrets.token_bytes(24))`), lalu menyusun URL otorisasi dengan `client_id=CODEX_OAUTH_CLIENT_ID`, `redirect_uri="http://localhost:1455/auth/callback"`, `scope="openid profile email offline_access"`, `code_challenge_method="S256"`, `code_challenge=challenge`, serta parameter Codex (`id_token_add_organizations=true`, `codex_cli_simplified_flow=true`, `originator="codex_cli_rs"`).
  3. Menjalankan `ThreadingHTTPServer` di `127.0.0.1:1455` dengan [`_CallbackHandler.do_GET`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1142-L1205) yang memvalidasi `state` secara constant-time (`secrets.compare_digest`), menukar `code` + `code_verifier` di `token_ep` melalui [`_post_form_json`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L513-L535) (`grant_type="authorization_code"`), membangun akun via `_build_account_from_tokens`, lalu menyimpannya dengan `save_account`.

---

### 2. Penguncian Penyimpanan Akun Lintas Proses
Penguncian penyimpanan pool akun (`byom_chatgpt_auth.json`) ditangani oleh [`_account_store_lock`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L64-L99) di [chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py):

- **Sinkronisasi dua tingkat (intra-proses + lintas proses)**:
  1. **Intra-proses**: Mengambil `threading.RLock()` per path terkanonisasi (`os.path.normcase(str(path.resolve()))`) dari kamus `_STORE_LOCKS` yang dilindungi `_STORE_LOCKS_GUARD`.
  2. **Lintas proses**: Membuka file lock sidecar `path.with_suffix(path.suffix + ".lock")` dengan mode `"a+b"` (menolak symlink dengan `ValueError`), dan **tidak pernah melakukan `unlink`** pada file lock tersebut agar semua proses waiter tetap menunjuk inode yang sama:
     - **Windows (`os.name == "nt"`)**: memastikan file lock minimal berukuran 1 byte (`\0`), lalu mengunci 1 byte pada offset `0` dengan `msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)` dan melepasnya via `msvcrt.LK_UNLCK`.
     - **POSIX (`os.name == "posix"`)**: menggunakan `fcntl.flock(fh.fileno(), fcntl.LOCK_EX)` dan melepasnya via `fcntl.LOCK_UN`.
- **Penulisan atomik**: [`ChatGPTAuthManager._save_pool_doc_unlocked`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L597-L625) menulis ke file sementara (`tempfile.mkstemp`), mengganti target lewat `os.replace` (dengan 4x retry untuk `PermissionError` WinError `{5, 32, 33}` di Windows), lalu mengatur izin `0o600`.
- **Titik pemakaian & proteksi rotasi token**: `_account_store_lock` membungkus `set_pool_mode`, `save_account`, `select_account`, `mark_account_cooldown`, `set_account_enabled`, `reorder_accounts`, `reset_account_cooldown`, `remove_account`, `logout`, dan [`get_valid_token_with_account`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1036-L1094). Pada `get_valid_token_with_account`, state akun dibaca sebelum dan sesudah memperoleh lock; jika `force_refresh=True` tetapi akun pada disk sudah berubah (artinya proses/instance lain baru saja me-refresh token), `force_refresh` dibatalkan agar tidak memicu refresh ganda.
- **Lock cache kuota**: Untuk file kuota (`byom_chatgpt_quota.json` dan state Codex), [`save_cached_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L878-L912) dan [`sync_codex_quota_from_byom`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1420-L1429) memakai [`file_flock`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/collab_blackboard.py#L87-L131) di [collab_blackboard.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/collab_blackboard.py), yang juga mengombinasikan `RLock` reentrant per-thread dengan file lock eksklusif lintas proses.

---

### 3. Ekstraksi Metadata dari Token JWT
Ditangani oleh [`extract_openai_jwt_claims`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L121-L148) dan [`ChatGPTAuthManager._build_account_from_tokens`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L944-L981) di [chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py):

- **`extract_openai_jwt_claims(token)`**:
  - Memecah JWT dengan `split(".")`; jika jumlah segmen bukan 3, mengembalikan `{}`.
  - Mengambil segmen payload (`parts[1]`), menambahkan padding `"="` agar panjangnya kelipatan 4, men-decode via `base64.urlsafe_b64decode`, lalu mem-parse JSON (tanpa verifikasi signature, khusus pembacaan metadata).
  - Mengekstrak klaim standar (`sub`, `email`, `name`, `exp`) serta klaim di namespace khusus OpenAI:
    - `https://api.openai.com/auth`: `chatgpt_account_id` dan `chatgpt_plan_type` (dikembalikan sebagai `plan_type`).
    - `https://api.openai.com/profile`: fallback untuk `email` dan `name` bila tidak ada di top-level payload.
- **`_build_account_from_tokens(...)`**:
  - Menjalankan `extract_openai_jwt_claims` pada `access_token` dan `id_token` (klaim `access_token` diprioritaskan, fallback ke `id_token`; khusus `chatgpt_account_id`, parameter eksplisit `account_id` didahulukan).
  - Menghitung `expires_at_ms`: memakai `exp * 1000` jika tersedia, atau `now_ms + expires_in * 1000`, atau fallback 55 menit.
  - Membentuk ID akun deterministik `chatgpt-codex-<sha256[:10]>` dari `subject or cgpt_acc or email or access_token`.

---

### 4. Perhitungan Kuota 5-Jam dan Mingguan
Perhitungan dilakukan di dua modul yang saling tersinkronisasi:

#### A. Modul BYOM Auth ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py))
- **Normalisasi window bersama — [`_build_quota_window`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L172-L211)**:
  - Meng-clamp `used_percent` ke `[0.0, 100.0]`.
  - Menghitung `remaining_percent = round(max(0.0, 100.0 - used_pct), 2)` dan `remaining_fraction = round(rem_pct / 100.0, 4)`.
  - Menyelaraskan `reset_at` (epoch detik) dan `reset_after_seconds` terhadap `now_ts` (jika hanya salah satu yang ada, yang lain dihitung dari selisih/penjumlahan `now_ts`) serta memformat `reset_time_iso` lewat `_epoch_to_iso_utc`.
  - Menentukan `label`: `win_sec >= 86400 * 5` → `"Weekly"`; `0 < win_sec <= 86400` → `f"{max(1, round(win_sec / 3600))}-Hour"`; selain itu memakai `default_label` (`"5-Hour"` atau `"Weekly"`).
- **Dari payload endpoint usage — [`ChatGPTAuthManager.fetch_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1274-L1319) & [`parse_chatgpt_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L214-L237)**:
  - `fetch_quota` mengecek cache `byom_chatgpt_quota.json` terlebih dahulu (jika `not force` dan umur `< max_age_sec`, mengembalikan cache dengan countdown yang dihitung ulang via [`_refresh_window_countdowns`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L315-L329)).
  - Bila perlu fetch, mengirim `GET https://chatgpt.com/backend-api/wham/usage` dengan token valid + [`apply_codex_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L151-L160) (auto-retry 1x dengan `force_refresh=True` jika HTTP 401).
  - `parse_chatgpt_quota` mengambil `doc["rate_limit"]["primary_window"]` (`default_label="5-Hour"`) dan `doc["rate_limit"]["secondary_window"]` (`default_label="Weekly"`) melalui `_build_quota_window`, lalu menyertakan `allowed`, `limit_reached`, `email`, `plan_type`, dan `credits`.
- **Dari header respons live — [`parse_codex_quota_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L240-L312) & [`ChatGPTAuthManager.update_quota_from_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L913-L921)**:
  - Dipanggil langsung saat gateway menerima respons upstream Codex di [`gateway.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L1112-L1116).
  - `parse_codex_quota_headers` mengumpulkan header berawalan `x-codex-` (case-insensitive) untuk slot `primary` (`"5-Hour"`) dan `secondary` (`"Weekly"`):
    - `x-codex-{prefix}-used-percent` → `used_percent` (wajib ada untuk membangun window).
    - `x-codex-{prefix}-window-minutes` → dikonversi ke `limit_window_seconds = int(float(win_min) * 60)`.
    - `x-codex-{prefix}-reset-after-seconds` → `reset_after_seconds`.
    - `x-codex-{prefix}-reset-at` → `reset_at`.
  - Membangun masing-masing window dengan `_build_quota_window`, menggabungkannya (`merge`) di atas cache `existing` (agar metadata seperti `email`, `plan_type`, `credits`, atau slot yang tidak dikirim tetap terjaga), menghitung ulang `limit_reached = bool(p_rem <= 0 or s_rem <= 0)` dan `allowed = not limit_reached`, lalu menandai `source="codex-headers"` dan menyimpan via `save_cached_quota`.

#### B. Normalisasi & State Terpadu ([quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py))
- [`extract_codex_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1195-L1360): menormalisasi payload REST WHAM (`rate_limit.primary_window`/`secondary_window`), WebSocket (`rateLimits.primary`/`secondary`), `code_review_rate_limit`, `additional_rate_limits`, serta header `x-codex-*` melalui [`_extract_codex_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1139-L1192) (termasuk `x-codex-plan-type` dan `x-codex-credits-*`).
- [`_build_codex_window_bucket`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1047-L1111): membulatkan `used_pct` dan `rem_pct` (`100.0 - used_pct`) ke 1 desimal, menormalisasi `reset_at` ke ISO UTC lewat [`_normalize_codex_reset_at`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1007-L1026), dan mengklasifikasikan window lewat [`_classify_codex_window`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1029-L1044):
  - `window_seconds <= 21600.0` (<= 6 jam) → `"5h"` (`"5-Hour Window"`).
  - `window_seconds >= 172800.0` (>= 2 hari) → `"1w"` (`"1-Week Window"`).
  - Jika `window_seconds` tidak tersedia, fallback ke `slot_name`: `"primary"` → `"5h"`, `"secondary"` → `"1w"`.
- [`sync_codex_quota_from_byom`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1420-L1500) (dipanggil oleh `ChatGPTAuthManager.save_cached_quota`): mengonversi snapshot BYOM menjadi struktur `rate_limit`, menegakkan *strict monotonic freshness* (menolak snapshot yang `fetched_at`-nya lebih lama dari `updated_at` state yang sudah tersimpan pada tier yang sama), lalu menggabungkan dan menyimpannya ke state kuota Codex.
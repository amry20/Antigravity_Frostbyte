Berdasarkan kode aktual di repositori ini (terutama di [chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py)), berikut penjelasan teknis untuk keempat mekanisme tersebut.

---

### 1. Alur OAuth & Pembuatan Pasangan PKCE

- **Konstanta & validasi endpoint**:
  - Konfigurasi klien Codex didefinisikan di [chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L48-L57): `CODEX_OAUTH_CLIENT_ID` (`"app_EMoamEEZ73f0CkXaXp7hrann"`), `CODEX_CALLBACK_HOST` (`"127.0.0.1"`), `CODEX_CALLBACK_PORT` (`1455`), `CODEX_REDIRECT_URI` (`"http://localhost:1455/auth/callback"`), `DEFAULT_OPENAI_ISSUER` (`"https://auth.openai.com"`), dan `CLOCK_SKEW_MS` (`5 * 60 * 1000`).
  - `_discover_oidc_endpoints()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L491-L510)) mengambil `/.well-known/openid-configuration` (fallback ke `/oauth/authorize` dan `/oauth/token`) dan memvalidasi URL melalui `_approved_endpoint()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L102-L107)) agar hanya menerima HTTPS dengan host dan path resmi.
- **Pembuatan pasangan PKCE**:
  - `_b64url_no_pad()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L110-L111)) melakukan encode Base64 URL-safe tanpa karakter padding `=`.
  - `make_pkce_pair()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L114-L118)):
    1. Membuat `verifier = _b64url_no_pad(secrets.token_bytes(32))` (32 byte acak kriptografis).
    2. Menghitung `challenge = _b64url_no_pad(hashlib.sha256(verifier.encode("ascii")).digest())` (metode `S256`).
- **Alur browser login & penukaran token**:
  - `ChatGPTAuthManager.start_browser_login()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1096-L1243)):
    1. Memastikan tidak ada sesi login aktif via `self._lock`.
    2. Menghasilkan `(verifier, challenge)` dari `make_pkce_pair()` serta `state = _b64url_no_pad(secrets.token_bytes(24))`.
    3. Menyusun `login_url` dengan parameter `client_id`, `response_type="code"`, `redirect_uri`, `scope="openid profile email offline_access"`, `state`, `code_challenge_method="S256"`, `code_challenge`, `id_token_add_organizations="true"`, `codex_cli_simplified_flow="true"`, dan `originator="codex_cli_rs"`.
    4. Menjalankan `ThreadingHTTPServer` lokal pada `127.0.0.1:1455` di thread daemon (`_serve_until_done`) dan membuka browser.
    5. Pada `_CallbackHandler.do_GET()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1142-L1205)): memvalidasi path `/auth/callback`, memverifikasi `state` secara constant-time lewat `secrets.compare_digest(cb_state, state)`, lalu mengirim `POST application/x-www-form-urlencoded` lewat `_post_form_json()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L513-L535)) ke `token_ep` dengan `grant_type="authorization_code"`, `code`, dan `code_verifier`.
    6. Respons token diubah menjadi `ChatGPTAccount` via `_build_account_from_tokens()`, disimpan dengan `save_account()`, lalu secara best-effort mengambil daftar model (`fetch_models()` + `sync_chatgpt_provider_models()`).
- **Refresh token otomatis**:
  - `ChatGPTAuthManager.get_valid_token_with_account()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1036-L1094)) memicu refresh saat `force_refresh=True` atau `now_ms + CLOCK_SKEW_MS >= acc.expires_at_ms` (5 menit sebelum kedaluwarsa) menggunakan `grant_type="refresh_token"`.

---

### 2. Penguncian Penyimpanan Akun Lintas Proses

- **Lock dua lapis (`_account_store_lock`)**:
  - Diimplementasikan pada `_account_store_lock(path: Path)` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L64-L99)):
    1. **Intra-process (thread-safe reentrant)**: memakai registry global `_STORE_LOCKS` yang dijaga `_STORE_LOCKS_GUARD = threading.Lock()`. Key dinormalisasi dengan `os.path.normcase(str(path.resolve()))` untuk mengambil `threading.RLock()`.
    2. **Cross-process (advisory file lock)**: membuka file lock sidecar persisten `byom_chatgpt_auth.json.lock` (`path.with_suffix(path.suffix + ".lock")`) dalam mode `"a+b"`. Jika `lock_path.is_symlink()`, fungsi gagal tertutup (`ValueError`). File lock tidak pernah di-unlink agar semua proses waiter berbagi inode yang sama.
       - **Windows (`os.name == "nt"`)**: memastikan file minimal berisi 1 byte (`\0`), `fh.seek(0)`, mengunci dengan `msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)`, dan melepasnya dengan `msvcrt.LK_UNLCK` di blok `finally`.
       - **POSIX (`os.name == "posix"`)**: mengunci dengan `fcntl.flock(fh.fileno(), fcntl.LOCK_EX)` dan melepas dengan `fcntl.LOCK_UN`.
- **Cakupan & penulisan atomik**:
  - `_account_store_lock(self.store_path)` membungkus seluruh operasi mutasi pool akun: `set_pool_mode`, `save_account`, `select_account`, `mark_account_cooldown`, `set_account_enabled`, `reorder_accounts`, `reset_account_cooldown`, `remove_account`, `logout`, dan `get_valid_token_with_account`.
  - `_save_pool_doc_unlocked()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L597-L625)) menolak symlink pada `store_path`, menulis ke file sementara via `tempfile.mkstemp(...)`, lalu menukarnya secara atomik dengan `os.replace()` (dengan hingga 4 percobaan ulang jika Windows melempar `PermissionError` kode `5/32/33`) dan mengatur mode `0o600`.
- **Penghindaran double-refresh lintas proses**:
  - Di `get_valid_token_with_account()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1050-L1055)), akun dibaca sebelum mengambil lock (`observed`), lalu dibaca ulang di dalam `_account_store_lock` (`acc`). Jika `force_refresh=True` tetapi `acc.to_dict() != observed.to_dict()`, berarti proses lain baru saja merotasi token, sehingga `force_refresh` dibatalkan (`False`).
- **Catatan lock untuk cache kuota**:
  - `save_cached_quota()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L878-L912)) menggunakan `file_flock()` dari [collab_blackboard.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/collab_blackboard.py#L87-L131) pada `byom_chatgpt_quota.json.lock` (juga mengombinasikan `RLock` intra-process + file lock lintas proses) dan menolak penulisan jika timestamp baru lebih lama dari yang tersimpan (`new_ts < ex_ts`) untuk akun/plan yang sama.

---

### 3. Ekstraksi Metadata dari Token JWT

- **`extract_openai_jwt_claims(token)`** ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L121-L148)):
  - Memecah JWT menjadi 3 segmen (`header.payload.signature`) via `.split(".")`; mengembalikan `{}` jika tidak valid.
  - Menambahkan padding `=` kelipatan 4 pada segmen kedua (`parts[1]`), melakukan `base64.urlsafe_b64decode`, lalu mem-parse JSON payload (khusus pembacaan metadata tanpa verifikasi tanda tangan).
  - Mengambil dua namespace klaim OpenAI: `auth_ns = doc.get("https://api.openai.com/auth") or {}` dan `profile_ns = doc.get("https://api.openai.com/profile") or {}`.
  - Menghasilkan dictionary berisi:
    - `sub`: `doc.get("sub")`
    - `email`: `doc.get("email") or profile_ns.get("email")`
    - `name`: `doc.get("name") or profile_ns.get("name")`
    - `chatgpt_account_id`: `auth_ns.get("chatgpt_account_id")`
    - `plan_type`: `auth_ns.get("chatgpt_plan_type")`
    - `exp`: `int(doc.get("exp") or 0)`
- **Penggabungan klaim di `_build_account_from_tokens()`** ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L944-L981)):
  - Memanggil `extract_openai_jwt_claims()` pada `access_token` dan `id_token`; nilai dari `access_token` diprioritaskan dengan fallback ke `id_token` (kecuali `chatgpt_account_id` yang lebih memprioritaskan argumen eksplisit `account_id` bila tersedia).
  - Menghitung `expires_at_ms`: memakai `exp * 1000` jika `exp > 0`; jika tidak, `now_ms + expires_in * 1000`; jika keduanya kosong, fallback ke `now_ms + 55 * 60 * 1000` (55 menit).
  - Membuat `id` akun deterministik `chatgpt-codex-<10-hex>` dari hash SHA-256 atas `subject or cgpt_acc or email or access_token`.

---

### 4. Perhitungan Kuota 5-Jam dan Mingguan

#### A. Normalisasi Jendela Bersama (`_build_quota_window`)
Fungsi `_build_quota_window()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L172-L211)) menjadi inti perhitungan baik untuk payload endpoint maupun header live:
- **Persentase pakai & sisa**:
  - `used_percent` di-clamp ke `[0.0, 100.0]`.
  - `remaining_percent = round(max(0.0, 100.0 - used_pct), 2)`.
  - `remaining_fraction = round(rem_pct / 100.0, 4)`.
- **Waktu reset (`reset_at` & `reset_after_seconds`)**:
  - Jika hanya `reset_at > 0` tersedia: `reset_after_seconds = max(0, reset_at - now_ts)`.
  - Jika hanya `reset_after_seconds > 0` tersedia: `reset_at = now_ts + reset_after_seconds`.
  - `reset_time_iso` diformat ke UTC ISO-8601 oleh `_epoch_to_iso_utc()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L163-L169)).
- **Penentuan label window (`limit_window_seconds`)**:
  - Jika `win_sec >= 86400 * 5` (≥ 5 hari) → `"Weekly"`.
  - Jika `0 < win_sec <= 86400` → `f"{max(1, round(win_sec / 3600))}-Hour"` (mis. `18000` detik menjadi `"5-Hour"`).
  - Jika tidak ada/0 → memakai `default_label` (`"5-Hour"` untuk `primary`, `"Weekly"` untuk `secondary`).

#### B. Dari Payload Endpoint Usage (`fetch_quota` & `parse_chatgpt_quota`)
- `ChatGPTAuthManager.fetch_quota()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1274-L1319)) mengirim `GET` ke `DEFAULT_CHATGPT_USAGE_URL` (`https://chatgpt.com/backend-api/wham/usage`) dengan header `apply_codex_headers()` (`originator`, `User-Agent`, `version`, `ChatGPT-Account-ID`). Jika tidak `force`, ia memakai cache di `byom_chatgpt_quota.json` selama umur `< max_age_sec`. Bila mendapat HTTP `401`, ia memaksa refresh token (`force_refresh=True`) dan mengulang 1 kali.
- `parse_chatgpt_quota(doc)` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L214-L237)) membaca `doc["rate_limit"]`:
  - `primary_window` → `_build_quota_window(..., default_label="5-Hour")`
  - `secondary_window` → `_build_quota_window(..., default_label="Weekly")`
  - Mengembalikan struktur lengkap dengan `source: "wham/usage"`, `email`, `plan_type`, `allowed`, `limit_reached`, dan objek `credits` (`has_credits`, `unlimited`, `balance`).

#### C. Dari Header Respons Live (`update_quota_from_headers` & `parse_codex_quota_headers`)
- Pada gateway BYOM saat menerima respons dari upstream Codex, [gateway.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L1112-L1116) memanggil `ChatGPTAuthManager(state.mitm_dir).update_quota_from_headers(resp.headers)`.
- `ChatGPTAuthManager.update_quota_from_headers()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L913-L921)) memuat cache kuota sebelumnya (`load_cached_quota()`), menggabungkannya via `parse_codex_quota_headers()`, lalu menyimpannya melalui `save_cached_quota()`.
- `parse_codex_quota_headers()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L240-L312)):
  1. Mengumpulkan semua header berawalan `x-codex-` (case-insensitive).
  2. Melalui helper `_from_prefix(prefix, default_label)` untuk `prefix="primary"` (`"5-Hour"`) dan `prefix="secondary"` (`"Weekly"`), memetakan:
     - `x-codex-<prefix>-used-percent` → `used_percent` (wajib ada agar jendela terbentuk)
     - `x-codex-<prefix>-window-minutes` → `limit_window_seconds = int(float(win_min) * 60)`
     - `x-codex-<prefix>-reset-after-seconds` → `reset_after_seconds`
     - `x-codex-<prefix>-reset-at` → `reset_at`
     Lalu meneruskannya ke `_build_quota_window()`.
  3. Melakukan merge ke salinan `existing` (mempertahankan metadata akun/`credits`/window lain jika hanya satu window yang dikirim header).
  4. Menghitung ulang `limit_reached = bool(p_rem <= 0 or s_rem <= 0)` dan `allowed = not base["limit_reached"]`, lalu mengisi `source = "codex-headers"` dan `fetched_at = now`.

#### D. Penyegaran Countdown & Sinkronisasi Global
- Saat dibaca kembali lewat `load_cached_quota()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L866-L876)), `_refresh_window_countdowns()` ([chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L315-L329)) menghitung ulang `reset_after_seconds = max(0, reset_at - now)` terhadap waktu saat ini.
- Setiap kali `save_cached_quota()` berhasil menulis, ia juga memanggil `sync_codex_quota_from_byom()` ([quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1420-L1500)) di bawah `file_flock` dengan penjagaan monotonis (`now_dt < existing_dt` ditolak) agar state kuota Codex di `quota_tracker` tidak mundur akibat respons HTTP yang datang tidak berurutan.
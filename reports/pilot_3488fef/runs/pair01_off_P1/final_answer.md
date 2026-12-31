Alur autentikasi OAuth ChatGPT Codex, penguncian penyimpanan akun, parsing JWT, dan perhitungan kuota 5-jam serta mingguan diimplementasikan terutama di [chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py), dengan integrasi gateway di [gateway.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py) dan sinkronisasi state kuota di [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py) serta [collab_blackboard.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/collab_blackboard.py).

---

### 1. Pembuatan Pasangan PKCE & Alur OAuth Browser

Implementasi berada di [chatgpt_auth.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py):

- **Encoding Base64URL tanpa padding** — [`_b64url_no_pad`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L110-L111): memanggil `base64.urlsafe_b64encode(data)` dan membuang trailing `=`.
- **Pembuatan pasangan PKCE** — [`make_pkce_pair`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L114-L118):
  - `verifier`: 32 byte acak dari `secrets.token_bytes(32)` yang di-encode via `_b64url_no_pad`.
  - `challenge`: digest `hashlib.sha256(verifier.encode("ascii")).digest()` yang di-encode via `_b64url_no_pad` (metode `S256`).
- **Eksekusi alur OAuth** — [`ChatGPTAuthManager.start_browser_login`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1096-L1243):
  1. Menemukan `authorization_endpoint` dan `token_endpoint` melalui [`_discover_oidc_endpoints`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L491-L508) (default `https://auth.openai.com/oauth/authorize` dan `/oauth/token`, divalidasi ketat oleh [`_approved_endpoint`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L102-L107)).
  2. Menghasilkan `verifier, challenge = make_pkce_pair()` serta `state = _b64url_no_pad(secrets.token_bytes(24))`.
  3. Membentuk URL otorisasi dengan `client_id` (`CODEX_OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"`), `redirect_uri` (`http://localhost:1455/auth/callback`), `scope="openid profile email offline_access"`, `code_challenge_method="S256"`, `code_challenge=challenge`, `state`, `id_token_add_organizations="true"`, `codex_cli_simplified_flow="true"`, dan `originator="codex_cli_rs"`.
  4. Menjalankan `ThreadingHTTPServer` lokal di `127.0.0.1:1455` dengan [`_CallbackHandler.do_GET`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1142-L1205). Saat callback masuk ke `/auth/callback`, handler memverifikasi keberadaan `code` dan kecocokan `state` menggunakan `secrets.compare_digest(cb_state, state)`.
  5. Menukar authorization `code` dengan token lewat `_post_form_json` (`grant_type="authorization_code"`, `code`, `client_id`, `code_verifier=verifier`, `redirect_uri`), membangun objek akun lewat [`_build_account_from_tokens`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L944-L981), lalu menyimpannya melalui `save_account`.

---

### 2. Penguncian Penyimpanan Akun Lintas Proses

Ada dua mekanisme lock file yang digunakan:

1. **Lock penyimpanan akun (`byom_chatgpt_auth.json`)** — [`_account_store_lock`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L64-L99):
   - **Intra-proses**: memetakan path yang dinormalisasi (`os.path.normcase(str(path.resolve()))`) ke `threading.RLock()` di dict global `_STORE_LOCKS` (dilindungi `_STORE_LOCKS_GUARD = threading.Lock()`).
   - **Lintas-proses**: membuka file sidecar `<path>.lock` (`path.with_suffix(path.suffix + ".lock")`) dalam mode `"a+b"`. Menolak symlink (`if lock_path.is_symlink(): raise ValueError(...)`) dan tidak pernah menghapus file `.lock` agar semua proses tetap berbagi inode yang sama.
     - **Windows (`os.name == "nt"`)**: jika ukuran file 0 byte, menulis 1 byte `b"\0"` dan `flush()`, lalu mengunci 1 byte pada offset 0 dengan `msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)` dan melepasnya pada blok `finally` dengan `msvcrt.LK_UNLCK`.
     - **POSIX (`os.name == "posix"`)**: menggunakan `fcntl.flock(fh.fileno(), fcntl.LOCK_EX)` dan `fcntl.LOCK_UN`.
   - **Penulisan atomik**: setelah lock diperoleh, [`_save_pool_doc_unlocked`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L597-L625) menulis ke file sementara via `tempfile.mkstemp` di `self.mitm_dir`, lalu mengganti target dengan `os.replace` (dengan retry 4 kali untuk `PermissionError` WinError `{5, 32, 33}` di Windows) dan mencoba `os.chmod(path, 0o600)`.
   - Lock ini membungkus seluruh mutasi pool/token (`set_pool_mode`, `save_account`, `select_account`, `mark_account_cooldown`, `set_account_enabled`, `reorder_accounts`, `reset_account_cooldown`, `remove_account`, `logout`) serta [`get_valid_token_with_account`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1036-L1094) (yang mengecek ulang apakah proses lain sudah merotasi token sebelum melakukan `refresh_token`).

2. **Lock cache kuota (`byom_chatgpt_quota.json` & state `quota_tracker`)** — [`file_flock`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/collab_blackboard.py#L88-L131):
   - Dipakai oleh [`ChatGPTAuthManager.save_cached_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L878-L912) pada `byom_chatgpt_quota.lock` dan oleh [`sync_codex_quota_from_byom`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1420-L1428).
   - Menggabungkan `RLock` ber-timeout per-thread (dengan pelacakan kedalaman reentrancy thread-local `_LOCK_DEPTH_LOCAL`) dan exclusive OS file lock pada file `.lock`.

---

### 3. Ekstraksi Metadata dari Token JWT

Fungsi utama adalah [`extract_openai_jwt_claims`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L121-L148):

- Memecah token berdasarkan `.` (`parts = (token or "").strip().split(".")`); jika bukan 3 segmen, mengembalikan `{}`.
- Mengambil segmen payload (`parts[1]`), menambahkan padding `=` agar panjangnya kelipatan 4, mendekode dengan `base64.urlsafe_b64decode`, lalu mem-parse JSON (hanya membaca payload untuk metadata, tanpa verifikasi signature).
- Membaca dua namespace klaim OpenAI bila ada:
  - `auth_ns = doc.get("https://api.openai.com/auth")`
  - `profile_ns = doc.get("https://api.openai.com/profile")`
- Mengembalikan dictionary metadata:
  - `sub`: `doc.get("sub")`
  - `email`: `doc.get("email") or profile_ns.get("email")`
  - `name`: `doc.get("name") or profile_ns.get("name")`
  - `chatgpt_account_id`: `auth_ns.get("chatgpt_account_id")`
  - `plan_type`: `auth_ns.get("chatgpt_plan_type")`
  - `exp`: `int(doc.get("exp") or 0)`
- Di [`_build_account_from_tokens`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L944-L981), fungsi ini dipanggil untuk `access_token` maupun `id_token` (klaim `access_token` diutamakan, jatuh kembali ke `id_token`; argumen `account_id` eksplisit meng-override `chatgpt_account_id`). `expires_at_ms` dihitung dari `exp * 1000`, atau `now_ms + expires_in * 1000`, atau fallback 55 menit. ID akun pool dibentuk sebagai `chatgpt-codex-<10 char sha256>`.

---

### 4. Perhitungan Kuota 5-Jam dan Mingguan

#### A. Normalisasi Window Umum (`_build_quota_window`)
[`_build_quota_window`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L172-L211) dipakai bersama oleh parser payload usage maupun parser header live:
- Membaca `used_percent`, meng-clamp ke rentang `[0.0, 100.0]`.
- Menghitung `remaining_percent = round(max(0.0, 100.0 - used_pct), 2)` dan `remaining_fraction = round(rem_pct / 100.0, 4)`.
- Menyelaraskan `reset_at` dan `reset_after_seconds`: jika hanya `reset_at` yang tersedia maka `reset_after = max(0, reset_at - now_ts)`; jika hanya `reset_after_seconds` yang tersedia maka `reset_at = now_ts + reset_after`. `reset_time_iso` dihasilkan oleh [`_epoch_to_iso_utc`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L163-L169).
- Menentukan `label` dari `limit_window_seconds`:
  - `>= 86400 * 5` (≥ 5 hari) → `"Weekly"`
  - `0 < win_sec <= 86400` → `f"{max(1, round(win_sec / 3600))}-Hour"` (mis. `18000` detik → `"5-Hour"`)
  - selain itu → `default_label`.

#### B. Dari Payload Endpoint Usage (`/backend-api/wham/usage`)
- [`ChatGPTAuthManager.fetch_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L1274-L1319) mengambil token valid, mengirim `GET` ke `https://chatgpt.com/backend-api/wham/usage` dengan header Codex dari [`apply_codex_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L151-L160) (melakukan refresh paksa sekali jika mendapat HTTP `401`), atau mengembalikan cache jika `!force` dan umur cache `< max_age_sec`.
- [`parse_chatgpt_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L214-L237) membaca objek `doc["rate_limit"]`:
  - `rate_limit.primary_window` → diparsing via `_build_quota_window(..., default_label="5-Hour")` sebagai `primary`.
  - `rate_limit.secondary_window` → diparsing via `_build_quota_window(..., default_label="Weekly")` sebagai `secondary`.
  - Menyertakan `source="wham/usage"`, `email`, `plan_type`, `allowed`, `limit_reached`, dan objek `credits`.

#### C. Dari Header Respons Live (`x-codex-*`)
- Saat request BYOM ke backend Codex mendapat respons, [`gateway.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L1112-L1116) memanggil [`ChatGPTAuthManager.update_quota_from_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L913-L921).
- Fungsi tersebut memuat cache yang ada melalui [`load_cached_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L866-L876) (yang menyegarkan `reset_after_seconds` terhadap jam dinding saat ini via [`_refresh_window_countdowns`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L315-L329)), lalu memanggil [`parse_codex_quota_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L240-L312).
- `parse_codex_quota_headers` memfilter header case-insensitive berawalan `x-codex-` untuk `prefix` `"primary"` (default `"5-Hour"`) dan `"secondary"` (default `"Weekly"`) lewat helper `_from_prefix`:
  - `x-codex-{prefix}-used-percent` (wajib ada untuk membangun window)
  - `x-codex-{prefix}-window-minutes` → dikonversi menjadi `limit_window_seconds = int(float(win_min) * 60)`
  - `x-codex-{prefix}-reset-after-seconds` → `reset_after_seconds`
  - `x-codex-{prefix}-reset-at` → `reset_at`
  - Masing-masing diproses dengan `_build_quota_window`.
- Jika `primary` atau `secondary` berhasil terbentuk, hasilnya di-merge di atas `existing` (mempertahankan metadata akun/kredit sebelumnya bila ada), lalu menghitung `limit_reached = (primary.remaining_percent <= 0 or secondary.remaining_percent <= 0)`, `allowed = not limit_reached`, `fetched_at = now`, dan `source = "codex-headers"`.

#### D. Persistensi Monotonik & Sinkronisasi ke `quota_tracker`
- Kedua jalur (`fetch_quota` dan `update_quota_from_headers`) menyimpan hasil lewat [`save_cached_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/chatgpt_auth.py#L878-L912), yang mencegah penimpaan oleh data dengan `fetched_at` lebih lama untuk akun/plan yang sama, lalu memanggil [`sync_codex_quota_from_byom`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1420-L1500).
- Di [quota_tracker.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py), [`_sync_codex_quota_from_byom_locked`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1431-L1500) menjaga monotonic freshness dan memanggil [`extract_codex_quota`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1195-L1275) serta [`_classify_codex_window`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1029-L1044) / [`_build_codex_window_bucket`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1047-L1111) (durasi `<= 21600.0` detik atau slot `primary` → `"5h"`, `>= 172800.0` detik atau slot `secondary` → `"1w"`). Selain itu, [`_extract_codex_headers`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/quota_tracker.py#L1139-L1192) juga tersedia untuk mem-parse header `x-codex-*` langsung ke struktur bucket `quota_tracker`.
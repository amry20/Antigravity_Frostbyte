# Rencana Implementasi: Porting Penuh `gemini-web-to-api` ke FrostByte (Relay Tanpa Browser)

Status: **Rencana — belum dieksekusi** (disusun 2026-12-17, read-only).
Referensi utama: `https://github.com/ntthanh2603/gemini-web-to-api` (Go/Fiber, cookie-only, tanpa browser).
Referensi internal: `docs/archive/AGXSuperIdea.md`, `docs/archive/ThinkingEngineers.md`, `MEMORY.md` bagian Web Relay.

Keputusan pemilik proyek (2026-12-17):
- Pendekatan `gemini-web-to-api` **diterapkan sepenuhnya di dalam FrostByte (Python)**, bukan sidecar Go/Docker (Go & Docker tidak terpasang di mesin ini).
- **Tanpa browser di jalur utama** (tidak ada CDP/keepalive browser, tidak ada Playwright/Selenium).
- **Tanpa paste cookie manual sebagai alur utama** — cookie diambil otomatis dari profil Chrome harian; paste manual hanya fallback eksplisit.

---

## 0. Prinsip Desain

1. **Relay 100% HTTP murni** (stdlib + `curl` subprocess yang sudah ada). CDP/browser dikeluarkan dari hot path.
2. **StreamGenerate-first** seperti repo acuan; `gql_sub` (GraphQL `executeSubscription`) tidak lagi dicoba lebih dulu dan flag sticky `gql_sub_unavailable` dihapus.
3. **Cookie disuplai otomatis** dari profil Chrome (`v10`, DPAPI + AES-GCM) dan diperpanjang tanpa browser lewat rotasi `Set-Cookie` + `sync_session` berkala.
4. **Perilaku anti-bot repo acuan diporting**: single-slot per akun, pacing acak antar-request, retry canned reply, timeout model web UI (`first-response` + `stream-idle`).
5. **Fail-isolated**: semua perubahan tetap di subsystem `web_relay_*` + titik pemanggilnya; MITM proxy/MCP lokal tidak boleh bergantung padanya.
6. **Rahasia tidak pernah bocor**: nilai cookie tidak pernah di-log/di-print/dikembalikan tool; hanya fingerprint SHA-256 pendek.
7. **Kompatibel stdlib-only**: `cryptography` hanya optional extra untuk dekripsi cookie; tanpa itu fitur impor nonaktif dengan pesan jelas (bukan crash).

### Non-tujuan (tidak diporting dari repo acuan)
- Server REST kompatibel OpenAI/Claude/Gemini (`/openai/v1/...`, `/claude/...`, `/gemini/...`), Scalar docs, Docker.
- Image/video/music/canvas generation, tool-calling prompt bridge, JSON-mode repair.
- Endpoint admin `POST /admin/cookies` (digantikan auto-import; pola fingerprint-nya tetap diadopsi).
- Free-form chat tanpa batas: kontrak task/relay/blackboard/debat FrostByte tetap.

---

## 1. Baseline Kegagalan (fakta lokal, 2026-12-17)

Dari `%LOCALAPPDATA%\frostbyte\web_relay` (read-only):

- ~400 task terakhir: **336 completed, 26 timed_out, 38 failed** (~16% gagal/timeout). Usage akumulatif: 989 request, 894 completed.
- 38 `failed`:
  - **17× canned reply Gemini Web** (HTTP 200 dalam 1–4 detik): `"I'm having a hard time fulfilling your request..."`, `"I encountered an error doing what you asked..."`, `"I seem to be encountering an error..."`.
  - **13× `relay_lock_busy`** untuk `ws_0bb8f92177f6` (`waited_25s`/`waited_15s`), sebagian muncul sebagai `Timed out waiting for file lock: [Errno 13] Permission denied` (kontensi `msvcrt.locking`, bukan izin filesystem).
  - **5× `Task interrupted (server restarted or task stalled)`** (reap orphan >900s).
  - **3× `[Errno 13] Permission denied`** mentah.
- `session_state.json`: `gql_sub_unavailable=True` (sticky, tidak pernah di-reset), `available_models` kosong, `auto_route=true`, model `hydrogen-thinking`.
- 26 `timed_out`: mayoritas tanpa HTTP status/teks; `elapsed` berkelompok ~45s/90s/105s/125s/186s (kombinasi watchdog `timeout+8s`, idle cap, sisa deadline).
- Titik kode penyebab (nama fungsi, bukan baris mutlak):
  - `web_relay_client.py`: `stream_gemini_turn` (deadline dibuat sebelum lock, lock wait 25s/75s), `_stream_gemini_turn_unlocked` (gql_sub cap 10–18s, fallback berlapis), `_maybe_precheck_cdp_with_backoff`, `_recover_cdp_session_with_backoff`, `_try_cdp_page_transport`, `_run_stream_with_disconnect_retry` (retry hanya pre-first-byte), `sync_session` (mempertahankan `gql_sub_unavailable` lama).
  - `web_relay_store.py`: `relay_turn_lock` (`.turn.lock` per relay), `file_flock`/`_lock_fd` (Windows `LK_NBLCK` → errno 13 saat terkunci), `reap_orphaned_running_tasks`, `should_trigger_cdp_refresh`/`record_cdp_relay_use`.
  - `supervisor.py` keepalive CDP; `debate_engine.py` `ensure_relay_browser`; `Start-FrostByte.bat` flag `--auto-cdp-login --cdp-refresh-minutes 5`; `dashboard.py`/`cli.py`/`relay_doctor.py` bergantung `web_relay_cdp`.

### Fakta probe auto-import cookie (2026-12-17)
- Chrome `Local State` punya `os_crypt.encrypted_key`; key 32 byte berhasil didekripsi via DPAPI; cookie `v10` (non-Default profile) berhasil didekripsi AES-GCM (nonce `blob[3:15]`, ct `blob[15:]`, plaintext punya prefix 32-byte SHA-256 host yang harus dibuang).
- Cookie `.google.com` tersedia di banyak profil Chrome: `__Secure-1PSID`, `__Secure-1PSIDTS`, `__Secure-3PSIDTS`, `__Secure-1PSIDCC`, plus `SID/HSID/SSID/APISID/SAPISID`.
- **Profil `Default` Chrome terkunci saat Chrome berjalan** (`Permission denied`, bahkan `immutable=1`). Profil lain (`Profile 1,3,4,6,7,9,10,12,13,15,16`) terbaca.
- **Edge memakai `v20`** (app-bound encryption) → tidak bisa didekripsi dengan DPAPI biasa.
- `cryptography`, `win32crypt`, `sqlite3` tersedia di Python mesin ini; `browser_cookie3` ada tapi menuntut admin untuk Chrome Windows → tidak dipakai.

---

## 2. Arsitektur Target

```
┌─ Session Supplier (tanpa browser) ──────────────────────────────────────────┐
│  serve start / periodik / reaktif 401·403                                  │
│    browser_cookie_import  ──►  sync_session (verifikasi)  ──► cookie.txt   │
│    (Chrome v10 DPAPI)          (load WIZ_global_data + otAQ7b)              │
│                                                                            │
│  setiap respons HTTP (GET page, batchexecute, StreamGenerate)              │
│    Set-Cookie ──► merge_cookie (1PSIDTS/1PSIDCC rotasi) ──► cookie.txt     │
│                                                                            │
│  keepalive HTTP: sync_session berkala (FROSTBYTE_WEB_REFRESH_MINUTES)      │
└────────────────────────────────────────────────────────────────────────────┘
                                    │
┌─ Relay Turn (hot path, HTTP murni) ────────────────────────────────────────┐
│  hook/smart_router/dashboard/debate                                        │
│    └► start_background_turn ─► _execute_task_worker                        │
│         └► stream_gemini_turn                                              │
│             ├─ slot lock per-akun (tunggu DI LUAR deadline turn)           │
│             ├─ pacing acak [MIN_GAP_MS..MAX_GAP_MS] dari akhir req lalu   │
│             ├─ StreamGenerate via curl  (+capture Set-Cookie ke merge)     │
│             │    parser StreamGenerateStreamParser (sudah ada)             │
│             ├─ deteksi: canned reply · empty · timeout · err [8 1095]      │
│             │    retry sampai FROSTBYTE_WEB_MAX_RETRIES (first-response /  │
│             │    stream-idle timeout per attempt, di dalam sisa deadline)  │
│             └─ fallback/rotasi existing (model=auto, fresh chat, handover) │
└────────────────────────────────────────────────────────────────────────────┘
```

`web_relay_cdp.py` keluar dari semua jalur runtime; disimpan sementara hanya sebagai opt-in eksplisit (`frostbyte web-login --browser`).

---

## 3. Pemetaan Fitur Repo Acuan → FrostByte

| Fitur `gemini-web-to-api` | Target di FrostByte | Catatan |
|---|---|---|
| Auth cookie manual | Auto-import Chrome + `cookie.txt` (fallback paste/file) | Modul baru `browser_cookie_import.py` |
| Upstream `StreamGenerate` | `_stream_gemini_turn_unlocked` StreamGenerate-first | `gql_sub` dihapus dari alur default |
| `batchexecute` inisialisasi + model registry (`otAQ7b`) | `sync_session` + `fetch_available_models` (perbaiki parse) | Jangan kosongkan `available_models` bila discovery gagal |
| Rotasi `__Secure-1PSIDTS` berkala | Tangkap `Set-Cookie` + `merge_cookie`; refresh token `sync_session` berkala | Pengganti keepalive CDP |
| `GEMINI_MAX_CONCURRENT=1` + antrean | Slot lock per akun lintas-proses; wait di luar deadline; error `[8 1095]` retryable | File lock baru |
| `GEMINI_MIN_GAP_MS`/`MAX_GAP_MS` (1500–4000, dari akhir req lalu) | Pacing acak per akun di `web_relay_store`/client | Hanya request inferensi |
| `GEMINI_FIRST_RESPONSE_TIMEOUT_SECONDS` (180) | Batas tunggu byte/ item pertama per attempt | Retry ala "Redo" |
| `GEMINI_STREAM_IDLE_TIMEOUT_SECONDS` (60) | Batas diam setelah stream mulai → retry | Saat ini tidak retry pasca byte pertama |
| `GEMINI_MAX_RETRIES` (3) | `FROSTBYTE_WEB_MAX_RETRIES` | Retry canned/empty/1095/timeout |
| `GEMINI_ERROR_REPLIES` | `_CANNED_GEMINI_ERROR_TEXTS/_RE` (sudah ada) | Retry tidak bergantung sisa deadline ≥35s |
| `GEMINI_REFRESH_INTERVAL` (1440m, min 10) | `FROSTBYTE_WEB_REFRESH_MINUTES` di refresher HTTP | Bukan thread browser |
| Verify pushed session + fingerprint `1PSID` | Verifikasi via `sync_session` + fingerprint SHA-256 di status/doctor | Tidak pernah nilai cookie |
| `GEMINI_AUTH_USER` (`/u/2/app`) | `authuser` di `build_agent_page_url` + state akun (sudah ada) | Sudah ada |
| API server OpenAI/Claude/Gemini, media, tools | — | Non-tujuan |

---

## 4. Detail Desain per Komponen

### 4.1 Modul baru: `src/frostbyte/browser_cookie_import.py`

Tujuan: mengambil header `Cookie` Google yang valid dari profil Chrome lokal tanpa otomasi browser dan tanpa paste.

API publik (usulan):
- `list_chrome_profiles(user_data_dirs: list[Path]) -> list[dict]` — `{browser, profile, cookies_db, user_data_dir, readable(bool), locked(bool)}`.
- `extract_candidates(*, profiles: list[str] | None = None, user_data_dirs: list[Path] | None = None) -> list[Candidate]` — Candidate berisi `cookie_header`, `source`, `profile`, `psid_fingerprint`, `latest_updated_sec` (metadata `cookies.last_update_utc`), TANPA nilai cookie di log.
- `import_from_chrome(*, account_id=None, base_dir=None, verify=True, prefer_profile=None) -> dict` — alur lengkap: kandidat → urutkan → `check_cookie_health` → `sync_session` (verifikasi) → `save_cookie` → `update_state({cookie_source, cookie_imported_at, psid_fingerprint, cookie_import_profile})` → return status ringkas.
- `is_available() -> tuple[bool, str]` — cek `cryptography` + DPAPI.

Detail teknis:
1. **Lokasi**: `%LOCALAPPDATA%\Google\Chrome\User Data` (plus Brave/Chromium `v10` bila ada; Edge di-skip kecuali bukan `v20`). Pitch: `FROSTBYTE_BROWSER_COOKIE_PATHS` (path; `;`-separated) opsional.
2. **Key DPAPI**: baca `Local State` → `os_crypt.encrypted_key` → base64 → buang prefix `DPAPI` → `ctypes` `CryptUnprotectData` (hindari dependensi `pywin32`; `win32crypt` hanya fallback).
3. **Salin DB dulu**: `shutil.copy2` ke `TemporaryDirectory` mode 0700 (aman terhadap lock SQLite; skip profil yang `Permission denied`, catat `locked=True` bukan error keras). Buka `sqlite3.connect(file:<tmp>?mode=ro, uri=True)`.
4. **Query**: `name IN (...) AND host_key IN ('.google.com', '.google.co.id', ...)` untuk `GOOGLE_SESSION_COOKIE_KEYS` (sudah ada di `web_relay_client.py`). Prioritaskan `__Secure-1PSID`+`__Secure-1PSIDTS`; ambil juga `SID/HSID/SSID/APISID/SAPISID/__Secure-1PSIDCC`.
5. **Dekripsi**: `blob[:3] == b'v10'` → `AESGCM(key).decrypt(blob[3:15], blob[15:], None)`; bila plaintext 32 byte pertama == `sha256(host_key)` buang. `v20`/lain → tandai `unsupported_prefix` (pesan jelas: Chrome app-bound encryption; lihat §9 risiko).
6. **Susun header**: urutkan stabil, sanitasi via `_sanitize_cookie_str` (sudah ada), lalu `parse_cookie_input`-kompatibel.
7. **Pemilihan kandidat** (hemat request verifikasi):
   - Utamakan profil yang `psid_fingerprint`-nya sama dengan `state["cookie_fingerprint"]` (hanya refresh `1PSIDTS`);
   - lalu `latest_updated_sec` terbaru;
   - verifikasi satu per satu sampai `sync_session` → `logged_in=True`; berhenti di kandidat pertama yang lolos.
   - Bila tidak ada yang lolos: pertahankan cookie tersimpan; catat `last_import_error` (tanpa nilai cookie).
8. **Tidak pernah log nilai**: semua logging hanya fingerprint 8 hex, nama profil, jumlah cookie.

### 4.2 Rotasi cookie dari `Set-Cookie`

- `_format_curl_config` (di `web_relay_client.py`) tambah parameter opsional `dump_header_path` → baris `dump-header = "..."`.
- `_stream_http_raw_impl` dan `run_curl_request`: buat `headers.txt` di tmpdir yang sama, parse blok header respons, ekstrak semua header `Set-Cookie` untuk domain Google.
- Fungsi baru `web_relay_store.merge_cookie(updates: dict[str,str], *, base_dir=None, account_id=None) -> bool`: lock `.accounts.lock`, baca `cookie.txt`, update/append pasangan (hanya key di `GOOGLE_SESSION_COOKIE_KEYS`, hanya value non-empty & tidak kedaluwarsa), `_atomic_write_text`, `_sync_root_mirrors_unlocked`. Simpan `last_cookie_rotation_at` di state.
- Dipanggil dari semua respons yang punya `Set-Cookie` (GET page/sync_session, batchexecute, StreamGenerate). Ini pengganti rotasi `1PSIDTS` repo acuan.

### 4.3 Refresher sesi HTTP (pengganti keepalive browser)

- Fungsi baru `web_relay_client.refresh_session_http(account_id=None, base_dir=None) -> dict`: `sync_session` dengan cookie aktif; bila gagal 401/403/`logged_in=False`, panggil `browser_cookie_import.import_from_chrome(...)` lalu `sync_session` ulang.
- Fungsi baru `start_web_relay_http_keepalive_thread(stop_event, base_dir, interval_minutes, ...)`:
  - interval `FROSTBYTE_WEB_REFRESH_MINUTES` (default 1440, minimum 10; 0/negatif → default), delay awal 1s;
  - tiap iterasi: `refresh_session_http`; log ringkas `[ok] Web Relay session active (http, <email>, fingerprint=xxxxxxxx)`;
  - tambahan: cek umur `cookie.txt` (`FROSTBYTE_BROWSER_COOKIE_MAX_AGE_SEC`, default 1200s) → pemicu import dari Chrome (transaksi lokal murah, bukan browser).
- `supervisor.py`: ganti `web_relay_cdp.start_web_relay_keepalive_thread(...)` dengan versi HTTP. Flag `--auto-cdp-login`/`--cdp-refresh-minutes` tetap diterima untuk backward-compat tapi tidak lagi memicu browser; alias baru `--auto-refresh`/`--refresh-minutes` (atau env `FROSTBYTE_WEB_REFRESH_MINUTES`).
- Reaktif dalam turn: bila hasil `stream_generate` 401/403 atau error auth XSRF → `refresh_session_http` (tunggu `rem_fn`), lalu retry sekali (sekarang digantikan pemanggilan CDP recovery — lihat 4.4).

### 4.4 Transport: StreamGenerate-first, buang CDP dari hot path

Di `src/frostbyte/web_relay_client.py`:
- Default `FROSTBYTE_RELAY_TRANSPORT` menjadi `http` (mode `cdp` hanya opt-in eksplisit; `auto` tidak lagi memilih CDP).
- `_stream_generate_http_callback` langsung memanggil `_stream_http_raw_impl(..., parser=StreamGenerateStreamParser())`; hapus pemanggilan `_try_cdp_page_transport` (fungsi bisa dipindah ke modul CDP atau dibiarkan mati).
- Bungkus `_run_stream_with_disconnect_retry`: perluas agar bisa retry juga saat `timed_out` **setelah** ada byte (menunggu Fase 4), dengan parameter retryable yang disuntikkan.
- `stream_gemini_turn`/`_stream_gemini_turn_unlocked`:
  - hapus pemanggilan `_maybe_precheck_cdp_with_backoff`, `_recover_cdp_session_with_backoff`, dan parameter `_force_cdp_check/_pre_cdp_checked/_allow_cdp_recovery/_cdp_retried/_allow_cdp_fallback`.
  - hapus cabang `gql_sub_unavailable` + seluruh alur `gql_sub` dari default. Sediakan env sementara `FROSTBYTE_RELAY_PROTOCOL=stream_generate|gql` (default `stream_generate`; `gql` hanya untuk rollback darurat satu rilis, tidak lagi menulis flag sticky).
  - hapus `gql_sub_unavailable` dari state (`sync_session` tidak lagi menyimpannya).
  - pertahanan: `sync_session` tidak menimpa `available_models` dengan list kosong bila discovery gagal.

Di `src/frostbyte/debate_engine.py`:
- hapus `web_relay_cdp.ensure_relay_browser(...)` di preflight (dan import `web_relay_cdp` yang tak lagi dipakai).

Perbaikan model registry:
- Investigasi `_parse_models_payload`/`_find_model_lists` terhadap respons `otAQ7b` nyata (pakai env debug baru `FROSTBYTE_WEB_DEBUG_STREAM=1` yang menyalin respons ke file terpisah, tanpa cookie); fallback: bila `fetch_available_models` kosong, pakai `prev["available_models"]` dan turunkan `pick_best_account_model` dari daftar statis `MODE_CATEGORY_SPECS`.

### 4.5 Slot per-akun, lock wait di luar deadline, pacing

- **Slot per akun** (baru) di `web_relay_store.py`:
  ```python
  @contextmanager
  def account_turn_slot(account_id: str, base_dir=None, *, timeout_sec: float = 90.0) -> Iterator[None]:
      # file: accounts/<aid>/.turn.lock, pakai file_flock(timeout_sec=timeout_sec)
  ```
  Alasan: semua relay workspace memakai cookie/akun yang sama; Gemini Web menolak paralel dengan `BardErrorInfo code [8 1095]`, jadi serialisasi harus per akun (bukan hanya per relay).
- `relay_turn_lock` lama: pertahankan untuk kompatibilitas/metadata, tapi penahanan giliran pindah ke `account_turn_slot`. `_get_relay_lock` di client diganti/dibungkus slot akun.
- **Deadline**: pindahkan `deadline = time.monotonic() + timeout` supaya dihitung **setelah** slot diperoleh. Waktu tunggu slot dibatasi `FROSTBYTE_RELAY_SLOT_WAIT_SEC` (default 90; prioritas `post_fix_review` 150 atau sesuai konfigurasi). Saat timeout tetap hasilkan `relay_slot_busy:<acct>:waited_<n>s` (jangan bingungkan dengan lock metadata `.lock`).
- **Pacing acak**:
  - `web_relay_store.note_request_end(account_id, ts)` menyimpan `last_inference_end_ts` (monotonic + wall clock; wall clock untuk lintas-proses) di state akun.
  - Sebelum request `StreamGenerate`, `ms = random.uniform(min_gap, max_gap)`; tunggu `ms - (now - last_inference_end_ts)` bila positif (dengan `cancel_event.wait`).
  - Env: `FROSTBYTE_RELAY_MIN_GAP_MS` (default 1500), `FROSTBYTE_RELAY_MAX_GAP_MS` (default 4000). Nilai 0 = nonaktif (tes wajib 0).
  - Hanya untuk inferensi (`StreamGenerate`), bukan `sync_session`/list model/poll status.
- **Error 1095**: deteksi pesan/`BardErrorInfo code [8 1095]` di items atau body → perlakukan seperti transient retryable dengan backoff pendek (0.5–2s) dan hitung ke `FROSTBYTE_WEB_MAX_RETRIES`.

### 4.6 Retry canned, timeout model web UI, watchdog

Angka default (env, nama prefix `FROSTBYTE_`):
| Env | Default | Arti |
|---|---|---|
| `FROSTBYTE_WEB_MAX_RETRIES` | 3 | Total attempt maksimum per turn (termasuk attempt pertama) |
| `FROSTBYTE_RELAY_FIRST_RESPONSE_TIMEOUT_SEC` | 180 | Batas menunggu item/byte pertama; habis → retry ("Redo") |
| `FROSTBYTE_RELAY_STREAM_IDLE_TIMEOUT_SEC` | 60 | Batas diam setelah stream mulai; habis → retry |
| `FROSTBYTE_RELAY_SLOT_WAIT_SEC` | 90 | Batas tunggu slot akun (di luar deadline turn) |
| `FROSTBYTE_RELAY_MIN_GAP_MS` / `_MAX_GAP_MS` | 1500 / 4000 | Pacing acak antar-inferensi |
| `FROSTBYTE_WEB_REFRESH_MINUTES` | 1440 (min 10) | Interval `sync_session` HTTP |
| `FROSTBYTE_RELAY_PROTOCOL` | `stream_generate` | `gql` = rollback darurat |
| `FROSTBYTE_BROWSER_COOKIE_IMPORT` | `auto` | `off` menonaktifkan auto-import |
| `FROSTBYTE_BROWSER_COOKIE_MAX_AGE_SEC` | 1200 | Umur cookie memicu impor ulang |

Alur retry per turn (di dalam `_stream_gemini_turn_unlocked`, tetap dibatasi deadline turn):
1. Attempt StreamGenerate dengan `attempt_timeout = min(FIRST_RESPONSE_TIMEOUT, sisa - reserve)`; saat `attempt_timeout` habis sebelum ada item → batalkan curl, retry.
2. Saat stream mulai lalu diam > `STREAM_IDLE_TIMEOUT` → batalkan, retry (menggantikan perilaku lama yang langsung gagal).
3. Hasil canned (`_is_canned_gemini_error`) atau body kosong → hitung attempt; retry; bila attempt habis → fallback lama: `model=auto` sekali, lalu fresh chat/rotasi relay dengan handover summary.
4. 401/403/auth → `refresh_session_http` lalu retry sekali (tidak memakan retry canned).
5. Semua retry memakai slot yang sama (tidak lepas-rebut slot di tengah turn) dan menghormati `cancel_event`.
- Watchdog `_execute_task_worker`: tetap `max(15, timeout + 8)` sebagai ceiling keras task. Dengan retry di dalam deadline turn, watchdog tidak perlu dinaikkan; bila `timeout` job terlalu ketat untuk pola retry+pacing, naikkan timeout caller (`hook.py` job `post_fix_review`/consult/mid_task_check) di langkah tuning terpisah — usulan awal: fast 150–180s untuk job utama, 120s untuk mid_task_check.

### 4.7 Auto-import di semua permukaan login

- **CLI** `src/frostbyte/cli.py`:
  - `frostbyte web-login` (default baru): jalankan `browser_cookie_import.import_from_chrome(verify=True)`; print JSON {`logged_in`, `account_email`, `cookie_source`, `cookie_import_profile`, `psid_fingerprint`, `models_count`}; tidak pernah cookie.
  - `--browser` = perilaku lama (CDP, opt-in); `--cookie <file|->` tetap ada untuk fallback eksplisit.
  - tambah `frostbyte web-refresh` (memanggil `refresh_session_http`).
- **MCP** `src/frostbyte/mcp_server.py` `_handle_web_relay_tool("fb_web_login")`:
  - input `{}` atau `{"import_browser": true}` → auto-import; `cookie`/`cookie_file` tetap didukung sebagai fallback; output tanpa nilai cookie.
- **Dashboard** `src/frostbyte/dashboard.py`:
  - `POST /api/web-relay/login` tanpa body `cookie` → auto-import (sekarang error "No cookie provided"); dengan body cookie tetap manual fallback.
  - tombol browser-login (`/api/web-relay/browser-login`, `/browser-cancel`) disembunyikan kecuali env `FROSTBYTE_ALLOW_BROWSER_LOGIN=1`.
  - `/api/web-relay` status: tambah `cookie_source`, `cookie_import_profile`, `psid_fingerprint`, `last_cookie_rotation_at`, `next_refresh_at`, `browser_login_available`.
- **`web_relay_store`**: tambah `find_cookie_by_account_email(email)` / baca state akun; mapping akun dari `account_email` hasil verifikasi `sync_session` (simpan `account_email` → `account_id`).
- **`Start-FrostByte.bat`**: hapus `--auto-cdp-login --cdp-refresh-minutes 5`; bila perlu tambah env `FROSTBYTE_WEB_REFRESH_MINUTES` default.

### 4.8 Pensiun `web_relay_cdp.py` (bertahap)

- Fase 1: hilangkan semua import runtime (`debate_engine.py`, `supervisor.py`, `web_relay_client.py`, `dashboard.py`), sisakan `cli.py --browser` + `relay_doctor` yang dijaga import lazy.
- `relay_doctor.py`: ganti `_check_cdp` dengan:
  - `_check_cookie_import`: `cryptography` tersedia? profil Chrome terbaca? `v20` terdeteksi? umur cookie;
  - `_check_cookie_rotation`: `last_cookie_rotation_at` segar (< 24 jam);
  - `_check_session_keepalive`: `synced_at`/`logged_in`;
  - cek lock: `*.lock` lama → tetap; tambah `.turn.lock` per akun.
- Setelah 1 rilis stabil, `web_relay_cdp.py` + tes CDP spesifik dapat dihapus total (keputusan terpisah).

---

## 5. Skema Data & Env

### State akun (`accounts/<id>/state.json` di-merge dari global)
Key baru:
- `cookie_source`: `"chrome-import" | "manual" | "env" | "browser-login" | ""`
- `cookie_imported_at`, `cookie_import_profile`, `psid_fingerprint` (8 hex SHA-256 dari `__Secure-1PSID`), `last_cookie_rotation_at`
- `last_inference_end_ts`, `last_inference_end_epoch` (pacing lintas-proses)
- `unsupported_cookie_prefix` (mis. `"v20"`), `last_import_error` (pesan tanpa nilai)
- `refresh_interval_minutes`, `last_session_refresh_at`
Key dihapus: `gql_sub_unavailable`, `wr_uses_since_cdp_refresh`, `last_cdp_refresh_at` (atau dibiarkan tapi tak dibaca).

### File lock
- `web_relay/accounts/<aid>/.turn.lock` (slot per akun; dikunci selama satu turn termasuk pacing).
- `.accounts.lock`, `relays/.<rid>.lock`, `tasks/.task_<id>.lock` tetap.

---

## 6. Fase Implementasi (commit bertahap, tiap fase lolos tes sendiri)

> Prasyarat Fase 0: engineer lain punya WIP di `src/frostbyte/web_relay_cdp.py` (working tree kotor 2026-12-17). Jangan sentuh file itu/diff-nya sampai di-commit atau dikonfirmasi. Semua fase di bawah tidak menyentuh `web_relay_cdp.py` kecuali Fase 5.

### Fase 0 — Persiapan
- [ ] Konfirmasi WIP engineer lain sudah selesai; baseline `git status` bersih atau perubahan dipisah.
- [ ] Catat baseline: jalankan `frostbyte relay-doctor` (read-only) dan simpan output ke catatan/issue.
- [ ] `pyproject.toml`: `[project.optional-dependencies] cookie-import = ["cryptography>=42"]`; dokumentasi instalasi.

### Fase 1 — Auto-import cookie Chrome
- [ ] `src/frostbyte/browser_cookie_import.py` (baru): DPAPI via ctypes, copy DB ke tmp, decrypt `v10`, strip host hash, kandidat, `import_from_chrome`, `is_available`, `fingerprint_psid`.
- [ ] `web_relay_client.py`: tambah `psid_fingerprint(cookie_str)` (pakai `check_cookie_health`/cookie_to_dict), tanpa log nilai.
- [ ] `cli.py`: `web-login` default auto-import; `--browser`; `--cookie`; tambah `web-refresh`.
- [ ] `mcp_server.py`: `fb_web_login` default auto-import saat cookie kosong; output tanpa nilai.
- [ ] `dashboard.py`: `/api/web-relay/login` auto-import fallback; sembunyikan tombol browser kecuali env; field status baru.
- [ ] `web_relay_store.py`: key state baru (via `update_state`, tanpa perubahan skema storage).
- [ ] Tes baru `tests/test_browser_cookie_import.py`: fixture DB SQLite buatan dengan `encrypted_value` `v10` yang dienkripsi AES-GCM kunci uji; uji query, strip host hash, `v20` ditolak rapi, profil terkunci di-skip, kandidat diurutkan, verifikasi memanggil `sync_session` palsu, tidak ada nilai cookie di log/return.

### Fase 2 — StreamGenerate-first & buang CDP dari hot path
- [ ] `web_relay_client.py`: `_stream_gemini_turn_unlocked` langsung StreamGenerate; hapus cabang `gql_sub` default (sisakan rollback env `FROSTBYTE_RELAY_PROTOCOL=gql`); hapus `gql_sub_unavailable` dari `sync_session`.
- [ ] Hapus pemanggilan precheck/recovery CDP dan parameter terkait dari `stream_gemini_turn`/`_stream_gemini_turn_unlocked`; `_stream_generate_http_callback` tidak memanggil `_try_cdp_page_transport`.
- [ ] `debate_engine.py`: buang `ensure_relay_browser`.
- [ ] `sync_session`: jangan kosongkan `available_models` bila discovery kosong; investigasi/`perbaiki` `_parse_models_payload`.
- [ ] Tes: `tests/test_cdp_page_transport.py` — sesuaikan (fungsi CDP transport tetap ada tapi tidak dipanggil; default `http`), `tests/test_web_relay.py` — ganti tes gql_sub-first menjadi StreamGenerate-first; tes baru: `gql_sub_unavailable` tidak dibuat lagi, `sync_session` mempertahankan models.

### Fase 3 — Rotasi cookie + refresher HTTP
- [ ] `web_relay_client.py`: `dump_header` di `_format_curl_config`; parser header di `run_curl_request` & `_stream_http_raw_impl`; `refresh_session_http`; `start_web_relay_http_keepalive_thread`; `FROSTBYTE_WEB_DEBUG_STREAM` opsional.
- [ ] `web_relay_store.py`: `merge_cookie(...)` atomik; `last_cookie_rotation_at`; hapus/pensiun `record_cdp_relay_use`/`should_trigger_cdp_refresh`/`DEFAULT_CDP_REFRESH_MAX_USES` dari pemakaian.
- [ ] `supervisor.py`: ganti keepalive CDP → HTTP; `cli.py`: flag/env baru; `Start-FrostByte.bat`: hapus flag browser.
- [ ] `relay_doctor.py`: ganti `_check_cdp` → `_check_cookie_import` + `_check_cookie_rotation`.
- [ ] Tes: `tests/test_relay_doctor.py` (sesuaikan), `tests/test_cdp_keepalive_autolaunch.py` (hapus/ganti dengan tes keepalive HTTP), `tests/test_web_relay.py` — tes merge Set-Cookie (header palsu via `http.server` lokal atau file fixture), tes refresh HTTP dengan `sync_session` palsu.

### Fase 4 — Slot per akun, pacing, retry, timeout
- [ ] `web_relay_store.py`: `account_turn_slot` (`.turn.lock`), `note_request_end`/`read_last_request_end`, helper pacing, error-1095 detector.
- [ ] `web_relay_client.py`: deadline setelah lock; slot wait env; pacing sebelum StreamGenerate; retry loop first-response/stream-idle/1095/canned; refresh reaktif 401/403 lewat `refresh_session_http`.
- [ ] `hook.py`: sesuaikan timeout job bila perlu (fast 150–180s, mid_task 120s); `tests/test_relay_lock_priority.py` sesuaikan.
- [ ] Tes baru: `tests/test_relay_pacing_slot.py` — slot wait tidak memotong deadline; pacing 0 untuk tes; retry canned sampai N; retry stream-idle; 1095 retry; deadlock-free 2 proses (bisa dengan `multiprocessing` di tes terpisah, tandai skip di CI cepat).

### Fase 5 — Pembersihan, dokumentasi, validasi
- [ ] Hapus/pindahkan `web_relay_cdp.py` (setelah keputusan pemilik); bersihkan tes CDP.
- [ ] `dashboard.py`: hapus import `web_relay_cdp` di level modul bila tidak ada tombol browser.
- [ ] Update `MEMORY.md`, `Architecture.md` bagian Web Relay, `GLOSSARY.md` (istilah `slot akun`, `pacing`, `canned retry`).
- [ ] Validasi end-to-end: jalankan `pytest -q` penuh; hidupkan `frostbyte serve` 24–48 jam; kumpulkan metrik (lihat §8).

---

## 7. Daftar File Terdampak

Baru:
- `src/frostbyte/browser_cookie_import.py`
- `tests/test_browser_cookie_import.py`
- `tests/test_relay_pacing_slot.py`

Diubah:
- `src/frostbyte/web_relay_client.py` (terbesar)
- `src/frostbyte/web_relay_store.py`
- `src/frostbyte/supervisor.py`
- `src/frostbyte/cli.py`
- `src/frostbyte/dashboard.py`
- `src/frostbyte/mcp_server.py`
- `src/frostbyte/relay_doctor.py`
- `src/frostbyte/debate_engine.py`
- `src/frostbyte/hook.py` (tuning timeout)
- `Start-FrostByte.bat`
- `pyproject.toml` (optional extra)
- `MEMORY.md`, `Architecture.md`
- Tes eksisting: `tests/test_web_relay.py`, `tests/test_cdp_page_transport.py`, `tests/test_cdp_keepalive_autolaunch.py`, `tests/test_cdp_port_and_degradation.py`, `tests/test_web_relay_cdp.py`, `tests/test_dashboard.py`, `tests/test_relay_lock_priority.py`, `tests/test_relay_doctor.py`

Tidak disentuh tanpa keputusan terpisah: `src/frostbyte/web_relay_cdp.py` (sampai Fase 5), `tests/test_gate_sid_fallback.py`, `src/frostbyte/pipeline_audit.py` (WIP engineer lain bila masih ada).

---

## 8. Kriteria Sukses & Pengukuran

Diukur dari `tasks/task_*.json` + `state.json` (seperti baseline):
1. `relay_lock_busy`/`relay_slot_busy` di 400 task terakhir: **0** pada beban normal (1 workspace, 1 akun).
2. Tingkat sukses `completed` naik dari baseline 84% menjadi **≥ 95%** dalam 400 task pasca-rilis.
3. Kegagalan `failed` dengan canned reply turun drastis (retry menyerap; sisa hanya bila akun/IP benar-benar terflag).
4. Tidak ada lagi task gagal karena CDP precheck/recovery/browser launch (kode CDP tidak ada di hot path).
5. `frostbyte relay-doctor`: semua komponen `ok`; `cookie_source=chrome-import`; `last_cookie_rotation_at` segar; tidak ada lock stale.
6. Sesi berjalan ≥ 7 hari tanpa langkah manual (tanpa paste, tanpa login browser).
7. `pytest -q` hijau.

---

## 9. Risiko & Mitigasi

| Risiko | Dampak | Mitigasi |
|---|---|---|
| Endpoint web Google tidak resmi berubah | relay mati | Isolasi di `web_relay_client.py`; `FROSTBYTE_RELAY_PROTOCOL=gql` rollback 1 rilis; fail-isolated dari MITM/MCP; log `FROSTBYTE_WEB_DEBUG_STREAM` untuk menangkap bentuk gagal baru |
| Chrome pindah ke `v20` app-bound (seperti Edge) | auto-import berhenti | Deteksi prefix `v20` → status jelas di doctor/UI; fallback paste manual masih ada; opsi lanjutan ekstensi kecil yang push cookie ke endpoint lokal FrostByte (pola `/admin/cookies` repo acuan) sebagai Fase lanjutan, bukan sekarang |
| Profil `Default` terkunci saat Chrome jalan | kandidat utama tak terbaca | Pindai semua profil non-Default (terbukti terbaca); coba baca Default saat Chrome tutup; jika semua terkunci, pakai cookie tersimpan dan coba lagi siklus berikutnya |
| `cryptography` tidak terpasang di environment lain | auto-import nonaktif | Optional extra `cookie-import`; `is_available()` jelas; tidak crash; fallback file/env |
| Pacing 1.5–4s memperlambat task | job timeout terlampaui | Hitung pacing dari sisa deadline; tes set 0; tuning default setelah observasi; naikkan timeout caller bila perlu |
| Retry menambah biaya/waktu & risiko memperburuk flag | task lebih lama | Batasi `FROSTBYTE_WEB_MAX_RETRIES=3`, backoff pendek, semua di dalam ceiling lama; 401/403 refresh tidak dihitung retry canned |
| Hapus `gql_sub` menghilangkan jalur cadangan | regresi bila StreamGenerate bermasalah | Kode `gql` tetap ada di belakang env `FROSTBYTE_RELAY_PROTOCOL=gql` selama 1 rilis |
| Slot per akun lintas workspace menambah antrean | latensi naik saat banyak workspace | Slot wait di luar deadline; pesan error jelas; opsi multi-akun (rotasi akun) sudah ada |
| Keamanan cookie | akses akun | Nilai cookie tidak pernah di-log/di-return; file tmp 0700 dihapus; `cookie.txt` 0600 (`_atomic_write_text`); fingerprint hanya 8 hex; tidak ada telemtri web |
| Privasi prompt | data terkirim ke web Google | Tetap seperti kontrak lama (AGXSuperIdea §0.4): bukan untuk kredensial/secret |

---

## 10. Keputusan Default yang Diusulkan (bisa diubah sebelum eksekusi)

1. `web_relay_cdp.py` tidak dihapus di awal; hanya keluar dari runtime, menjadi opt-in `web-login --browser`; penghapusan total diputuskan di Fase 5.
2. `gql_sub` tidak dihapus kodenya, hanya non-default lewat env `FROSTBYTE_RELAY_PROTOCOL`.
3. Pacing default 1500–4000ms (mengikuti rekomendasi repo acuan), hanya untuk inferensi.
4. Slot per akun (bukan per relay workspace).
5. Refresher HTTP default 1440 menit; impor ulang dari Chrome dipicu umur cookie 1200s.
6. `cryptography` sebagai optional extra, bukan dependensi wajib.
7. Fallback paste manual tetap tersedia (CLI/MCP/dashboard) tapi bukan alur utama.

---

## 11. Urutan Eksekusi Saat Mulai

1. Tunggu WIP engineer lain selesai (Fase 0).
2. Kerjakan Fase 1 → tes → commit `feat(web-relay): auto-import Chrome cookies`.
3. Fase 2 → tes → commit `refactor(web-relay): StreamGenerate-first, remove CDP from hot path`.
4. Fase 3 → tes → commit `feat(web-relay): Set-Cookie rotation + HTTP session refresher`.
5. Fase 4 → tes → commit `feat(web-relay): per-account slot, pacing, retry/timeouts`.
6. Fase 5 → tes penuh + observasi 24–48 jam → commit dokumentasi/pembersihan.

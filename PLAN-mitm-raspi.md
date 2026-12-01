# Rencana Migrasi MITM Summarizer ke Raspberry Pi (rtk2 frost remote)

> Status: **REV.2 — target arsitektur: transparent mode 9router-style (Fase D)**
> Penulis: QwenWork (sesi 2026-12-01)
> Keputusan user: pola akhir = DNS/hosts redirect → Raspi transparent intercept
> (ala 9router), TANPA bat script. Env-proxy (Fase A–C) diturunkan menjadi
> fallback / jalur migrasi bertahap.
> File terkait: `tools/mitm/rtk2_mitm_addon.py`, `tools/mitm/Start-rtk2-mitm.bat`,
> `src/rtk2/mitm_summarizer.py`, `PLAN-mitm-optimization.md`

## 1. Tujuan

Pindahkan mitmproxy (MITM summarizer) dari laptop ke Raspberry Pi di LAN, sehingga:
- Semua laptop/Antigravity di rumah/kantor bisa memakai summarizer tanpa proses lokal.
- Ledger, frozen prefix store, dan statistik hemat token terpusat di satu mesin.
- Laptop tetap bersih: proxy mati = tinggal buka Antigravity tanpa bat (fail-safe alami).

## 2. Arsitektur target

```
Antigravity (laptop apa pun, di-launch via bat)
   │  HTTPS_PROXY=http://<IP-RASPI>:8082
   ▼
mitmdump di Raspi
   ├── --allow-hosts "(.*\.)?googleapis\.com"   (hanya chat yang dibongkar)
   ├── addon: tools/mitm/rtk2_mitm_addon.py      (kode sama, tanpa perubahan logika)
   ├── confdir: ~/.rtk2/mitm  (CA + frozen store + ledger di Raspi)
   └── rewrite via src/rtk2/mitm_summarizer.py
   ▼
googleapis.com
```

Tidak ada DNS redirect / hosts file / mode transparent — tetap explicit proxy,
hanya alamatnya LAN. Keputusan sadar: per-launch env-proxy memberi blast-radius
terkecil (hanya Antigravity yang diluncurkan via bat yang terpengaruh).

## 3. Langkah migrasi

### Fase A — Setup Raspi (sekali)
- [ ] A1. Persyaratan: Python 3.11+ di Raspi, `pip install mitmproxy`
      (versi sebaiknya sama ±minor dengan laptop untuk perilaku konsisten).
- [ ] A2. Salin proyek (atau minimal) ke Raspi:
      `tools/mitm/rtk2_mitm_addon.py`, `src/rtk2/` (paket rtk2).
      Cara resmi: `git clone` repo (repo sudah di-git) — jangan copy manual
      berkas berubah.
- [ ] A3. **Pindahkan CA dari laptop** (kunci konsistensi):
      - Ambil `%LOCALAPPDATA%\rtk2\mitm\mitmproxy-ca-cert.pem` +
        `mitmproxy-ca-cert.cer` + *private key* `mitmproxy-ca.pem` dari laptop.
      - Taruh di Raspi `~/.rtk2/mitm/` dengan izin 600 untuk private key.
      - Mitmdump memakai CA lama → semua laptop melihat sertifikat MITM yang sama
        yang sudah dipercaya.
- [ ] A4. (Opsional tapi disarankan) Migrasi state agar sesi aktif tidak
      fresh-rewrite ulang: salin `frozen store` / state prefix dari
      `%LOCALAPPDATA%\rtk2\mitm\` (file yang dipakai `FrozenPrefixStore`) ke
      direktori confdir di Raspi. Kalau dilewati: hanya satu kali cache-miss
      per sesi aktif setelah cutover — dapat diterima.
- [ ] A5. Buka firewall: `sudo ufw allow from 192.168.0.0/16 to any port 8082 proto tcp`
      (sesuaikan subnet). Batasi ke LAN — jangan expose ke internet.
- [ ] A6. Jalankan sebagai service (systemd user unit `rtk2-mitm.service`):
      `ExecStart=mitmdump -s <addon> --set confdir=~/.rtk2/mitm --listen-port 8082 \
       --set termlog_verbosity=warn --allow-hosts "(.*\.)?googleapis\.com"`
      dengan `Restart=on-failure`. (Env `PYTHONPATH` diarahkan ke checkout repo.)
- [ ] A7. Tes dari laptop: `curl -s --proxy http://<IP-RASPI>:8082 \
      --cacert <ca.pem> https://generativelanguage.googleapis.com/...` → harus
      diintercept (401/403 tanpa API key = MITM bekerja).

### Fase B — Laptop (per laptop)
- [ ] B1. Install CA `.cer` ke user Trusted Root (sudah ada di laptop utama;
      laptop lain: salin file lalu `certutil -user -addstore Root <file>.cer`).
- [ ] B2. Duplikat `Start-rtk2-mitm.bat` → `Start-rtk2-mitm-remote.bat`:
      - Hapus blok "start mitmdump lokal".
      - Ganti `PROXY_HOST=<IP-RASPI>` (tambahkan cek `Test-NetConnection` ke
        Raspi:8082 — kalau mati, tampilkan peringatan JANGAN launch dengan
        proxy mati; beri opsi lanjut tanpa proxy).
      - `NODE_EXTRA_CA_CERTS` tetap menunjuk salinan lokal CA `.pem`.
- [ ] B3. Uji E2E: launch Antigravity via bat baru → kirim beberapa chat →
      entry baru muncul di ledger **di Raspi** dengan IP laptop sebagai client.

### Fase C — Verifikasi & fallback
- [ ] C1. Latensi: ukur p50/p95 dari laptop (harapan: LAN ~1–5ms tambahan;
      total tetap < 50ms budget).
- [ ] C2. Cache: setelah cutover + beberapa turn, cek `cache_read_tokens`
      di transcript Antigravity tetap tinggi.
- [ ] C3. Runbook singkat:
      - Raspi mati/reboot → laptop: buka Antigravity **tanpa bat** (jalan normal),
        atau `taskkill`-tidak-perlu (tidak ada proses lokal).
      - Kembali ke mode lokal: jalankan `Start-rtk2-mitm.bat` lama (proxy lokal
        di 8082 di laptop — matikan dulu sistem proxy/remote pointer).
      - Hapus CA dari laptop: `certutil -user -delstore Root mitmproxy`.

## 4. Risiko & mitigasi

| Risiko | Mitigasi |
|---|---|
| Semua laptop bergantung 1 titik (Raspi mati = proxy mati) | By design env-proxy per-launch: app tanpa bat tetap normal. Systemd `Restart=on-failure` + runbook C3. |
| Private key CA di perangkat lain (Raspi) | Izin 600, Raspi LAN-only (A5), tidak expose port ke internet. Risiko sama seperti sebelumnya, cuma pindah lokasi — tetap satu mesin terpercaya. |
| Versi mitmproxy/Python beda → perilaku addon beda | Kunci versi di kedua sisi (`pip install mitmproxy==<versi laptop>`); catat di changelog. |
| Frozen store/ledger pindah → prefix fresh ulang | A4 (salin state) atau terima satu cache-miss per sesi aktif. |
| IP Raspi berubah (DHCP) | Static IP / DHCP reservation di router; bat pakai hostname bila mDNS stabil. |
| Bukan cuma Antigravity ikut (kalau nanti ada yang set system-wide) | `--allow-hosts` googleapis-only sudah aktif; tetap sarankan env-proxy per-launch, bukan system-wide. |

## 4b. Fase D — Transparent mode 9router-style (ARSITEKTUR TARGET)

> Keputusan REV.2: ini pola akhir yang diinginkan — **tanpa bat script**.
> Fase A tetap dikerjakan dulu (mitmdump + addon + CA di Raspi = fondasi yang sama);
> Fase D ditumpuk di atasnya.

### Arsitektur
```
Antigravity/Copilot IDE (laptop, dibuka dari mana saja)
   │  hosts file: daily-cloudcode-pa.googleapis.com → <IP-RASPI>
   │  (klien "tidak tahu" ada proxy; TLS handshake SNI langsung)
   ▼
Raspi :443  mitmproxy --mode transparent
   ├── iptables: traffic lokal :443 → redirect ke mitmproxy
   ├── upstream asli via DNS publik (bukan hosts lokal!) → resolve googleapis
   ├── addon rtk2 rewrite (kode sama, tetap fail-open)
   └── CA sama dengan yang dipercaya laptop (dari Fase A3)
```

### Langkah

- [ ] D1. **Jalankan mitmproxy transparent di Raspi (port 443, butuh root/sudo):**
      ```
      sudo mitmdump --mode transparent --showhost \
        -s <repo>/tools/mitm/rtk2_mitm_addon.py \
        --set confdir=/home/pi/.rtk2/mitm \
        --set termlog_verbosity=warn
      ```
      Catatan: `--allow-hosts` tidak berlaku di transparent mode — filtering
      host dilakukan di iptables (D2) supaya hanya SNI googleapis yang diintercept;
      traffic lain tidak boleh sampai ke mitmproxy.
- [ ] D2. **iptables: intersep hanya SYN tujuan :443 dari luar, sisanya jalan normal.**
      ```bash
      # deteksi SNI butuh userspace; pendekatan 9router: redirect SEMUA 443 masuk
      # dari LAN ke mitmproxy, dan mitmproxy passthrough untuk SNI non-target.
      sudo iptables -t nat -A PREROUTING -i eth0 -p tcp --dport 443 \
        -j REDIRECT --to-port 443   # (mitmproxy listen 443 transparent)
      # Pastikan FORWARD/Raspi sendiri tidak loop: traffic asli keluar via
      # interface dengan policy terpisah.
      ```
      Addon ditambah guard: kalau SNI host bukan `TARGET_HOSTS` → `ctx.master`\
      `.server_connect` normal / flow di-skip (fail-open passthrough).
- [ ] D3. **DNS upstream Raspi harus bersih**: `/etc/hosts` Raspi TIDAK boleh
      berisi entry googleapis (kalau ada, mitmproxy akan menghubungi dirinya
      sendiri → loop). Upstream resolve pakai 8.8.8.8 / resolver router.
- [ ] D4. **Laptop — hosts file (per laptop, butuh admin sekali):**
      ```
      <IP-RASPI>  daily-cloudcode-pa.googleapis.com
      <IP-RASPI>  cloudcode-pa.googleapis.com
      <IP-RASPI>  aicode.googleapis.com
      ```
      Hanya domain chat yang di-redirect — Chrome/Gemini CLI/Drive tetap normal
      karena host lain tidak tersentuh. **Jangan** ubah DNS router (blast radius
      seluruh LAN + mesin non-partisipan ikut kena; per-laptop hosts memberi
      opt-in eksplisit per mesin).
- [ ] D5. Laptop tetap butuh **CA di Trusted Root** (dari A3/B1 — sudah ada di
      laptop utama). Tidak ada env proxy, tidak ada `NODE_EXTRA_CA_CERTS`
      (Electron pakai system store — terbukti dipercaya di sesi live).
- [ ] D6. **Riwayat/verifikasi E2E**: buka Antigravity dari Start Menu biasa
      (tanpa bat) → kirim chat → entry baru muncul di ledger Raspi →
      `cache_read_tokens` tetap tinggi.
- [ ] D7. Runbook D:
      - Matikan intercept di 1 laptop: hapus/komentari 3 baris hosts (butuh admin).
      - Matikan global: `sudo iptables -t nat -D PREROUTING ...` di Raspi.
      - Raspi mati: laptop dengan hosts aktif TIDAK BISA reach googleapis
        (DNS menunjuk IP mati) → catat ini sebagai trade-off yang disengaja;
        runbook D7 menyediakan perintah balikin cepat (`hosts-toggle.bat`
        admin: on/off komentar baris).

### Risiko spesifik Fase D

| Risiko | Mitigasi |
|---|---|
| Mitmproxy mati di Raspi = domain chat unreachable untuk laptop hosts-aktif (error senyap) | systemd `Restart=always`; `hosts-toggle.bat` satu klik di tiap laptop; monitor sederhana (cron ping mitmproxy port dari Raspi itu sendiri + notifikasi). |
| Transparent mode berperilaku beda antar versi mitmproxy | Kunci versi; uji D1–D2 di lab sebelum laptop lain ikut. |
| SNI passthrough untuk non-target harus benar (kalau salah, traffic non-Google di laptop itu rusak) | D4 hanya redirect 3 domain chat via hosts — traffic non-target tidak pernah sampai ke Raspi. Ini keunggulan hosts vs router DNS. |
| Laptop lain di LAN tidak sengaja kena | Tidak kena — hosts file hanya di laptop yang opt-in (D4). |
| Perintah `certutil`/hosts butuh admin | Sekali per laptop; didokumentasikan di runbook. |

## 5. Urutan eksekusi (REV.2)

1. Fase A di Raspi (fondasi: mitmdump + addon + CA + firewall) — tidak
   mengganggu setup laptop yang sedang jalan.
2. Uji A7 dari laptop via env-proxy (read-only, bat lama tak tersentuh).
3. Fase B di laptop utama (env-proxy ke Raspi) → verifikasi C1/C2.
   **Titik keputusan:** kalau angka bagus → lanjut; kalau latensi/kualitas
   buruk, Fase D tidak akan memperbaiki itu (masalahnya di Raspi, bukan mode).
4. **Fase D**: transparent mode + hosts di laptop utama (D1–D6). Setelah E2E
   terverifikasi, bat remote boleh dihapus dari rutinitas.
5. Laptop lain: D4 + D5 saja (langsung transparent, skip Fase B).
6. Bat lokal (8082 di laptop) tetap ada sebagai fallback terakhir.

## 6. Kriteria terima

- `curl` via Raspi terintercept (A7) dan chat E2E menghasilkan entry ledger di Raspi (B3).
- **Fase D**: Antigravity dibuka TANPA bat script dari Start Menu → chat menghasilkan
  entry ledger di Raspi (D6) — inilah definisi "9router-style" tercapai.
- Frozen hits tetap terjadi (`extended:false`, raw=0) setelah beberapa turn (env-proxy dan transparent mode).
- p95 latensi proxy-path dari laptop < 50ms.
- Raspi direboot → systemd auto-restart → laptop reconnect tanpa konfigurasi ulang.
- Hosts-toggle di laptop < 10 detik untuk ON/OFF (D7).
- Traffic non-googleapis di laptop hosts-aktif tetap normal (bukti: Chrome buka
  situs non-Google + `pip install` jalan).
- Bat lama (proxy lokal) masih berfungsi sebagai fallback.

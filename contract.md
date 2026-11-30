# Kontrak Sistem Hook Antigravity untuk Super-RTK

Dokumen ini merangkum kemampuan dan kontrak JSON sistem hook Antigravity berdasarkan dokumentasi resmi Antigravity dan referensi skill `agy-customizations` lokal.

---

## 1. Hook Setelah Eksekusi Tool Sebelum Hasil Masuk ke Context Percakapan

**Terverifikasi dari dokumentasi:**
* Antigravity **memiliki** event `PostToolUse` yang dijalankan segera setelah sebuah tool selesai (*"Fires after a tool completes"*).
* Namun, Antigravity **tidak memiliki** hook berjenis *output processor* / `on_tool_output` untuk menyaring hasil tool sebelum ditambahkan ke riwayat percakapan.
* Pada `PostToolUse`, payload `stdin` yang diterima hook **tidak berisi teks stdout/hasil tool** — hanya berisi metadata panggilan tool (`toolCall.id`, `toolCall.name`, `toolCall.args`), `stepIdx`, `error` (jika gagal), serta *common fields* (`conversationId`, `workspacePaths`, `transcriptPath`, `artifactDirectoryPath`, `modelName`, `lastUserInput`, `hookEventName`, `cwd`).

---

## 2. Apakah `PostToolUse` Bisa Memodifikasi/Mengganti Teks Output Tool?

**Terverifikasi dari dokumentasi:** **Tidak bisa.**
* Kontrak output (`stdout`) untuk `PostToolUse` secara eksplisit hanya mengharapkan objek JSON kosong:
  ```json
  {}
  ```
* Tidak ada field JSON output pada `PostToolUse` untuk mengubah, memotong, atau mengganti teks hasil tool yang dikirim ke model.
* `PostToolUse` murni untuk aksi pasca-eksekusi (linter, auto-formatter, cleanup, logging). Jika hook `PostToolUse` gagal dijalankan (command tidak ada, exit non-zero, timeout, atau output JSON tidak valid), kegagalannya hanya dicatat di log dan **hasil asli tool tetap dipertahankan**.

---

## 3. Apakah `PreToolUse` Bisa Menulis Ulang Command Sebelum Dieksekusi?

**Terverifikasi dari dokumentasi:** **Ya.** `PreToolUse` dapat memodifikasi argumen tool sebelum eksekusi melalui field **`overwrite`** pada output JSON `stdout`.

### A. Kontrak Eksekusi & Exit Code
* Hook bertipe `"command"` (dijalankan via `sh -c` di Unix atau `cmd /c` di Windows) dengan working directory (`cwd` proses hook) = direktori tempat `hooks.json` berada / `<plugin-root>`.
* Hook membaca JSON dari **`stdin`** dan menulis JSON ke **`stdout`**.
* **Exit code**: Harus keluar dengan exit code **`0`**. Exit code selain `0` dicatat sebagai error eksekusi hook dan **diabaikan (fail-open)**.
* Timeout default: `30` detik (dapat dikonfigurasi lewat field `timeout` per handler).

### B. Kontrak Input `PreToolUse` (`stdin`)
Semua key JSON memakai **camelCase**:

```json
{
  "toolCall": {
    "id": "toolu_01",
    "name": "run_command",
    "args": {
      "CommandLine": "npm test",
      "Cwd": "/workspace/project",
      "WaitMsBeforeAsync": 5000
    }
  },
  "stepIdx": 19,
  "conversationId": "ec33ebf9-0cba-4100-8142-c61503f6c587",
  "workspacePaths": ["/workspace/project"],
  "transcriptPath": "~/.gemini/antigravity/brain/ec33ebf9-0cba-4100-8142-c61503f6c587/.system_generated/logs/transcript.jsonl",
  "artifactDirectoryPath": "~/.gemini/antigravity/brain/ec33ebf9-0cba-4100-8142-c61503f6c587",
  "modelName": "gemini-3.6-flash-medium",
  "lastUserInput": "Fix the failing unit test",
  "hookEventName": "PreToolUse",
  "cwd": "/workspace/project"
}
```

> **Catatan**: `hookEventName`, `cwd`, dan `toolCall.id` didokumentasikan pada `agy-customizations/docs/hooks.md` lokal serta `changelog.md` CLI 1.5.4; pada tabel `docs/hooks.md` web, tiga field tersebut belum tercantum di contoh tabel tetapi sudah dikirim oleh runtime.

Nama & argumen tool bawaan terkait (terverifikasi di `docs/hooks.md`):
* `run_command`: `CommandLine`, `Cwd`, `WaitMsBeforeAsync`, `RunPersistent` (opsional), `RequestedTerminalID` (opsional)
* `view_file`: `AbsolutePath`, `StartLine` (opsional), `EndLine` (opsional), `IsSkillFile` (opsional)
* `read_url_content`: `Url`

### C. Kontrak Output `PreToolUse` (`stdout`)

```json
{
  "decision": "allow",
  "reason": "Optional explanation",
  "permissionOverrides": ["command(npm test)"],
  "overwrite": {
    "CommandLine": "rtk2 wrap -- npm test"
  }
}
```

Spesifikasi field output:
* `decision` (string, **wajib**):
  * `"allow"`: Izinkan eksekusi (delegasikan ke hook berikutnya / policy default).
  * `"auto_approve"`: Setujui otomatis ketika policy default meminta konfirmasi, tetap menghormati rule eksplisit user & review admin/sandbox. *(Tercantum di `docs/hooks.md` live; dok lokal hanya mencantumkan 4 nilai di luar ini dan `deny_unless_prior_grant`.)*
  * `"deny"`: Blokir eksekusi seketika.
  * `"ask"`: Minta persetujuan user (menghormati cache *"Always Allow"*).
  * `"force_ask"`: Selalu minta persetujuan user, mengabaikan izin ter-cache.
  * `"deny_unless_prior_grant"`: Tolak kecuali resource sudah disetujui sebelumnya.
* `reason` (string, opsional): Penjelasan yang ditampilkan ke agent atau user.
* `permissionOverrides` (array of strings, opsional): Override izin sementara, mis. `["read_file(/path)", "command(args)"]`.
* `overwrite` (object, opsional): Key-value pairs yang digabungkan dengan **shallow, top-level merge** ke `toolCall.args` sebelum eksekusi (tiap key menggantikan nilai key tersebut; nested object diganti utuh). Tool call yang dimodifikasi inilah yang benar-benar dijalankan dan dicatat.
  * **Perilaku penting**: Ketika `overwrite` mengubah argumen, sistem otomatis **menambahkan notice di awal (prepend) pada hasil tool** yang memberi tahu agent bahwa sebuah hook menulis ulang argumen, beserta nama key yang berubah.

### D. Implikasi Desain Super-RTK (**Inferensi dari kontrak terverifikasi**)
* Untuk **`run_command`**: Menulis ulang `overwrite.CommandLine` (mis. membungkus command lewat binary `rtk2` agar `rtk2` mengeksekusi command, mengondensasi stdout/stderr, lalu mencetak hasil ringkas ke stdout) **berfungsi penuh mencegah model melihat byte mentah**.
* Untuk **`view_file` dan `read_url_content`**: Karena tidak ada hook pasca-baca yang bisa menyaring output, `PreToolUse.overwrite` hanya bisa mengganti argumen input (`AbsolutePath`/`StartLine`/`EndLine`/`Url`). Artinya, `PreToolUse` **tidak dapat** langsung menyaring isi mentah hasil pembacaan `view_file` atau `read_url_content` bawaan kecuali dengan mem-`deny` panggilan tersebut (dan mengarahkan agent memakai wrapper command/MCP) atau mengalihkan `AbsolutePath` ke file hasil kondensasi (yang akan memicu notice perubahan `AbsolutePath`).

---

## 4. Lokasi Dokumentasi & Referensi Schema

**Terverifikasi:**
* **Dokumentasi Resmi Online**:
  * Hooks (event, matcher, schema `hooks.json`, kontrak `stdin`/`stdout`): https://antigravity.google/docs/hooks (Markdown: https://antigravity.google/docs/hooks.md)
  * Authoring plugin & kontrak exit code hook: https://antigravity.google/docs/build-plugins.md dan https://antigravity.google/docs/plugins.md
  * Scope & discovery `hooks.json`: https://antigravity.google/docs/customization-discovery.md
  * Python SDK Lifecycle Hooks (API Python `@hooks.*`, berbeda dari `hooks.json` plugin): https://antigravity.google/docs/sdk/lifecycle.md
  * Indeks seluruh halaman docs: https://antigravity.google/llms.txt
* **Dokumentasi Lokal Bawaan (Skill `agy-customizations`)**:
  * `C:\Users\prisw\.gemini\antigravity\builtin\skills\agy-customizations\docs\hooks.md`
  * `C:\Users\prisw\.gemini\antigravity\builtin\skills\agy-customizations\docs\plugins.md`
  * `C:\Users\prisw\.gemini\antigravity\builtin\skills\agy-customizations\SKILL.md`

---

## 5. Perbedaan Antar Antigravity App, IDE, CLI, dan Extension VS Code

**Terverifikasi dari dokumentasi:**
* **Penulisan ulang output tool**: **Tidak didukung di salah satu pun** dari keempatnya (`PostToolUse` hanya menerima `{}` di sistem hook `hooks.json`).
* **Dukungan `hooks.json` & `PreToolUse.overwrite`**: Halaman resmi `docs/hooks.md` menyatakan fitur ini tersedia seragam di keempatnya:
  `Available on: Antigravity App, Antigravity CLI, IDE extensions (VS Code, Visual Studio, Eclipse, JetBrains, Android Studio, Zed, Xcode), Antigravity IDE`
  * Pada **VS Code extension**, ekstensi menjalankan background server `agy` (`agy --hub`) yang sama (`docs/ide/extensions/vscode.md`).
  * Di **Changelog CLI**, execution harness dikonsolidasikan ke satu execution path untuk perilaku tool, hook, dan prompt yang konsisten.
* **Perbedaan antar-surface yang terdokumentasi**:
  1. Nilai `<app_data_dir>` pada `transcriptPath` / `artifactDirectoryPath`:
     * **Antigravity App**: `~/.gemini/antigravity`
     * **Antigravity CLI**: `~/.gemini/antigravity-cli`
     * **Antigravity IDE**: `~/.gemini/antigravity-ide`
  2. Lokasi config & UI:
     * Semuanya membaca `.agents/hooks.json` (workspace), `~/.gemini/config/hooks.json` (global), dan `hooks.json` di root plugin (CLI menegaskan `~/.gemini/antigravity-cli/settings.json` tidak memuat hooks).
     * UI pengelolaan: App via **Customizations > Installed**; IDE via **… > Customizations > Hooks**; CLI via `/hooks`.
* **Batas verifikasi**: Dokumentasi tidak merinci tabel kompatibilitas versi per ekstensi VS Code/IDE apakah terdapat jeda rilis antara binary `agy` yang dibundel di extension VS Code vs CLI standalone untuk field terbaru seperti `auto_approve` atau `overwrite`.

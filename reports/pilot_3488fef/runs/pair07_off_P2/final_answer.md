Berdasarkan kode aktual pada translator Gemini ke OpenAI Responses API di [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py), berikut mekanisme teknis untuk kelima bagian tersebut:

---

### 1. Clamping `reasoning.effort` untuk Backend Codex vs OpenAI Resmi
- **File & simbol utama:**
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L25-L56): `CODEX_SUPPORTED_EFFORTS`, `OFFICIAL_OPENAI_RESPONSES_EFFORTS`, `_EFFORT_ORDER`, `resolve_responses_effort()`
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L347-L352): pemanggilan di dalam `gemini_to_openai_responses()`
- **Cara kerja:**
  1. `gemini_to_openai_responses()` memanggil `generation_limits(gemini_req, model, effort)`. Jika `model.reasoning` aktif dan `eff` tidak kosong serta bukan `"off"`, translator memanggil `resolve_responses_effort(eff, codex_backend=codex_backend, model_efforts=model.thinking_efforts)` lalu mengisi `payload["reasoning"] = {"effort": eff, "summary": "auto"}` (dan menambahkan `payload["include"] = ["reasoning.encrypted_content"]` jika `model.preserve_reasoning` aktif).
  2. Di dalam `resolve_responses_effort()`, daftar tangga effort (`ladder`) dipilih berdasarkan backend:
     - **Backend Codex (`codex_backend=True`):** `CODEX_SUPPORTED_EFFORTS = ("low", "medium", "high", "xhigh")` (tidak mendukung `"none"` maupun `"minimal"`).
     - **OpenAI resmi (`codex_backend=False`):** `OFFICIAL_OPENAI_RESPONSES_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")`.
  3. Jika `model_efforts` (`model.thinking_efforts`) tersedia, `allowed` disaring menjadi irisan `ladder` dan `model_efforts` (jatuh kembali ke `ladder` jika irisan kosong).
  4. Nilai `eff` dinormalisasi lebih dulu:
     - `"none"` → menjadi `"low"` pada `codex_backend=True`, atau tetap `"none"` pada OpenAI resmi.
     - `"max"` atau `"ultra"` → menjadi `"xhigh"` jika `"xhigh"` ada di `allowed`, selain itu `"high"`.
     - `"minimal"` → menjadi `"low"` jika `"minimal"` tidak ada di `allowed`.
  5. Jika hasil normalisasi belum termasuk dalam `allowed`, fungsi melakukan clamping menggunakan peringkat `_EFFORT_ORDER = {"none": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5}` (default target ke peringkat `"medium"`/`3` bila tidak dikenal) dengan memilih kandidat di `allowed` yang selisih peringkatnya paling kecil; jika seri, peringkat yang lebih rendah dipilih (`min(allowed, key=lambda cand: (abs(...), rank))`).

---

### 2. Sanitasi Item Replay pada Mode Stateless (`store=false`)
- **File & simbol utama:**
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L28): `_SERVER_REPLAY_ID_PREFIXES`
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L59-L76): `sanitize_codex_replay_items()`
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L275-L326): pemadanan tool yatim dan penyusunan payload di `gemini_to_openai_responses()`
- **Cara kerja:**
  1. Payload selalu dikirim dengan `"store": False` (L324).
  2. Sebelum sanitasi ID, `gemini_to_openai_responses()` lebih dulu menetralkan item tool yang tidak berpasangan (`call_id` di `function_call` vs `function_call_output`, L277-L304) untuk menghindari HTTP 400 `"No tool output found for function call"`:
     - `function_call` tanpa `function_call_output` pasangannya diubah menjadi pesan `role: "assistant"` berisi `output_text` `"[Previous tool call: <name>]"`.
     - `function_call_output` tanpa `function_call` pasangannya diubah menjadi pesan `role: "user"` berisi `input_text` `"[Tool output]: <output>"`.
  3. Selanjutnya `sanitize_codex_replay_items(sanitized_items, store=False)` (L305) membersihkan item replay:
     - Membuang item non-`dict` dan seluruh item dengan `type == "item_reference"` (referensi objek sisi server tidak berlaku saat stateless).
     - Karena `store=False`, jika item memiliki `id` string yang diawali salah satu dari `_SERVER_REPLAY_ID_PREFIXES = ("rs_", "fc_", "resp_", "msg_")`, key `"id"` dihapus dari item tersebut.
  4. Untuk *reasoning replay* stateless (L200-L210 & L514-L522), jika `model.preserve_reasoning` aktif dan ada `function_call`, blok `reasoning` terenkripsi dari `ReplayCache` (`cache.lookup_responses_reasoning(...)`) disisipkan ulang sebelum `function_call` hanya dengan field `type`, `encrypted_content`, dan opsional `summary` (tanpa ID server).

---

### 3. Syarat Model yang Memakai `role: "developer"` di Awal
- **File & simbol utama:**
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L23): `_GPT_NUMERIC_RE`
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L79-L86): `uses_developer_prefix()`
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L127-L140): logika penempatan di `gemini_to_openai_responses()`
- **Cara kerja:**
  1. `uses_developer_prefix(model_id)` menormalkan `model_id` (`strip().lower()`), mengambil segmen setelah `/` terakhir, lalu mencocokkannya dengan regex `_GPT_NUMERIC_RE = re.compile(r"^gpt-(\d+)\.(\d+)(?:$|[-\s_.])", re.I)`. Fungsi ini mengembalikan `True` hanya jika `(major, minor) >= (6, 2)` (model numerik GPT `>= 6.2`).
  2. Di `gemini_to_openai_responses()`, pesan pembuka `{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": developer_prefix}]}` ditambahkan ke `input_items[0]` **hanya jika semua kondisi berikut terpenuhi**:
     - `codex_backend` bernilai `True`
     - `prompt_cache_control` bernilai `True`
     - `skip_cache` bernilai `False` (`not skip_cache`)
     - `instructions` (gabungan `extract_system_text(gemini_req)` dan `model.system_prompt`) tidak kosong
     - `uses_developer_prefix(model.id)` mengembalikan `True`
  3. Saat kondisi di atas aktif, `instructions` dipindahkan ke pesan `developer` tersebut, sedangkan field top-level `payload["instructions"]` diisi string tetap `"You are a helpful coding assistant."`. (Jika `codex_backend=True` dan `instructions` kosong, top-level `instructions` juga diset `"You are a helpful coding assistant."`).

---

### 4. Pembuatan `prompt_cache_key` yang Stabil
- **File & simbol utama:**
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L99-L106): `_derive_prompt_cache_key()` (dipakai pada L325)
  - [sessions.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/sessions.py#L17-L34): `conversation_key()`
  - [prompt_inspector.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/prompt_inspector.py#L1698-L1711): `extract_session_pin_key()`
  - [gateway.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L392-L395): penerusan ke header sesi Codex
- **Cara kerja:**
  1. `_derive_prompt_cache_key(model_id, instructions, gemini_req)` memanggil `conversation_key(gemini_req)` untuk mendapatkan identitas percakapan yang stabil:
     - `conversation_key()` memeriksa teks dari `systemInstruction` (`system_instruction`) dan 4 elemen pertama `contents` (`contents[:4]`) secara berurutan terhadap pola `Conversation ID:\s*([A-Za-z0-9_-]+)` (`"conv:<id>"`) lalu `\bfb_sid=([A-Za-z0-9_-]+)` (`"sid:<id>"`).
     - Jika tidak ada kecocokan, ia memanggil `extract_session_pin_key(request, contents)` yang mengecek pola `_CONV_ID_RE` pada part sistem, dan bila tetap kosong, menghitung hash JSON kanonik atas `contents[0]` menjadi `"msg0:" + sha256[:20]`.
  2. Jika `identity` ditemukan, `seed` dibentuk sebagai `f"fb-byom|{model_id}|{identity}"`; jika `identity` kosong, `seed` fallback ke `f"fb-byom|{model_id}|{instructions}"`.
  3. `seed` di-hash dengan `str(uuid.uuid5(uuid.NAMESPACE_URL, seed))` dan dimasukkan ke `payload["prompt_cache_key"]`.
  4. Pada jalur Codex di [gateway.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L392-L395), nilai `prompt_cache_key` ini juga diisikan ke header HTTP `session-id` dan `session_id` (via `headers.setdefault`).

---

### 5. Kapan Tool Call Baru Boleh Dirilis pada Stream SSE
- **File & simbol utama:**
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L405-L463): `iter_openai_responses_sse_to_gemini()`
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L466-L530): `openai_responses_to_gemini_unary()`
- **Cara kerja:**
  1. Berbeda dengan delta teks (`response.output_text.delta`) dan delta reasoning (`response.reasoning_summary_text.delta` / `response.reasoning_text.delta`) yang langsung di-yield saat diterima, **tool call ditahan dan tidak dirilis sebelum event terminal yang valid**:
     - Saat event `response.output_item.done` diterima untuk `item["type"] == "function_call"` (L434-L443), translator memvalidasi `call_id`/`id`, `name`, dan validitas JSON `arguments` (`parse_json_args`), memastikan tidak ada definisi ulang yang bertentangan, lalu **menyimpannya di buffer `pending[cid] = item`** tanpa meng-yield chunk ke klien.
  2. Tool call baru **dirilis pada event terminal** `"response.completed"`, `"response.done"`, atau `"response.incomplete"` (L444-L462):
     - Objek `evt.get("response")` dikonversi oleh `openai_responses_to_gemini_unary()`, yang hanya memproses `function_call` dari `output` jika `status == "completed"` (yang memetakan `finishReason` menjadi `"STOP"`). Status `"incomplete"` hanya diterima jika alasannya `"max_output_tokens"` atau `"content_filter"` (menghasilkan `MAX_TOKENS` / `SAFETY`).
     - Di `iter_openai_responses_sse_to_gemini()`, item `pending` dinormalisasi (`normalize_outgoing_tool_call`) dan ditambahkan ke `parts` **hanya jika `candidate["finishReason"] == "STOP"`** (L453-L460), setelah memastikan tidak ada konflik dengan `functionCall` dari payload terminal.
  3. Chunk berisi `parts` (termasuk `functionCall`), `finish_reason`, dan `usage` di-yield sekali lalu fungsi `return`. Jika stream berakhir (`[DONE]` atau EOF) tanpa salah satu event terminal tersebut, fungsi melempar `UpstreamProtocolError("Responses stream ended without a terminal response")` (L463) sehingga tool call di `pending` tidak pernah dirilis.
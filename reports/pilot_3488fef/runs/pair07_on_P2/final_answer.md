Berdasarkan kode aktual di repositori ini, berikut penjelasan teknis untuk kelima mekanisme pada translator Gemini ke OpenAI Responses API:

---

### 1. Clamping `reasoning effort` (Codex vs OpenAI Resmi)
- **File & Simbol:**
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L25-L56): `CODEX_SUPPORTED_EFFORTS`, `OFFICIAL_OPENAI_RESPONSES_EFFORTS`, `_EFFORT_ORDER`, `resolve_responses_effort`, serta pemanggilannya di [`gemini_to_openai_responses`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L347-L352).
  - [_request.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/_request.py#L62-L80): `generation_limits`.
- **Mekanisme:**
  1. `generation_limits` menentukan `eff` awal dari argumen `effort` (atau `model.default_thinking_level` jika `model.reasoning` aktif) dan mengizinkan `thinkingConfig.thinkingLevel` pada request Gemini untuk menurunkan—tetapi tidak menaikkan—rank effort tersebut.
  2. Di `gemini_to_openai_responses`, jika `model.reasoning` aktif dan `eff` tidak kosong serta bukan `"off"`, dilakukan clamping melalui `resolve_responses_effort(eff, codex_backend=codex_backend, model_efforts=model.thinking_efforts)`:
     - **Tangga backend (`ladder`):**
       - `codex_backend=True` → `CODEX_SUPPORTED_EFFORTS = ("low", "medium", "high", "xhigh")`
       - `codex_backend=False` → `OFFICIAL_OPENAI_RESPONSES_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")`
     - **Filter per model (`allowed`):** `model_efforts` dinormalisasi (`strip().lower()`), lalu `allowed` diambil sebagai irisan dari `ladder` yang tercantum di `model_efforts` (jika kosong atau irisannya kosong, fallback ke seluruh `ladder`).
     - **Pemetaan alias/batas awal:**
       - `"none"` dipetakan ke `"low"` bila `codex_backend=True`, atau tetap `"none"` bila `codex_backend=False`.
       - `"max"` / `"ultra"` dipetakan ke `"xhigh"` jika `"xhigh" in allowed`, selain itu ke `"high"`.
       - `"minimal"` dipetakan ke `"low"` jika `"minimal" not in allowed`.
     - **Clamping terdekat (`_EFFORT_ORDER`):** jika `eff` masih belum ada di `allowed`, dipilih kandidat di `allowed` dengan jarak minimum terhadap rank `_EFFORT_ORDER` (`{"none": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5}`; default `target_rank` bila tidak dikenal adalah `3` / `"medium"`). Jika terjadi seri (*tie*), dipilih rank yang sama atau lebih rendah.

---

### 2. Sanitasi Item Replay saat Mode Stateless (`store=false`)
- **File & Simbol:**
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L28): `_SERVER_REPLAY_ID_PREFIXES`
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L59-L76): `sanitize_codex_replay_items`
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L275-L324): sanitasi pasangan orphan + pemanggilan di `gemini_to_openai_responses` (`payload["store"] = False`).
- **Mekanisme:**
  1. Sebelum sanitasi stateless, `gemini_to_openai_responses` memeriksa `call_id` milik `function_call` dan `function_call_output`. Item yang yatim (*orphaned*—tidak memiliki pasangan `call_id` yang cocok) diubah menjadi `message` teks biasa (`[Previous tool call: ...]` untuk assistant atau `[Tool output]: ...` untuk user) agar Responses API tidak menolak dengan HTTP 400.
  2. Kemudian dipanggil `sanitize_codex_replay_items(sanitized_items, store=False)`:
     - Melewati entri yang bukan `dict`.
     - Membuang semua item dengan `item.get("type") == "item_reference"`.
     - Karena `store=False`, untuk setiap item yang memiliki `"id"` bertipe `str` dengan awalan di `_SERVER_REPLAY_ID_PREFIXES = ("rs_", "fc_", "resp_", "msg_")`, key `"id"` dihapus dari dictionary item tersebut sehingga ID buatan server tidak dikirim ulang pada mode stateless.

---

### 3. Syarat Model yang Memakai Role `developer` di Awal
- **File & Simbol:**
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L23): `_GPT_NUMERIC_RE`
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L79-L86): `uses_developer_prefix`
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L127-L140): logika penempatan di `gemini_to_openai_responses`.
- **Mekanisme:**
  - **Syarat ID model (`uses_developer_prefix`):** `model_id` dibersihkan (`strip().lower()`), diambil segmen setelah `/` terakhir (`rsplit("/", 1)[-1]`), lalu dicocokkan dengan `_GPT_NUMERIC_RE` (`^gpt-(\d+)\.(\d+)(?:$|[-\s_.])`, case-insensitive). Model harus memiliki versi numerik `(major, minor) >= (6, 2)`.
  - **Syarat runtime di `gemini_to_openai_responses`:** semua kondisi berikut harus terpenuhi:
    1. `codex_backend` bernilai `True`
    2. `prompt_cache_control` bernilai `True`
    3. `skip_cache` bernilai `False`
    4. `instructions` (gabungan `extract_system_text(gemini_req)` dan `model.system_prompt`) tidak kosong
    5. `uses_developer_prefix(model.id)` bernilai `True`
  - Jika terpenuhi, `instructions` dimasukkan sebagai item pertama `input_items` ber-role `"developer"` (`{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": developer_prefix}]}`), sedangkan field top-level `payload["instructions"]` diset menjadi `"You are a helpful coding assistant."`.

---

### 4. Pembuatan `prompt_cache_key` yang Stabil
- **File & Simbol:**
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L99-L106): `_derive_prompt_cache_key` (diset ke `payload["prompt_cache_key"]` di [L325](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L325)).
  - [sessions.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/sessions.py#L17-L34): `conversation_key`.
  - [prompt_inspector.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/prompt_inspector.py#L1698-L1711): `extract_session_pin_key`.
  - [gateway.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L392-L395): propagasi ke header Codex (`session-id`, `session_id`).
- **Mekanisme:**
  1. `_derive_prompt_cache_key(model_id, instructions, gemini_req)` memanggil `conversation_key(gemini_req)` untuk mendapatkan `identity` percakapan:
     - `conversation_key` memindai teks dari `systemInstruction` / `system_instruction` dan hingga 4 pesan pertama (`contents[:4]`) untuk mencari pola eksplisit `Conversation ID:\s*([A-Za-z0-9_-]+)` (`"conv:<id>"`) atau `\bfb_sid=([A-Za-z0-9_-]+)` (`"sid:<id>"`).
     - Jika tidak ketemu, jatuh ke `extract_session_pin_key(request, contents)`, yang mengecek `_CONV_ID_RE` pada bagian system lalu fallback ke `"msg0:" + sha256(json_terurut_contents[0])[:20]`.
  2. Jika `identity` ditemukan, dibentuk `seed = f"fb-byom|{model_id}|{identity}"`; jika kosong, fallback ke `seed = f"fb-byom|{model_id}|{instructions}"`.
  3. Nilai finalnya adalah `str(uuid.uuid5(uuid.NAMESPACE_URL, seed))` yang deterministik lintas-turn. Untuk `is_codex`, `gateway.py` juga menyalin nilai `prompt_cache_key` ini ke header `session-id` dan `session_id` (via `setdefault`).

---

### 5. Kapan Tool Call Baru Boleh Dirilis pada Stream SSE
- **File & Simbol:**
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L405-L463): `iter_openai_responses_sse_to_gemini`.
  - [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L466-L530): `openai_responses_to_gemini_unary`.
- **Mekanisme:**
  1. Selama streaming, `response.output_text.delta` dan `response.reasoning_summary_text.delta` / `response.reasoning_text.delta` langsung di-`yield` sebagai chunk Gemini.
  2. Ketika event `response.output_item.done` datang untuk `item` bertipe `"function_call"`, identitas (`call_id` atau `id`, `name`) serta argumen JSON-nya divalidasi (`parse_json_args`), lalu item tersebut **ditahan di buffer lokal `pending[cid]`** dan **belum** di-`yield` (jika `cid` yang sama muncul lagi dengan isi berbeda, dilempar `UpstreamProtocolError("Conflicting function call")`).
  3. Tool call **baru boleh dirilis** saat stream menerima **event terminal yang valid**: `response.completed`, `response.done`, atau `response.incomplete`:
     - Payload `evt.get("response")` harus lolos validasi `openai_responses_to_gemini_unary` (tidak ada `error`, `output` berupa list, `status` adalah `"completed"` atau `"incomplete"` dengan reason `"max_output_tokens"` / `"content_filter"`). Di dalam `openai_responses_to_gemini_unary` sendiri, `function_call` dari `response.output` hanya diterima bila `status == "completed"`.
     - Item yang tertahan di `pending` hanya digabungkan ke `parts` untuk di-`yield` bila `candidate["finishReason"] == "STOP"` (yaitu `status == "completed"`), dan jika `cid` sudah ada di `calls` hasil konversi `response.output`, isinya wajib identik (`Conflicting completed function call` bila berbeda).
  4. Jika stream menerima `response.failed` / `error`, atau berakhir (`[DONE]` / EOF) tanpa event terminal tersebut, dilempar error (`build_upstream_stream_error` atau `UpstreamProtocolError("Responses stream ended without a terminal response")`) sehingga tool call di `pending` tidak pernah dirilis.
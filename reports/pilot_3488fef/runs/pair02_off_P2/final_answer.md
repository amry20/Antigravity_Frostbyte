Berikut penjelasan teknis berdasarkan implementasi aktual translator Gemini ke OpenAI Responses API di [src/frostbyte/byom/translators/openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py) beserta modul pendukungnya:

---

### 1. Clamping Reasoning Effort (Backend Codex vs OpenAI Resmi)
- **Simbol utama:** [`resolve_responses_effort`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L31-L56), konstanta [`CODEX_SUPPORTED_EFFORTS`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L25) & [`OFFICIAL_OPENAI_RESPONSES_EFFORTS`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L26), [`_EFFORT_ORDER`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L27), dan [`generation_limits`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/_request.py#L62-L80).
- **Mekanisme:**
  1. Di [`gemini_to_openai_responses`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L347-L352), `generation_limits(gemini_req, model, effort)` lebih dulu menghitung `eff` awal (dari `effort` atau `model.default_thinking_level` bila `model.reasoning` aktif, serta boleh diturunkan oleh `thinkingLevel` dari request jika rank-nya lebih rendah).
  2. Bila `model.reasoning` aktif, `eff` non-kosong, dan `eff != "off"`, `resolve_responses_effort(eff, codex_backend=codex_backend, model_efforts=model.thinking_efforts)` memilih *ladder* backend:
     - **Codex (`codex_backend=True`):** `("low", "medium", "high", "xhigh")` — `"none"` dan `"minimal"` tidak didukung.
     - **OpenAI resmi (`codex_backend=False`):** `("none", "minimal", "low", "medium", "high", "xhigh")`.
  3. Jika `model.thinking_efforts` dikonfigurasi, daftar `allowed` disaring ke irisan `ladder` dengan `model_efforts` (fallback ke `ladder` bila irisan kosong).
  4. Normalisasi alias & batas bawah/atas:
     - `"none"` → di-clamp ke `"low"` jika `codex_backend=True`, atau tetap `"none"` jika `False`.
     - `"max"` / `"ultra"` → `"xhigh"` bila `"xhigh" in allowed`, selain itu `"high"`.
     - `"minimal"` → jika `"minimal" not in allowed`, dipetakan ke `"low"`.
  5. Jika hasil normalisasi belum ada di `allowed`, dipilih kandidat dari `allowed` dengan jarak rank terdekat di `_EFFORT_ORDER` (`{"none": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5}`, default rank `3`), dengan tie-breaker memilih rank yang lebih rendah (`min(allowed, key=lambda cand: (abs(... - target_rank), ...))`).
  6. Hasil akhirnya ditulis ke `payload["reasoning"] = {"effort": eff, "summary": "auto"}` (ditambah `payload["include"] = ["reasoning.encrypted_content"]` bila `model.preserve_reasoning` aktif).

---

### 2. Sanitasi Item Replay pada Mode Stateless (`store=false`)
- **Simbol utama:** [`sanitize_codex_replay_items`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L59-L76), [`_SERVER_REPLAY_ID_PREFIXES`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L28), serta sanitasi pasangan tool call di [`gemini_to_openai_responses`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L275-L305).
- **Mekanisme:**
  - Payload selalu memaksa `"store": False` ([`openai_responses.py#L324`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L324)).
  - Sebelum sanitasi replay ID, `gemini_to_openai_responses` men-sanitasi *orphaned* `function_call` / `function_call_output` (mengubahnya menjadi pesan teks `assistant` `[Previous tool call: ...]` atau pesan teks `user` `[Tool output]: ...` agar tidak memicu HTTP 400).
  - Setelah itu [`sanitize_codex_replay_items(sanitized_items, store=False)`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L305) memproses setiap item:
    1. Mengabaikan elemen non-`dict`.
    2. Membuang seluruh item dengan `item.get("type") == "item_reference"` (referensi item sisi server tidak valid saat stateless).
    3. Karena `store=False`, jika `item.get("id")` adalah string yang berawalan salah satu dari `_SERVER_REPLAY_ID_PREFIXES` (`"rs_"`, `"fc_"`, `"resp_"`, `"msg_"`), field `"id"` dihapus dari item tersebut (`{k: v for k, v in item.items() if k != "id"}`), sementara field seperti `call_id` tetap dipertahankan.

---

### 3. Syarat Model yang Memakai Role `developer` di Awal
- **Simbol utama:** [`uses_developer_prefix`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L79-L86), [`_GPT_NUMERIC_RE`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L23), dan [`gemini_to_openai_responses`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L127-L140).
- **Mekanisme:**
  - `uses_developer_prefix(model_id)` menormalisasi `model_id` (`strip().lower().rsplit("/", 1)[-1]`) lalu mencocokkannya dengan `^gpt-(\d+)\.(\d+)(?:$|[-\s_.])`. Fungsi hanya mengembalikan `True` untuk model GPT numerik dengan `(major, minor) >= (6, 2)`.
  - Pesan awal `{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": developer_prefix}]}` hanya disisipkan ke awal `input_items` bila **semua** kondisi di [baris 128](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L128) terpenuhi:
    1. `codex_backend` adalah `True`,
    2. `prompt_cache_control` adalah `True`,
    3. `skip_cache` adalah `False`,
    4. `instructions` (gabungan system instruction request dan `model.system_prompt`) tidak kosong, dan
    5. `uses_developer_prefix(model.id)` mengembalikan `True`.
  - Ketika syarat ini terpenuhi, isi `instructions` dipindah ke pesan `developer` tersebut, dan `payload["instructions"]` diisi string pendek `"You are a helpful coding assistant."`.

---

### 4. Pembuatan `prompt_cache_key` yang Stabil
- **Simbol utama:** [`_derive_prompt_cache_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L99-L106), [`conversation_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/sessions.py#L17-L34), [`extract_session_pin_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/prompt_inspector.py#L1698-L1711), serta penerusan header di [`gateway.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L392-L395).
- **Mekanisme:**
  1. `_derive_prompt_cache_key` memanggil `conversation_key(gemini_req)` yang mencari identitas percakapan berurutan dari:
     - Regex `Conversation ID:\s*([A-Za-z0-9_-]+)` (prefix `"conv:"`) atau `\bfb_sid=([A-Za-z0-9_-]+)` (prefix `"sid:"`) pada `systemInstruction`/`system_instruction` dan 4 pesan pertama `contents` (`contents[:4]`).
     - Jika tidak ditemukan, fallback ke `extract_session_pin_key(request, contents)`, yang memeriksa `conv:` pada system parts, atau mengambil SHA-256 20 hex awal dari JSON kanonik (`sort_keys=True`, compact separators) pesan pertama `contents[0]` dengan prefix `"msg0:"`.
  2. Seed string dibentuk sebagai `f"fb-byom|{model_id}|{identity}"` bila `identity` ada, atau fallback `f"fb-byom|{model_id}|{instructions}"` jika kosong.
  3. Seed diubah secara deterministik menjadi UUID5 lewat `str(uuid.uuid5(uuid.NAMESPACE_URL, seed))` dan dimasukkan ke `payload["prompt_cache_key"]`. Untuk `is_codex` di [`gateway.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L392-L395), nilai ini juga diset sebagai default header HTTP `session-id` dan `session_id`.

---

### 5. Kapan Tool Call Baru Boleh Dirilis pada Stream SSE
- **Simbol utama:** [`iter_openai_responses_sse_to_gemini`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L405-L463) dan [`openai_responses_to_gemini_unary`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L466-L530).
- **Mekanisme:**
  - Delta teks (`response.output_text.delta`) dan delta reasoning (`response.reasoning_summary_text.delta`, `response.reasoning_text.delta`) langsung di-yield saat event diterima.
  - Sebaliknya, ketika event `response.output_item.done` membawa item `type == "function_call"`, tool call **belum dirilis**—item hanya divalidasi (`call_id`/`id` dan `name` wajib non-kosong, `parse_json_args` valid, tidak konflik dengan entri sebelumnya) lalu ditahan di dict `pending[cid]`.
  - Tool call **baru boleh dirilis** hanya setelah stream mencapai **event terminal yang valid** (`response.completed`, `response.done`, atau `response.incomplete`) **dan** status respons akhirnya menghasilkan `finishReason == "STOP"` (yakni `status == "completed"` pada `openai_responses_to_gemini_unary`):
    - Di `openai_responses_to_gemini_unary`, item `function_call` pada `output` hanya diproses jika `status == "completed"` ([baris 505](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L505)).
    - Kembali di `iter_openai_responses_sse_to_gemini` ([baris 453-460](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L453-L460)), item di `pending` hanya dikonversi (via `normalize_outgoing_tool_call` dan `make_gemini_function_call_part`) dan digabungkan untuk di-yield jika `candidate["finishReason"] == "STOP"` (serta dipastikan tidak berkonflik dengan `calls` dari objek response terminal).
    - Jika `status == "incomplete"` (`finishReason` menjadi `"MAX_TOKENS"` atau `"SAFETY"`), item `pending` tidak dirilis; jika stream menemui `response.failed`/`error` atau berakhir/`[DONE]` tanpa event terminal, fungsi melempar `UpstreamProtocolError` (atau error upstream dari `build_upstream_stream_error`).
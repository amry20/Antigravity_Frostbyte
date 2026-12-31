Berdasarkan implementasi di [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py) dan modul pendukungnya di `src/frostbyte/byom/`, berikut mekanisme teknis untuk kelima aspek tersebut:

---

### 1. Clamping Reasoning Effort: Backend Codex vs OpenAI Resmi
Ditangani oleh [`resolve_responses_effort`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L31-L56) dan dipanggil di [`gemini_to_openai_responses`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L347-L352) ketika `model.reasoning` aktif serta `eff` (dari `generation_limits`) tidak kosong dan bukan `"off"`.

* **Pemilihan tangga (*ladder*) dasar**:
  * `codex_backend=True` → `CODEX_SUPPORTED_EFFORTS = ("low", "medium", "high", "xhigh")`.
  * `codex_backend=False` (OpenAI resmi) → `OFFICIAL_OPENAI_RESPONSES_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")`.
* **Filter per model**: Jika `model_efforts` (`model.thinking_efforts`) terisi, himpunan `allowed` disaring menjadi irisan `ladder` dengan `model_efforts` yang sudah dinormalisasi (`strip().lower()`). Jika hasil irisan kosong, fallback ke `ladder` penuh.
* **Pemetaan & *clamping***:
  * `"none"` → menjadi `"low"` jika `codex_backend=True`, atau tetap `"none"` jika `False`.
  * `"max"` atau `"ultra"` → menjadi `"xhigh"` jika `"xhigh" in allowed`, selain itu `"high"`.
  * `"minimal"` → menjadi `"low"` jika `"minimal" not in allowed`.
  * Jika setelah pemetaan nilai `eff` masih belum ada di `allowed`, fungsi memilih elemen `allowed` terdekat berdasarkan peringkat `_EFFORT_ORDER` (`{"none": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5}`, default target `"medium"` = `3`) dengan *tie-breaker* memilih peringkat yang sama atau lebih rendah:
    `min(allowed, key=lambda cand: (abs(_EFFORT_ORDER.get(cand, 3) - target_rank), _EFFORT_ORDER.get(cand, 3)))`.
* Hasilnya ditulis ke `payload["reasoning"] = {"effort": eff, "summary": "auto"}` (ditambah `payload["include"] = ["reasoning.encrypted_content"]` bila `model.preserve_reasoning` aktif).

---

### 2. Sanitasi Item Replay pada Mode Stateless (`store=false`)
Ditangani di [`gemini_to_openai_responses`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L275-L326) bersama [`sanitize_codex_replay_items`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L59-L76).

* Payload selalu menetapkan `"store": False` ([L324](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L324)).
* **Sebelum `sanitize_codex_replay_items`**:
  * Jika `model.preserve_reasoning` dan ada `func_calls`, reasoning terenkripsi (`{"type": "reasoning", "encrypted_content": ..., "summary": ...}` tanpa ID server, yang disimpan oleh [`openai_responses_to_gemini_unary`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L511-L522)) disuntikkan kembali via `cache.lookup_responses_reasoning(...)` ([L201-L210](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L201-L210)).
  * Pasangan `function_call` dan `function_call_output` yang yatim (*orphaned*) dinetralkan menjadi pesan teks biasa agar Responses API tidak mengembalikan HTTP 400 ([L277-L304](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L277-L304)).
* **`sanitize_codex_replay_items(sanitized_items, store=False)`** ([L305](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L305)):
  * Mengabaikan item yang bukan `dict`.
  * Membuang seluruh item bertipe `"item_reference"`.
  * Saat `store=False` (`not store`), jika `item.get("id")` berupa string dengan salah satu prefiks server `_SERVER_REPLAY_ID_PREFIXES = ("rs_", "fc_", "resp_", "msg_")`, key `"id"` dihapus dari dict item tersebut.

---

### 3. Syarat Model yang Memakai Role `developer` di Awal
Ditangani oleh [`uses_developer_prefix`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L79-L86) dan kondisi penyisipan di [`gemini_to_openai_responses`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L127-L140).

* **Syarat ID model (`uses_developer_prefix`)**:
  * `model_id` dinormalisasi (`strip().lower().rsplit("/", 1)[-1]`) lalu dicocokkan dengan regex `_GPT_NUMERIC_RE = re.compile(r"^gpt-(\d+)\.(\d+)(?:$|[-\s_.])", re.I)`.
  * Bernilai `True` hanya jika `(major, minor) >= (6, 2)`.
* **Syarat penuh di `gemini_to_openai_responses` ([L128](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L128))**:
  Semua kondisi berikut harus terpenuhi:
  1. `codex_backend` adalah `True`
  2. `prompt_cache_control` adalah `True` (berasal dari `cfg.routing.prompt_cache_control` di [`gateway.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L387))
  3. `skip_cache` adalah `False`
  4. `instructions` (gabungan `extract_system_text(gemini_req)` dan `model.system_prompt`) tidak kosong
  5. `uses_developer_prefix(model.id)` mengembalikan `True`
* Jika terpenuhi, teks `instructions` dipindah menjadi item pertama `input_items` dengan `{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": developer_prefix}]}`, dan `payload["instructions"]` diganti string tetap `"You are a helpful coding assistant."`.

---

### 4. Pembuatan `prompt_cache_key` yang Stabil
Ditangani oleh [`_derive_prompt_cache_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L99-L106), [`conversation_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/sessions.py#L17-L34), dan [`extract_session_pin_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/prompt_inspector.py#L1698-L1711).

* Di `gemini_to_openai_responses` ([L325](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L325)), `payload["prompt_cache_key"]` diisi dengan hasil `_derive_prompt_cache_key(model.id, instructions, gemini_req)`.
* **`conversation_key(gemini_req)`** mencari identitas stabil pada teks `systemInstruction`/`system_instruction` dan maksimal 4 item pertama `contents[:4]` dengan urutan prioritas:
  1. Pola `Conversation ID:\s*([A-Za-z0-9_-]+)` (`_CONVERSATION`) → `"conv:<id>"`.
  2. Pola `\bfb_sid=([A-Za-z0-9_-]+)` (`_SID`) → `"sid:<id>"`.
  3. Fallback ke `extract_session_pin_key(request, contents)`: mencari `_CONV_ID_RE` di bagian sistem, atau jika tidak ada, membuat hash SHA-256 dari JSON kanonik pesan pertama `contents[0]` (`"msg0:" + sha256[:20]`).
* **`_derive_prompt_cache_key`** membentuk `seed`:
  * Jika `identity` ditemukan: `f"fb-byom|{model_id}|{identity}"`.
  * Jika `identity` kosong: fallback ke `f"fb-byom|{model_id}|{instructions}"`.
  * Kemudian mengembalikan UUID5 deterministik: `str(uuid.uuid5(uuid.NAMESPACE_URL, seed))`.
* Di [`gateway.py`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/gateway.py#L392-L395), jika `is_codex` aktif dan `payload["prompt_cache_key"]` ada, nilai tersebut juga diset ke header HTTP `session-id` dan `session_id` (via `headers.setdefault`).

---

### 5. Kapan Tool Call Baru Boleh Dirilis pada Stream SSE
Ditangani oleh [`iter_openai_responses_sse_to_gemini`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L405-L463) bersama [`openai_responses_to_gemini_unary`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L466-L530).

* Delta teks (`response.output_text.delta`) dan delta reasoning (`response.reasoning_summary_text.delta`, `response.reasoning_text.delta`) langsung di-`yield` saat diterima ([L422-L433](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L422-L433)).
* Ketika event `response.output_item.done` membawa item `type == "function_call"` ([L434-L443](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L434-L443)), tool call **tidak langsung dirilis**. Item tersebut divalidasi identitas (`call_id` atau `id`, `name`) serta argumen JSON-nya (`parse_json_args`), lalu ditahan di dictionary `pending[cid] = item` (dan melempar `UpstreamProtocolError` jika ada konflik isi untuk `cid` yang sama).
* **Syarat rilis tool call**:
  1. Stream harus mencapai salah satu event terminal: `response.completed`, `response.done`, atau `response.incomplete` ([L444](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L444)).
  2. Objek `evt.get("response")` diproses lewat `openai_responses_to_gemini_unary(...)`, yang hanya menerima status `"completed"` (atau `"incomplete"` dengan reason `"max_output_tokens"`/`"content_filter"`), dan di dalamnya hanya mengonversi item `function_call` bila `status == "completed"` ([L505](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L505)).
  3. Di `iter_openai_responses_sse_to_gemini` ([L453-L460](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L453-L460)), item yang tertahan di `pending` hanya dinormalisasi (`normalize_outgoing_tool_call`), diverifikasi tidak konflik dengan `calls` dari objek terminal, lalu digabungkan ke chunk final untuk di-`yield` **jika `candidate["finishReason"] == "STOP"`** (yakni respons terminal selesai penuh dengan `status == "completed"`).
* Jika stream selesai (termasuk bertemu `[DONE]`) tanpa event terminal tersebut, fungsi melempar `UpstreamProtocolError("Responses stream ended without a terminal response")` ([L463](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L463)) sehingga tool call di `pending` tidak dirilis.
Berdasarkan kode aktual di repositori ini, berikut penjelasan teknis mekanisme translator Gemini ke OpenAI Responses API:

---

### 1. Clamping `reasoning.effort` (Backend Codex vs OpenAI Resmi)
Di [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L25-L56) dan dipanggil dari [`gemini_to_openai_responses`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L347-L352):

* **Tangga effort per backend:**
  * `CODEX_SUPPORTED_EFFORTS`: `("low", "medium", "high", "xhigh")` (tidak mendukung `"none"` dan `"minimal"`).
  * `OFFICIAL_OPENAI_RESPONSES_EFFORTS`: `("none", "minimal", "low", "medium", "high", "xhigh")`.
  * Urutan peringkat didefinisikan di `_EFFORT_ORDER`: `{"none": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5}`.
* **Logika [`resolve_responses_effort`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L31-L56):**
  1. Memilih `ladder` sesuai `codex_backend`, lalu mengirisnya dengan `model_efforts` (`model.thinking_efforts`) jika diisi sehingga menghasilkan `allowed` (jika hasil irisan kosong, fallback ke `ladder`).
  2. Menormalisasi nilai `effort` masuk:
     * `"none"` → `"low"` bila `codex_backend=True`, atau tetap `"none"` bila `codex_backend=False`.
     * `"max"` / `"ultra"` → `"xhigh"` jika `"xhigh" in allowed`, selain itu `"high"`.
     * `"minimal"` → `"low"` jika `"minimal" not in allowed`.
  3. Jika hasil normalisasi ada di `allowed`, langsung dikembalikan; jika tidak, mencari kandidat di `allowed` dengan jarak rank terdekat terhadap `target_rank` (`_EFFORT_ORDER.get(eff, 3)`, default `"medium"`), dan memilih rank lebih rendah saat seri (`min(allowed, key=lambda cand: (abs(rank(cand) - target_rank), rank(cand)))`).
  4. Di `gemini_to_openai_responses`, clamping ini hanya dijalankan bila `model.reasoning` aktif dan `eff` dari `generation_limits(...)` bukan kosong / `"off"`.

---

### 2. Sanitasi Item Replay pada Mode Stateless (`store=False`)
Di [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L28-L76) dan [L275-L325](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L275-L325):

* Payload request selalu menyetel `"store": False` ([L324](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L324)).
* **Pra-sanitasi pasangan tool call/output yatim (`orphan`)** di [`gemini_to_openai_responses`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L275-L304):
  * `function_call` yang `call_id`-nya tidak punya pasangan di `output_ids` diubah menjadi `message` ber-role `assistant` berisi `"[Previous tool call: <name>]"`.
  * `function_call_output` yang `call_id`-nya tidak punya pasangan di `call_ids` diubah menjadi `message` ber-role `user` berisi `"[Tool output]: <output>"`.
* **Sanitasi item server** melalui [`sanitize_codex_replay_items(sanitized_items, store=False)`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L59-L76):
  1. Membuang item non-`dict` dan semua item bertipe `"item_reference"`.
  2. Ketika `store=False`, jika item memiliki field `"id"` bertipe `str` dengan prefix di `_SERVER_REPLAY_ID_PREFIXES` (`"rs_"`, `"fc_"`, `"resp_"`, `"msg_"`), key `"id"` dihapus agar payload stateless tidak mereferensikan ID objek tersimpan di server.

---

### 3. Syarat Model Memakai Role `developer` di Awal
Di [openai_responses.py](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L23-L86) dan [L127-L140](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L127-L140):

* **Aturan model ([`uses_developer_prefix`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L79-L86)):**
  * Mengambil segmen terakhir setelah `/` dari `model_id` (case-insensitive) lalu mencocokkan regex `_GPT_NUMERIC_RE` (`^gpt-(\d+)\.(\d+)(?:$|[-\s_.])`).
  * Mengembalikan `True` hanya jika versi numerik `(major, minor) >= (6, 2)` (model GPT numerik `>= 6.2`).
* **Syarat aktivasi di [`gemini_to_openai_responses`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L128-L140):**
  * Kelima kondisi harus terpenuhi: `codex_backend=True`, `prompt_cache_control=True`, `skip_cache=False`, `instructions` tidak kosong, dan `uses_developer_prefix(model.id)` bernilai `True`.
  * Jika terpenuhi, `instructions` dipindah ke item pertama `input` sebagai `{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": developer_prefix}]}`, sementara field top-level `instructions` diisi `"You are a helpful coding assistant."`.

---

### 4. Pembuatan `prompt_cache_key` yang Stabil
Di [`_derive_prompt_cache_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L99-L106) (dipanggil di [L325](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L325)), [`conversation_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/sessions.py#L17-L34), dan [`extract_session_pin_key`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/prompt_inspector.py#L1698-L1711):

1. `conversation_key(gemini_req)` mencari identitas sesi dari `systemInstruction`/`system_instruction` dan `contents[:4]` dengan prioritas:
   * Pola `_CONVERSATION` (`Conversation ID:\s*([A-Za-z0-9_-]+)`): menghasilkan `"conv:<id>"`.
   * Pola `_SID` (`\bfb_sid=([A-Za-z0-9_-]+)`): menghasilkan `"sid:<id>"`.
   * Fallback ke `extract_session_pin_key(request, contents)`: mencari `_CONV_ID_RE` di system parts, atau jika tidak ada, men-hash `contents[0]` (JSON terurut `sort_keys=True`) menjadi `"msg0:" + sha256[:20]`.
2. `_derive_prompt_cache_key` membentuk `seed`:
   * Jika `identity = conversation_key(gemini_req)` ada: `f"fb-byom|{model_id}|{identity}"`.
   * Jika `identity` kosong: fallback ke `f"fb-byom|{model_id}|{instructions}"`.
3. `seed` di-hash menjadi UUID deterministik via `str(uuid.uuid5(uuid.NAMESPACE_URL, seed))`.

---

### 5. Kapan Tool Call Baru Boleh Dirilis pada Stream SSE
Di [`iter_openai_responses_sse_to_gemini`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L405-L463) dan [`openai_responses_to_gemini_unary`](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L466-L530):

* Delta teks (`response.output_text.delta`) dan delta reasoning (`response.reasoning_summary_text.delta`, `response.reasoning_text.delta`) langsung di-yield secara streaming.
* Saat event `response.output_item.done` diterima untuk item `type == "function_call"` ([L434-L443](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L434-L443)):
  * Translator **belum merilis** tool call ke output Gemini; item hanya divalidasi identitas (`call_id`/`id`, `name`) serta JSON `arguments`-nya, lalu ditahan di buffer `pending[cid] = item`.
* Tool call **baru boleh dirilis** saat menerima **terminal event yang valid** (`response.completed`, `response.done`, atau `response.incomplete` di [L444-L462](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L444-L462)) **dan** status akhirnya menghasilkan `finishReason == "STOP"`:
  * `openai_responses_to_gemini_unary` hanya mengonversi `function_call` dari `resp_obj["output"]` jika `status == "completed"` ([L505](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L505)).
  * Di `iter_openai_responses_sse_to_gemini`, isi `pending` baru di-flush (dan dinormalisasi via `normalize_outgoing_tool_call`) **hanya jika `candidate["finishReason"] == "STOP"`** ([L453-L460](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L453-L460)).
  * Jika `finishReason` bukan `"STOP"` (mis. `MAX_TOKENS` / `SAFETY` pada `response.incomplete` atau `refusal`), tool call di `pending` tidak dirilis; dan jika stream berakhir (`[DONE]`/EOF) tanpa terminal event, fungsi melempar `UpstreamProtocolError` ([L463](file:///d:/National%20Seismic%20Instrument/AI/Super%20RTK/src/frostbyte/byom/translators/openai_responses.py#L463)).
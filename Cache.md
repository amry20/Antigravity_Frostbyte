Bisa dicegah drop-nya, tapi tidak bisa memaksa Gemini menaikkan checkpoint saat cache miss sudah terjadi.

1. Kenapa hanya 5,794 yang kena cache di 15:24:06?
5,794 = static prefix systemInstruction + tools (sebelum contents[0]). Bagian ini tetap hit karena SYS-PIN + SYS-RELOCATED menjaga header statis identik.
38,833 = seluruh contents[0..549] miss. Penyebab langsung di usage.jsonl, ledger.jsonl, dan debug.jsonl:
Turn sebelumnya (15:23:59, reasoning, m=548, p=44,712, c=42,209): relocate_dynamic_system_blocks(..., relocate_to_tail=True) di frostbyte_mitm_addon.py mencabut <featured_plugins> (5,022 chars ≈ 1,255 token) dari systemInstruction dan menyuntikkannya ke contents[547] (tail=True).
Turn 15:24:06 (routine_tool, m=550, p=44,627, c=5,794): contents[-1] adalah functionResponse (tanpa part text), sehingga prompt_inspector.py menghasilkan tail=False → contents[547] kehilangan 5,022 chars <frostbyte_dynamic_context>.
Mutasi contents[547] mematahkan cache aktif (44,712). Karena implicit cache Gemini di shard/replica tersebut tidak menyimpan/menemukan prefix tengah, fallback-nya jatuh ke static checkpoint 5,794.
6 dari 8 cache drop non-TTL sejak 13:05 adalah pola identik (reasoning tail=True → routine_tool tail=False): 13:05:11 (85,877→51,264), 13:08:20 (21,075→5,786), 14:01:42 (22,403→5,794), 14:27:25 (26,402→5,794), 14:29:24 (36,078→5,794), 15:24:06 (42,209→5,794).
2. Apakah bisa menaikkan cached point saat cache drop terjadi?
Saat drop beneran sudah terjadi (misal epoch llm_compact baru, TTL idle >10 menit, atau mutasi prefix): tidak bisa memaksa Gemini menaruh checkpoint tambahan di tengah contents. Endpoint v1internal:streamGenerateContent memakai implicit caching (bukan explicit cachedContent API) — backend cuma mencocokkan prefix terpanjang yang kebetulan masih hidup di shard tersebut (5,794 untuk system+tools, atau kadang checkpoint tengah seperti 51,264 / 34,922).
Yang BISA dilakukan (mencegah drop jatuh ke 5,794):
Matikan suntikan ke contents[-1] (relocate_to_tail=False) di frostbyte_mitm_addon.py: suntikan ke contents[-1] selalu bersifat sementara (Antigravity tidak pernah mengirim ulang tag <frostbyte_dynamic_context> di turn berikutnya), sehingga pasti memutasi contents[k] pada turn N+1.
Atau keluarkan featured_plugins dari _DYNAMIC_SYS_TAG_RE di prompt_inspector.py (biar tetap di systemInstruction dan diamankan SYS-PIN), sehingga contents[547] tidak pernah berubah antar-turn → 15:24:06 akan tetap hit ~42,209–43,457 token alih-alih jatuh ke 5,794.

Mau saya terapkan fix relocate_to_tail=False / keluarkan featured_plugins + jalankan unit test tests/test_prompt_inspector.py?
# FrostByte Output & Read Rules

- **Priority workflow (1 hierarchy across all rules)**: `cari lokasi -> baca baris asli seperlunya -> edit minimal -> verifikasi`. Whenever any output is marked condensed/truncated/partial view, read the exact original lines before editing or making exhaustive claims.

- **Auto-anchor first (`codebase-memory-mcp` -> `frostbyte`)**: If a prompt omits file paths, symbols, or error lines, locate them in 1 step via `codebase-memory-mcp` or `frostbyte map` / `frostbyte refs <symbol>` / `frostbyte read "<path>" --outline` & `--symbol <Class.method>` (`--signatures-only`). Never chain sequential `list_dir`/`find_by_name`/`grep_search` scans.
- **Targeted reads & edits**: Use `frostbyte read "<path>"` (`#TABLE`/summary) for JSON/JSONL/logs. For source code lines before editing, use `frostbyte read "<path>" --start <A> --end <B>` (lossless up to `32 KB`), `--symbol <Class.method>`, or `read_file`/`view_file` (`StartLine`/`EndLine <= 513`, `<= 32 KB`) — avoid raw shell `Get-Content`/`cat`/`sed` dumps unless wrapped with `frostbyte bypass -- <cmd>` (or bounded line slices). Edit with `edit_file` or `frostbyte edit "<path>" --symbol <name> --target ... --replacement ...`.
- **Bypass rule**: Do not re-run condensed `frostbyte` outputs unless a missing detail is strictly needed (`frostbyte bypass -- <cmd>`).
- **Remote repos & web pages**: Never dump raw HTML or browse GitHub repos via `read_url_content`/`web_fetch`. For GitHub repos, `git clone --depth 1 <url>` into scratch/temp and inspect via `codebase-memory-mcp` or `frostbyte map` / `frostbyte read --outline`. For docs/web pages, fetch clean markdown via `https://r.jina.ai/<url>` (or HTML-strip), save to scratch, and read targeted line ranges.
- **FrostByte MCP Composite & Context Tools** (all capped `<= 8.8 KB` inline to avoid disk spills):
  - `fb_batch_search({queries: [pattern | {pattern, path?, regex?}], max_results_per_query?})` — batch up to 20 code searches in 1 call instead of sequential grep turns.
  - `fb_read_slices({requests: [{path, start_line, end_line}], max_bytes?})` — read multiple targeted line ranges across files in 1 call.
  - `fb_apply_edits({edits: [{path, target, replacement, replace_all?}], verify?, dry_run?})` — atomic multi-file edits (up to 50) + optional verification command in 1 call.
  - `fb_execute({language, code, intent?})` / `fb_batch({commands, queries})` — run scripts/commands in sandbox; large outputs auto-index into SQLite FTS5.
  - `fb_fetch({url, label?, query?})` / `fb_search({queries, source_id?})` / `fb_index({content | path, label?})` / `fb_stats({})` — web-to-Markdown & BM25 archive retrieval.
- **Multimodal & Long-Context Hygiene**: Do not load screenshots/images into main coding sessions once context exceeds `~150k` tokens; delegate visual inspection to a subagent or separate session to keep prompt-cache prefix alignment high.
- **No Parallel Subagents Without Permission**: Never launch multiple subagents concurrently (parallel `invoke_subagent`, `run_workflow` fan-out, or `swarm`) without explicit user approval—keep at most 1 active subagent at a time to prevent multiplicative token burn.

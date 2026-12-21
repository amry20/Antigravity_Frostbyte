# FrostByte Rules

- **Condensed outputs**: Whenever output is condensed/truncated, read exact original lines before editing or making exhaustive claims; only use `frostbyte bypass -- <cmd>` when a missing detail is strictly needed.
- **Locate & read**: Anchor via `codebase-memory-mcp` or `frostbyte map` / `frostbyte refs <sym>` / `frostbyte read "<path>" --outline` (`--symbol <Class.method>`, `--start <A> --end <B>`, lossless `<=32 KB`). Use `frostbyte read "<path>"` for JSON/JSONL/logs; avoid raw `Get-Content`/`cat`/`sed` dumps.
- **Remote repos & web**: Avoid raw HTML/GitHub dumps via `read_url_content`/`web_fetch`. Use `git clone --depth 1 <url>` for repos, or `fb_fetch` / `https://r.jina.ai/<url>` for docs.
- **Native vs MCP batch**: Use native `read_file`/`edit_file` directly for simple single-file ops. Prefer MCP batch (`fb_batch_search`, `fb_read_slices`, `fb_apply_edits`, `fb_execute`/`fb_batch`, `fb_fetch`/`fb_search`/`fb_index`; `<=8.8 KB` inline, FTS5-backed) for multi-file or large-output work.
- **Long-context images**: Above `~150k` tokens, avoid loading screenshots/images in the main session (delegate to preserve prompt-cache alignment).

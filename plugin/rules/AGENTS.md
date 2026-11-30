# FrostByte Output Rule

- Command outputs may be condensed by `frostbyte` (marked `[frostbyte: condensed ...]`) with errors, exit codes, and summary counts preserved. Treat condensed output as authoritative; re-run via `frostbyte bypass -- <cmd>` only when full uncondensed output is strictly needed.
- Keep responses concise and outcome-first: omit conversational filler, prompt restatements, and pasted file/diff blocks unless requested—reference file paths and line ranges instead.
- Batch independent read, search, or command calls in parallel (or `ctx_batch`) and fix condensed errors directly on the next turn to avoid extra reasoning/tool-call turns.

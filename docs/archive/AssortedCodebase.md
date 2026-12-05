<!-- codebase-memory-mcp:start -->
# Codebase Memory (`codebase-memory-mcp`)

Prefer MCP graph tools over grep/glob for code discovery: `search_graph` -> `trace_path` -> `get_code_snippet` -> `check_index_coverage` -> `query_graph` / `get_architecture`.
- **Fallback to grep/glob**: string literals, error messages, config/non-code files, or insufficient graph results.
- **Evidence tiers**:
  - **Scout**: quick positive lookup; mark provisional, no negative/exhaustive claims.
  - **Verify (default)**: task-directed trace + exact snippets + relevant pagination.
  - **Auditor**: full bounded-scope verification (both call directions, current generation, all limitations disclosed).
  - After finding candidate paths (and scopes for negative/exhaustive claims), call `check_index_coverage` once; read/grep any partial, skipped, stale, or unknown ranges before relying on graph results.
- **Session & Subagents**:
  - On session start or post-compaction, resolve `project` via `list_projects`/`index_status` matching the `root_path` containing CWD (pass its `name` or full path, never a bare repo/folder name).
  - Before spawning subagents, query graph + coverage in the parent and pass the tier, `project`, generation, symbol paths, findings, and missed-coverage ranges. Do not assume subagents have MCP access; if a child lacks MCP tools, it must rely on supplied evidence and direct read/grep.
<!-- codebase-memory-mcp:end -->

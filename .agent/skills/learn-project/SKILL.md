---
name: learn-project
description: Token-lean project onboarding using codebase-memory-mcp first, MEMORY.md, and frostbyte fallback without reading files one-by-one.
---

# Learn Project (Token-Lean Onboarding)

Follow this exact sequence when asked to study, understand, or onboard onto this repository:

1. **Read concise memory first**:
   - Read `MEMORY.md` (and `Architecture.md` only if architecture details are needed).
   - Skip historical/investigation logs (`PLAN*.md`, `NEW-IDEA.md`, `CodexInvestiagtion.md`, `AutoCompact.md`, `turnincrease.md`, `next.md`) unless the task specifically asks about them.

2. **Query `codebase-memory-mcp` before touching source files**:
   - Call `get_architecture` for module/package structure and entrypoints.
   - Use `search_graph` / `trace_path` to inspect call chains and relationships.
   - If the repo is not indexed in `codebase-memory-mcp`, fall back to `frostbyte map`.

3. **Targeted symbol inspection only**:
   - Use `codebase-memory-mcp` (`get_file_outline`, `get_code_snippet`) for code files; fall back to `frostbyte read "<path>" --outline` and `--symbol <name>`.
   - Use `frostbyte read "<path>"` (`#TABLE`/summary) for JSON/JSONL/log files.
   - Never scan or read full source files sequentially.

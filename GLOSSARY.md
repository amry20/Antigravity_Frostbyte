# FrostByte

Antigravity and Gemini CLI token-condensation proxy and PreToolUse hook that keeps conversation context lean while preserving prompt-cache prefixes.

## Language

**MitmPipeline**:
The protocol-independent request and response orchestration for intercepted LLM traffic, sitting behind the `mitmproxy` adapter.
_Avoid_: Addon handler, proxy service

**ToolPolicy**:
The canonical rules for unwrapping MCP tool envelopes, classifying read or discovery tools, and identifying curated `frostbyte` calls.
_Avoid_: Tool helper, tool list

**TailCondenser**:
The condensation and deduplication rules applied to recent un-frozen turns and parts before sending a request upstream.
_Avoid_: Tail wrapper, presend helper

**EpochCompactor**:
The freeze-and-compact mechanism that summarizes an older conversation span at a stable boundary and preserves a frozen prefix across turns.
_Avoid_: Compactor service, history trimmer

**CheckpointCompactor**:
The compaction and clamping rules applied specifically to IDE-initiated checkpoint and helper turns.
_Avoid_: Checkpoint helper

**GenShaper**:
The rules that inspect and shape generation and thinking configuration on outgoing model requests.
_Avoid_: Config patcher, shaping helper

**UsageCollector**:
The parser that extracts token usage and context-hash attribution from streaming SSE or JSON model responses.
_Avoid_: Telemetry parser, usage reader

**QuotaTracker**:
The tracker that extracts and merges rolling 5-hour and 1-week quota windows from model-availability responses.
_Avoid_: Quota helper, quota parser

**StateStore**:
The persistence seam for FrostByte's runtime data directory, atomic JSON state, and append-only JSONL logs.
_Avoid_: Disk helper, file util

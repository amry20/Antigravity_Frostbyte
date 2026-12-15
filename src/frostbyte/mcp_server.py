"""Minimal stdio JSON-RPC 2.0 MCP server for FrostByte Context Mode tools."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from frostbyte import __version__
from frostbyte.config import Config
from frostbyte.composite_tools import apply_edits, batch_search, cap_utf8_bytes, read_slices
from frostbyte.context_store import ContextStore, fetch_and_index
from frostbyte.sandbox import execute_batch, execute_code
from frostbyte import smart_router, web_relay_cards, web_relay_client, web_relay_store


_TOOLS = [
    {
        "name": "fb_execute",
        "description": (
            "Run Python, shell/PowerShell, or Node code in an isolated local sandbox. "
            "Large outputs are automatically indexed into SQLite FTS5 so only a compact summary enters context."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "language": {"type": "string", "description": "python, shell, powershell, bash, or javascript"},
                "code": {"type": "string", "description": "Script source code to execute"},
                "intent": {"type": "string", "description": "Short label of what you are extracting"},
                "timeout_ms": {"type": "integer", "default": 30000},
            },
            "required": ["language", "code"],
        },
    },
    {
        "name": "fb_batch",
        "description": (
            "Run multiple shell commands concurrently, index all outputs into SQLite FTS5, "
            "and return only BM25 search matches for your queries."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "commands": {"type": "array", "items": {"type": "string"}},
                "queries": {"type": "array", "items": {"type": "string"}},
                "timeout_ms": {"type": "integer", "default": 30000},
            },
            "required": ["commands", "queries"],
        },
    },
    {
        "name": "fb_index",
        "description": "Index raw text or a file into the local SQLite FTS5 archive for later BM25 search.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "label": {"type": "string"},
                "content": {"type": "string"},
                "path": {"type": "string"},
                "source_type": {"type": "string", "default": "auto"},
            },
            "required": ["label"],
        },
    },
    {
        "name": "fb_search",
        "description": "Search indexed outputs/documents in SQLite FTS5 with BM25 ranking within a strict byte budget.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "queries": {"type": "array", "items": {"type": "string"}},
                "source_id": {"type": "integer"},
                "limit": {"type": "integer", "default": 6},
                "max_bytes": {"type": "integer", "default": 6000},
            },
            "required": ["queries"],
        },
    },
    {
        "name": "fb_stats",
        "description": "Return FrostByte ContextStore archive and token-savings statistics.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "fb_fetch",
        "description": (
            "Fetch a public HTTP(S) URL, convert HTML to clean Markdown, index it into SQLite FTS5, "
            "and return a compact preview or BM25 search hits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Public HTTP(S) URL to fetch"},
                "label": {"type": "string", "description": "Optional source label"},
                "query": {"type": "string", "description": "Optional BM25 query to return relevant sections immediately"},
                "max_bytes": {"type": "integer", "description": "Max response bytes for query hits (default 4000)"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "fb_read_slices",
        "description": "Read multiple line ranges, symbols, file outlines, or ContextStore source_id slices in one call (<= 8.8 KB cap).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "requests": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "source_id": {"type": "integer", "description": "Optional ContextStore source_id instead of path"},
                            "start_line": {"type": "integer"},
                            "end_line": {"type": "integer"},
                            "symbol": {"type": "string", "description": "Optional symbol name/qualname instead of line range"},
                            "outline": {"type": "boolean", "description": "Set true to return file symbol outline"},
                            "signatures_only": {"type": "boolean"},
                        },
                    },
                },
                "max_bytes": {"type": "integer", "description": "Max response bytes (default 8000)"},
            },
            "required": ["requests"],
        },
    },
    {
        "name": "fb_apply_edits",
        "description": "Atomically validate and apply up to 50 literal or symbol-level edits across files, with optional verify.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "symbol": {"type": "string", "description": "Optional symbol qualname for AST-checked full or scoped edit"},
                            "target": {"type": "string", "description": "Literal snippet to replace (optional when symbol is set)"},
                            "replacement": {"type": "string"},
                            "replace_all": {"type": "boolean"},
                        },
                        "required": ["path", "replacement"],
                    },
                },
                "verify": {"type": "string", "description": "Optional shell command to run after all edits succeed"},
                "dry_run": {"type": "boolean"},
            },
            "required": ["edits"],
        },
    },
    {
        "name": "fb_batch_search",
        "description": "Run up to 20 code searches (ripgrep or Python fallback) in a single MCP call.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "queries": {
                    "type": "array",
                    "items": {"type": ["string", "object"]},
                    "description": "List of patterns or {pattern, path?, regex?} objects",
                },
                "max_results_per_query": {"type": "integer"},
                "max_bytes": {"type": "integer"},
            },
            "required": ["queries"],
        },
    },
    {
        "name": "fb_web_login",
        "description": "Import and verify a Gemini Web session cookie (raw header, Copy-as-cURL, PowerShell, or DevTools TSV) and sync XSRF/models.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cookie": {"type": "string", "description": "Cookie header, Copy-as-cURL, PowerShell, or TSV string"},
                "cookie_file": {"type": "string", "description": "Optional path to a file containing cookie text"},
                "authuser": {"type": "string", "description": "Optional Google account index (default '0')"},
                "verify": {"type": "boolean", "description": "Sync with Gemini Web to verify session and fetch models (default true)"},
            },
        },
    },
    {
        "name": "fb_web_models",
        "description": "List available Gemini Web models from session cache or refresh live via otAQ7b.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "refresh": {"type": "boolean", "description": "Fetch fresh model list from Gemini Web (default false)"},
            },
        },
    },
    {
        "name": "fb_web_chat",
        "description": "Send a chat turn to Gemini Web Relay (supports relay_id continuation, background tasks, and interactive cards).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Prompt text to send"},
                "model": {"type": "string", "description": "Model alias or ID (auto, best, pro, thinking, ultra, fast)"},
                "effort": {"type": "string", "description": "Thinking effort (auto, low, medium, high, max)"},
                "relay_id": {"type": "string", "description": "Optional named relay slot (defaults to persistent workspace relay when omitted)"},
                "workspace": {"type": "string", "description": "Optional workspace path to bind/reuse a single persistent Web Relay chat"},
                "new_chat": {"type": "boolean", "description": "Force a brand-new chat (use only for a different project or explicit reset)"},
                "conversation_id": {"type": "string"},
                "parent_request_id": {"type": "string"},
                "parent_response_id": {"type": "string"},
                "dm": {"type": "boolean"},
                "background": {"type": "boolean", "description": "Return task_id immediately without waiting (default false)"},
                "wait_seconds": {"type": "number", "description": "Seconds to wait before returning running task_id (default 25)"},
                "timeout": {"type": "integer", "description": "Stream idle timeout in seconds (default 180)"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "fb_web_status",
        "description": "Poll a Gemini Web Relay background task by task_id (or list recent tasks if omitted).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID returned by fb_web_chat or fb_web_reply"},
                "wait_seconds": {"type": "number", "description": "Optional seconds to wait for completion (max 25)"},
            },
        },
    },
    {
        "name": "fb_web_reply",
        "description": "Reply to a Gemini Web interactive questionnaire (151), action card (154), or conversation turn.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Optional task_id containing the interactive prompt & coordinates"},
                "relay_id": {"type": "string"},
                "conversation_id": {"type": "string"},
                "parent_request_id": {"type": "string"},
                "parent_response_id": {"type": "string"},
                "answers": {"type": "array", "items": {"type": "string"}, "description": "Ordered answers for a questionnaire prompt"},
                "choice": {"type": "string", "description": "Button label or value for an action_card prompt"},
                "text": {"type": "string", "description": "Direct reply text"},
                "model": {"type": "string"},
                "effort": {"type": "string"},
                "background": {"type": "boolean"},
                "wait_seconds": {"type": "number"},
                "timeout": {"type": "integer"},
            },
        },
    },
]


def _tool_text(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": cap_utf8_bytes(text, max_bytes=8800)}]}


def _opt_int(args: dict[str, Any], key: str, default: int, *, minimum: int, maximum: int) -> int:
    val = args.get(key)
    if val is None or val == "":
        num = default
    elif isinstance(val, bool):
        raise ValueError(f"{key} must be an integer")
    else:
        num = int(val)
    return max(minimum, min(maximum, num))


def _opt_float(args: dict[str, Any], key: str, default: float, *, minimum: float, maximum: float) -> float:
    val = args.get(key)
    if val is None or val == "":
        num = default
    elif isinstance(val, bool):
        raise ValueError(f"{key} must be a number")
    else:
        num = float(val)
    return max(minimum, min(maximum, num))


def _web_task_view(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": task.get("task_id", ""),
        "status": task.get("status", ""),
        "relay_id": task.get("relay_id", ""),
        "conversation_id": task.get("conversation_id", ""),
        "request_id": task.get("request_id", ""),
        "response_id": task.get("response_id", ""),
        "model_display": task.get("model_display", ""),
        "phases": task.get("phases") or [],
        "thoughts": task.get("thoughts") or [],
        "status_updates": task.get("status_updates") or [],
        "display_text": task.get("display_text") or task.get("text") or "",
        "interactive_prompts": task.get("interactive_prompts") or [],
        "errors": task.get("errors") or [],
        "timed_out": bool(task.get("timed_out")),
        "elapsed": task.get("elapsed", 0.0),
    }


def _resolve_default_workspace_relay_id(args: dict[str, Any]) -> str:
    """Resolve the single persistent workspace relay_id across explicit arg, active state, or CWD."""
    ws_explicit = str(args.get("workspace") or "").strip()
    if ws_explicit:
        return web_relay_store.build_workspace_relay_id(ws_explicit)
    try:
        st = web_relay_store.load_state()
        active_ws = str(st.get("active_workspace_relay_id") or "").strip()
        if active_ws:
            return web_relay_store.validate_relay_id(active_ws)
    except Exception:
        pass
    return web_relay_store.build_workspace_relay_id(str(Path.cwd()))


def _resolve_relay_workspace_cwd(args: dict[str, Any], task: dict[str, Any] | None = None) -> Path:
    ws_arg = str(args.get("workspace") or "").strip()
    if ws_arg:
        p = Path(ws_arg).expanduser()
        if p.is_dir():
            return p.resolve()
    relay_id = str((task or {}).get("relay_id") or "").strip()
    if relay_id:
        try:
            rel_rec = web_relay_store.get_relay(relay_id)
            ws_path = str((rel_rec or {}).get("workspace_path") or "").strip()
            if ws_path:
                p = Path(ws_path).expanduser()
                if p.is_dir():
                    return p.resolve()
        except Exception:
            pass
    return Path.cwd().resolve()


def _maybe_auto_resolve_web_task(
    task: dict[str, Any] | None,
    *,
    args: dict[str, Any],
    wait_s: float = 0.0,
    cfg: Config | None = None,
) -> dict[str, Any] | None:
    if not isinstance(task, dict):
        return task
    ws_cwd = _resolve_relay_workspace_cwd(args, task)
    env_mitm = (os.environ.get("FROSTBYTE_MITM_DIR") or "").strip()
    mitm_dir = Path(env_mitm) if env_mitm else (Path(cfg.data_dir).expanduser().resolve() / "mitm" if cfg is not None else None)
    resolved = smart_router.auto_resolve_direct_needs_context_task(
        task,
        cwd=ws_cwd,
        mitm_dir=mitm_dir,
        wait_seconds=wait_s,
    )
    return resolved if isinstance(resolved, dict) else task


def _handle_web_relay_tool(name: str, args: dict[str, Any], cfg: Config | None = None) -> dict[str, Any]:
    if name == "fb_web_login":
        raw_cookie = args.get("cookie")
        cookie_file = args.get("cookie_file")
        if cookie_file:
            raw_cookie = Path(str(cookie_file)).expanduser().read_text(encoding="utf-8", errors="replace")
        if raw_cookie is not None and str(raw_cookie).strip():
            parsed = web_relay_client.parse_cookie_input(str(raw_cookie))
            web_relay_store.save_cookie(parsed)
        else:
            parsed = web_relay_store.load_cookie()
        if not parsed:
            raise ValueError("No cookie provided and no saved cookie found.")

        health = web_relay_client.check_cookie_health(web_relay_client.cookie_to_dict(parsed))
        verify = bool(args.get("verify", True))
        if verify:
            state = web_relay_client.sync_session(
                parsed,
                authuser=str(args.get("authuser") or "0"),
            )
            payload = {
                "logged_in": bool(state.get("logged_in")),
                "account_email": state.get("account_email", ""),
                "account_locale": state.get("account_locale", ""),
                "cookie_health": state.get("cookie_health") or health,
                "models_count": len(state.get("available_models") or []),
                "synced_at": state.get("synced_at", ""),
            }
        else:
            payload = {
                "logged_in": None,
                "cookie_saved": True,
                "cookie_health": health,
            }
        return _tool_text(json.dumps(payload, ensure_ascii=False, indent=2))

    if name == "fb_web_models":
        refresh = bool(args.get("refresh", False))
        state = web_relay_store.load_state()
        models = state.get("available_models") or []
        if refresh:
            cookie_str = web_relay_store.load_cookie()
            if not cookie_str:
                raise ValueError("Not logged in. Run fb_web_login first.")
            models = web_relay_client.fetch_available_models(
                cookie_str=cookie_str,
                bl=str(state.get("bl") or web_relay_client.DEFAULT_BL),
                f_sid=str(state.get("f_sid") or ""),
                snlm0e=str(state.get("snlm0e") or ""),
                rpc_prefix=web_relay_client.normalize_rpc_prefix(
                    str(state.get("rpc_prefix") or web_relay_client.DEFAULT_RPC_PREFIX)
                ),
            )
            if models:
                state = web_relay_store.update_state({"available_models": models})
        best_model, best_effort = web_relay_client.pick_best_account_model(state)
        payload = {
            "logged_in": bool(state.get("logged_in")),
            "recommended": {"model": best_model, "effort": best_effort},
            "models": models,
            "synced_at": state.get("synced_at", ""),
        }
        return _tool_text(json.dumps(payload, ensure_ascii=False, indent=2))

    if name == "fb_web_status":
        task_id = str(args.get("task_id") or "").strip()
        if not task_id:
            tasks = [_web_task_view(t) for t in web_relay_store.list_tasks(limit=10)]
            return _tool_text(json.dumps({"tasks": tasks}, ensure_ascii=False, indent=2))
        wait_s = _opt_float(args, "wait_seconds", 25.0, minimum=0.0, maximum=25.0)
        cur_task = web_relay_store.load_task(task_id)
        if isinstance(cur_task, dict) and not bool(cur_task.get("collab_managed")):
            chained = smart_router.follow_web_task_chain(cur_task)
            if isinstance(chained, dict) and str(chained.get("task_id") or ""):
                task_id = str(chained["task_id"])
        task = web_relay_client.wait_for_task(task_id, wait_seconds=wait_s)
        if task is None:
            raise ValueError(f"Task not found: {task_id}")
        task = _maybe_auto_resolve_web_task(task, args=args, wait_s=wait_s, cfg=cfg) or task
        return _tool_text(json.dumps(_web_task_view(task), ensure_ascii=False, indent=2))

    if name == "fb_web_chat":
        prompt = str(args.get("prompt") or "")
        if not prompt.strip():
            raise ValueError("prompt is required")
        background = bool(args.get("background", False))
        wait_s = 0.0 if background else _opt_float(args, "wait_seconds", 25.0, minimum=0.0, maximum=25.0)
        eff_relay_id = str(args.get("relay_id") or "").strip()
        eff_cid = str(args.get("conversation_id") or "").strip()
        eff_req_id = str(args.get("parent_request_id") or "").strip()
        eff_resp_id = str(args.get("parent_response_id") or "").strip()
        if not eff_relay_id and not eff_cid and not eff_req_id and not eff_resp_id and not bool(args.get("new_chat", False)):
            eff_relay_id = _resolve_default_workspace_relay_id(args)
        task = web_relay_client.start_background_turn(
            prompt=prompt,
            model=args.get("model"),
            effort=args.get("effort"),
            relay_id=eff_relay_id,
            conversation_id=eff_cid,
            parent_request_id=eff_req_id,
            parent_response_id=eff_resp_id,
            dm=bool(args.get("dm", False)),
            timeout=_opt_int(args, "timeout", 180, minimum=30, maximum=1800),
        )
        resolved_model = str((task or {}).get("model") or args.get("model") or "auto")
        log_base_dir = (Path(cfg.data_dir).expanduser().resolve() / "web_relay") if cfg is not None else None
        try:
            web_relay_store.append_auto_route_log(
                {
                    "conversation_id": eff_cid or eff_relay_id,
                    "route": "web_relay",
                    "reason": "fb_web_chat_direct",
                    "model": resolved_model,
                    "web_model": resolved_model,
                    "router_source": "mcp_server",
                    "injected": False,
                    "prompt_preview": prompt,
                    "task_id": str((task or {}).get("task_id") or ""),
                    "relay_id": eff_relay_id,
                    "outcome": "dispatched",
                },
                base_dir=log_base_dir,
            )
        except Exception:
            pass
        if wait_s > 0.0:
            task = web_relay_client.wait_for_task(task["task_id"], wait_seconds=wait_s) or task
            task = _maybe_auto_resolve_web_task(task, args=args, wait_s=wait_s, cfg=cfg) or task
        return _tool_text(json.dumps(_web_task_view(task), ensure_ascii=False, indent=2))

    if name == "fb_web_reply":
        task_id = str(args.get("task_id") or "").strip()
        relay_id = str(args.get("relay_id") or "").strip()
        cid = str(args.get("conversation_id") or "").strip()
        req_id = str(args.get("parent_request_id") or "").strip()
        resp_id = str(args.get("parent_response_id") or "").strip()
        prompts: list[dict[str, Any]] = []
        locale = str(web_relay_store.load_state().get("account_locale") or "")

        if task_id:
            prev_task = web_relay_store.load_task(task_id)
            if prev_task is None:
                raise ValueError(f"Task not found: {task_id}")
            cid = cid or str(prev_task.get("conversation_id") or "")
            req_id = req_id or str(prev_task.get("request_id") or prev_task.get("parent_request_id") or "")
            resp_id = resp_id or str(prev_task.get("response_id") or prev_task.get("parent_response_id") or "")
            relay_id = relay_id or str(prev_task.get("relay_id") or "")
            prompts = list(prev_task.get("interactive_prompts") or [])

        answers = args.get("answers")
        choice = str(args.get("choice") or "").strip()
        reply_text = str(args.get("text") or args.get("reply_text") or "").strip()

        if not relay_id and not cid and not req_id and not resp_id and not bool(args.get("new_chat", False)):
            relay_id = _resolve_default_workspace_relay_id(args)

        if isinstance(answers, list) and answers:
            primary = web_relay_cards.pick_primary_prompt(prompts)
            questions = (primary or {}).get("questions") or []
            if questions:
                reply_text = web_relay_cards.format_questionnaire_answer(
                    questions, [str(a) for a in answers], locale=locale
                )
            elif not reply_text:
                reply_text = "\n".join(str(a) for a in answers)
        elif choice and not reply_text:
            primary = web_relay_cards.pick_primary_prompt(prompts)
            matched = choice
            for opt in (primary or {}).get("options") or []:
                if choice.lower() in (
                    str(opt.get("label") or "").lower(),
                    str(opt.get("value") or "").lower(),
                ):
                    matched = str(opt.get("value") or opt.get("label") or choice)
                    break
            reply_text = matched

        if not reply_text:
            raise ValueError("Provide text, choice, or answers to reply.")

        background = bool(args.get("background", False))
        wait_s = 0.0 if background else _opt_float(args, "wait_seconds", 25.0, minimum=0.0, maximum=25.0)
        task = web_relay_client.start_background_turn(
            prompt=reply_text,
            model=args.get("model"),
            effort=args.get("effort"),
            relay_id=relay_id,
            conversation_id=cid,
            parent_request_id=req_id,
            parent_response_id=resp_id,
            timeout=_opt_int(args, "timeout", 180, minimum=30, maximum=1800),
        )
        if wait_s > 0.0:
            task = web_relay_client.wait_for_task(task["task_id"], wait_seconds=wait_s) or task
            task = _maybe_auto_resolve_web_task(task, args=args, wait_s=wait_s, cfg=cfg) or task
        return _tool_text(json.dumps(_web_task_view(task), ensure_ascii=False, indent=2))

    raise ValueError(f"Unsupported web relay tool: {name}")


def handle_mcp_request(req: dict[str, Any], cfg: Config) -> dict[str, Any] | None:
    """Handle a single JSON-RPC 2.0 MCP request; returns None for notifications."""
    if not isinstance(req, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
        }
    raw_method = req.get("method")
    req_id = req.get("id")
    if not isinstance(raw_method, str) or not raw_method.strip():
        return {
            "jsonrpc": "2.0",
            "id": req_id if isinstance(req_id, (str, int)) and not isinstance(req_id, bool) else None,
            "error": {"code": -32600, "message": "Invalid Request: expected string method"},
        }
    method = raw_method
    raw_params = req.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        if "id" not in req or (req_id is None and method.startswith("notifications/")):
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": "Invalid params: expected object"},
        }
    params = raw_params or {}

    # Notifications have no id
    if "id" not in req or (req_id is None and method.startswith("notifications/")):
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "frostbyte", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        raw_excl = os.environ.get("FROSTBYTE_MCP_EXCLUDE_TOOLS", "")
        excluded = {t.strip() for t in raw_excl.split(",") if t.strip()}
        tools = [t for t in _TOOLS if t["name"] not in excluded] if excluded else _TOOLS
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

    if method == "tools/call":
        name = params.get("name", "")
        raw_args = params.get("arguments")
        if raw_args is not None and not isinstance(raw_args, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: arguments must be an object"},
            }
        args = raw_args or {}
        store = ContextStore(cfg.context_db_path)
        try:
            if name == "fb_execute":
                res = execute_code(
                    str(args.get("language") or "python"),
                    str(args.get("code") or ""),
                    timeout_ms=_opt_int(args, "timeout_ms", 30_000, minimum=500, maximum=300_000),
                    store=store,
                    intent=str(args.get("intent") or ""),
                )
                header = f"exit {res.exit_code} · {res.returned_bytes} B (raw {res.raw_bytes} B, {res.elapsed_ms}ms)"
                result = _tool_text(f"{header}\n{res.output}")
            elif name == "fb_batch":
                raw_cmds = args.get("commands")
                raw_qs = args.get("queries")
                if raw_cmds is not None and not isinstance(raw_cmds, list):
                    raise ValueError("commands must be a list")
                if raw_qs is not None and not isinstance(raw_qs, list):
                    raise ValueError("queries must be a list")
                out = execute_batch(
                    [str(c) for c in (raw_cmds or [])],
                    [str(q) for q in (raw_qs or [])],
                    timeout_ms=_opt_int(args, "timeout_ms", 30_000, minimum=500, maximum=300_000),
                    store=store,
                )
                result = _tool_text(out["rendered"])
            elif name == "fb_index":
                if args.get("path"):
                    idx = store.index_file(
                        Path(str(args["path"])),
                        label=str(args.get("label") or args["path"]),
                        source_type=str(args.get("source_type") or "auto"),
                    )
                elif args.get("content") is not None:
                    idx = store.index_text(
                        str(args.get("label") or "untitled"),
                        str(args.get("content") or ""),
                        source_type=str(args.get("source_type") or "auto"),
                    )
                else:
                    raise ValueError("Either 'content' or 'path' must be provided")
                result = _tool_text(
                    f"Indexed source #{idx.source_id} ({idx.label}): {idx.chunks} chunks, "
                    f"{idx.raw_bytes} B, reused={idx.reused}"
                )
            elif name == "fb_search":
                raw_sid = args.get("source_id")
                if isinstance(raw_sid, bool):
                    raise ValueError("source_id must be an integer")
                sid_val = int(raw_sid) if raw_sid is not None and str(raw_sid).strip() != "" else None
                raw_qs = args.get("queries")
                if raw_qs is not None and not isinstance(raw_qs, list):
                    raise ValueError("queries must be a list")
                hits = store.search(
                    [str(q) for q in (raw_qs or [])],
                    source_id=sid_val,
                    limit=_opt_int(args, "limit", 6, minimum=1, maximum=50),
                    max_bytes=_opt_int(args, "max_bytes", 6000, minimum=256, maximum=8800),
                )
                if not hits:
                    result = _tool_text("No matches found.")
                else:
                    blocks = [
                        f"### [source #{h.source_id}] {h.label} — {h.title}\n{h.body}"
                        for h in hits
                    ]
                    result = _tool_text("\n\n".join(blocks))
            elif name == "fb_stats":
                result = _tool_text(json.dumps(store.stats(), indent=2))
            elif name == "fb_fetch":
                res = fetch_and_index(
                    str(args.get("url") or ""),
                    store,
                    label=str(args.get("label") or ""),
                    query=str(args.get("query") or ""),
                    max_search_bytes=_opt_int(args, "max_bytes", 4000, minimum=256, maximum=8800),
                )
                lines = [
                    f"Fetched & indexed {res['url']} as source #{res['source_id']} "
                    f"({res['raw_bytes']:,} B raw -> {res['markdown_bytes']:,} B md, {res['chunks']} chunks)."
                ]
                if res["hits"]:
                    lines.append("")
                    for h in res["hits"]:
                        lines.append(f"### {h['title']}\n{h['snippet']}")
                elif res["preview"]:
                    lines.append(f"\n{res['preview']}")
                lines.append(
                    f"\nSearch further with fb_search(source_id={res['source_id']}, queries=[...])."
                )
                result = _tool_text("\n".join(lines))
            elif name == "fb_read_slices":
                raw_reqs = args.get("requests")
                if raw_reqs is not None and not isinstance(raw_reqs, list):
                    raise ValueError("requests must be a list")
                text = read_slices(
                    list(raw_reqs or []),
                    max_bytes=_opt_int(args, "max_bytes", 8000, minimum=256, maximum=8800),
                    context_store=store,
                )
                result = _tool_text(text)
            elif name == "fb_apply_edits":
                raw_edits = args.get("edits")
                if raw_edits is not None and not isinstance(raw_edits, list):
                    raise ValueError("edits must be a list")
                res = apply_edits(
                    list(raw_edits or []),
                    verify=args.get("verify"),
                    dry_run=bool(args.get("dry_run", False)),
                )
                if res.get("error"):
                    result = {**_tool_text(str(res["error"])), "isError": True}
                else:
                    lines = [
                        f"Applied {res['applied']} edit(s) across {len(res['files'])} file(s)"
                        + (" [dry-run]" if res.get("dry_run") else "")
                        + f": {', '.join(res['files'])}"
                    ]
                    if res.get("verify"):
                        v = res["verify"]
                        lines.append(f"verify exit={v['exit_code']}\n{v['output']}")
                    result = _tool_text("\n".join(lines))
            elif name == "fb_batch_search":
                raw_qs = args.get("queries")
                if raw_qs is not None and not isinstance(raw_qs, list):
                    raise ValueError("queries must be a list")
                text = batch_search(
                    list(raw_qs or []),
                    max_results_per_query=_opt_int(args, "max_results_per_query", 12, minimum=1, maximum=50),
                    max_bytes=_opt_int(args, "max_bytes", 8000, minimum=256, maximum=8800),
                )
                result = _tool_text(text)
            elif name in ("fb_web_login", "fb_web_models", "fb_web_chat", "fb_web_status", "fb_web_reply"):
                result = _handle_web_relay_tool(name, args, cfg=cfg)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {**_tool_text(f"Error: {exc}"), "isError": True},
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio(cfg: Config) -> int:
    """Run blocking stdio JSON-RPC loop."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_mcp_request(req, cfg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0

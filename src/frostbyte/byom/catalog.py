"""Antigravity CloudCode catalog & Orchestrator role injection (no binary patching).

Mirrors agy-byom's ``internal/server/cloudcode.go`` wire schema:
- Injects enabled, non-hidden BYOM models into ``POST /v1internal:fetchAvailableModels``
  using placeholder slots ``MODEL_PLACEHOLDER_M334..M399`` and ``M738..M1650``.
- Optionally injects ``groupedModels`` thinking-effort variants and
  ``gemini-pro-orchestrator`` when ``unlock_orchestrator`` is enabled.
- Injects BYOM model keys into ``orchestrator-model-roles`` for
  ``POST /v1internal:listExperiments`` and ``GET /v1alpha:fetchConfig``.
- Provides fail-open ``sanitize_cloudcode_doc()`` to strip any legacy synthetic
  thought signatures on native CloudCode requests.
"""

from __future__ import annotations

import base64
import json
from typing import Any
from urllib.parse import quote

from . import PLACEHOLDER_THOUGHT_SIGNATURE
from .config import BYOMConfig, BYOMModelConfig, BYOMProviderConfig
from .replay_cache import is_synthetic_thought_signature

BYOM_SLOT_LOW_START = 334
BYOM_SLOT_LOW_END = 399
BYOM_SLOT_HIGH_START = 738
BYOM_SLOT_HIGH_END = 1650
HOST_OUTPUT_RESERVE = 40000
CASCADE_CHECKPOINTER_KEY = "CASCADE_USE_EXPERIMENT_CHECKPOINTER"

# Offline self-contained SVG badge icons per model family (zero network requests).
_MODEL_ICON_SPECS: dict[str, tuple[str, str]] = {
    "openai": ("#10A37F", "OA"),
    "anthropic": ("#D97757", "CL"),
    "google": ("#4285F4", "GM"),
    "deepseek": ("#4D6BFE", "DS"),
    "qwen": ("#615CED", "QW"),
    "meta": ("#0668E1", "LL"),
    "mistral": ("#FF7000", "MS"),
    "xai": ("#111827", "GK"),
    "zai": ("#2563EB", "GL"),
    "kimi": ("#0EA5E9", "KM"),
    "minimax": ("#EC4899", "MM"),
    "nvidia": ("#76B900", "NV"),
    "cohere": ("#39594D", "CO"),
    "perplexity": ("#20808D", "PX"),
    "byom": ("#38BDF8", "BY"),
}


def _make_svg_data_uri(bg: str, label: str) -> str:
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24">'
        f'<rect width="24" height="24" rx="6" fill="{bg}"/>'
        f'<text x="12" y="16" text-anchor="middle" font-family="system-ui,sans-serif" '
        f'font-size="9.5" font-weight="700" fill="#FFFFFF">{label}</text></svg>'
    )
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")


_MODEL_ICON_URIS: dict[str, str] = {
    slug: _make_svg_data_uri(bg, label) for slug, (bg, label) in _MODEL_ICON_SPECS.items()
}


def _has_word_or_prefix(text: str, needle: str) -> bool:
    idx = 0
    while True:
        pos = text.find(needle, idx)
        if pos < 0:
            return False
        if pos == 0 or not text[pos - 1].isalnum():
            return True
        idx = pos + 1


def resolve_model_icon_slug(provider: BYOMProviderConfig, model: BYOMModelConfig) -> str:
    """Infer model brand icon slug; model identity takes precedence over provider."""
    for candidate in (model.id, model.alias, model.name):
        s = (candidate or "").strip().lower()
        if not s:
            continue
        base = s.rsplit("/", 1)[-1]
        if _has_word_or_prefix(base, "claude") or "anthropic/" in s:
            return "anthropic"
        if _has_word_or_prefix(base, "gemini") or _has_word_or_prefix(base, "gemma") or "google/" in s:
            return "google"
        if _has_word_or_prefix(base, "deepseek") or "deepseek/" in s:
            return "deepseek"
        if any(_has_word_or_prefix(base, k) for k in ("qwen", "qwq", "qvq")) or "qwen/" in s:
            return "qwen"
        if any(_has_word_or_prefix(base, k) for k in ("glm", "chatglm")) or "zhipu" in s or "z-ai/" in s:
            return "zai"
        if any(_has_word_or_prefix(base, k) for k in ("kimi", "moonshot")):
            return "kimi"
        if (
            any(_has_word_or_prefix(base, k) for k in ("gpt", "chatgpt", "codex"))
            or any(base == p or base.startswith((f"{p}-", f"{p}_", f"{p}.")) for p in ("o1", "o3", "o4"))
            or "openai/" in s
        ):
            return "openai"
        if _has_word_or_prefix(base, "llama") or "meta-llama/" in s or "meta/" in s:
            return "meta"
        if any(_has_word_or_prefix(base, k) for k in ("mistral", "mixtral", "codestral", "devstral", "pixtral", "ministral")):
            return "mistral"
        if _has_word_or_prefix(base, "grok") or "x-ai/" in s or "xai/" in s:
            return "xai"
        if any(_has_word_or_prefix(base, k) for k in ("minimax", "abab")):
            return "minimax"
        if _has_word_or_prefix(base, "nemotron") or "nvidia/" in s:
            return "nvidia"
        if any(_has_word_or_prefix(base, k) for k in ("command", "cohere")) or "cohere/" in s:
            return "cohere"
        if any(_has_word_or_prefix(base, k) for k in ("sonar", "perplexity")) or "perplexity/" in s:
            return "perplexity"

    pid = (provider.id or "").strip().lower()
    if pid in _MODEL_ICON_URIS:
        return pid
    if pid == "chatgpt":
        return "openai"
    if pid in {"zhipu", "zai"}:
        return "zai"
    if pid == "moonshot":
        return "kimi"
    return "byom"


def model_icon_details(provider: BYOMProviderConfig, model: BYOMModelConfig) -> dict[str, str]:
    slug = resolve_model_icon_slug(provider, model)
    return {"uri": _MODEL_ICON_URIS.get(slug, _MODEL_ICON_URIS["byom"])}


def effective_byom_context_window(
    model: BYOMModelConfig,
    native_checkpoint_max_tokens: int = 0,
) -> int:
    """Resolve effective BYOM context window, applying Native Max Token Limit cap when active."""
    has_explicit_ctx = isinstance(model.context_window, int) and model.context_window > 0
    ctx = model.context_window if has_explicit_ctx else 200000
    if native_checkpoint_max_tokens > 0:
        cap = max(8192, int(native_checkpoint_max_tokens))
        return min(ctx, cap) if has_explicit_ctx else cap
    return ctx


def _detect_checkpointer_value_field(doc: dict[str, Any]) -> str:
    """Detect the protobuf ExperimentValue wrapper field used by live native models in ``doc``."""
    models_map = doc.get("models")
    if isinstance(models_map, dict):
        for entry in models_map.values():
            if not isinstance(entry, dict):
                continue
            me = entry.get("modelExperiments")
            if not isinstance(me, dict):
                continue
            exps = me.get("experiments")
            if not isinstance(exps, dict):
                continue
            cp = exps.get(CASCADE_CHECKPOINTER_KEY)
            if isinstance(cp, dict):
                for field in ("stringValue", "jsonValue", "value"):
                    if field in cp:
                        return field
    return "stringValue"


def _build_model_experiments(
    *,
    slot: str,
    max_tok: int,
    max_out: int,
    native_checkpoint_max_tokens: int = 0,
    native_checkpoint_token_threshold: int = 0,
    native_checkpoint_model: str = "",
    native_checkpoint_strip_snapshots: bool = False,
    value_field: str = "stringValue",
) -> dict[str, Any]:
    """Build native-compatible Antigravity checkpointer experiment config for BYOM models.

    Matches Antigravity's live CloudCode ``CASCADE_USE_EXPERIMENT_CHECKPOINTER`` protobuf
    schema (``stringValue`` wrapper, ``enabled: true``, ``strategy``, and snake_case
    stringified int64 limits) so ``Native Max Token Limit`` overrides BYOM context windows
    identically to native models.
    """
    if native_checkpoint_max_tokens > 0:
        token_limit = min(max_tok, max(8192, native_checkpoint_max_tokens))
    else:
        token_limit = max_tok
    if native_checkpoint_token_threshold > 0:
        token_threshold = (
            min(token_limit - 1, max(4096, native_checkpoint_token_threshold))
            if token_limit > 1
            else 1
        )
    else:
        auto_thresh = max(8000, int(token_limit * 0.75)) if token_limit > 8000 else max(4096, token_limit // 2)
        token_threshold = min(token_limit - 1, auto_thresh) if token_limit > 1 else 1
    cp_max_out = min(32768, max_out, max(256, token_limit // 2))
    eff_cp_model = (native_checkpoint_model or "").strip()
    if eff_cp_model:
        strategy = "CHECKPOINT_STRATEGY_CHECKPOINT_MODEL"
        checkpoint_model = eff_cp_model
        use_last_planner = False
        cp_max_out = min(cp_max_out, 8192)
    else:
        strategy = "CHECKPOINT_STRATEGY_SAME_MODEL"
        checkpoint_model = slot
        use_last_planner = True
    include_snaps = not bool(native_checkpoint_strip_snapshots)
    cfg = {
        "strategy": strategy,
        "max_token_limit": str(token_limit),
        "token_threshold": str(token_threshold),
        "max_overhead_ratio": "0.15",
        "enabled": True,
        "max_output_tokens": str(cp_max_out),
        "checkpoint_model": checkpoint_model,
        "use_last_planner_model": use_last_planner,
        "is_sync": True,
        "include_last_user_message": True,
        "include_conversation_log": False,
        "include_running_task_snapshots": include_snaps,
        "include_subagent_snapshots": include_snaps,
        "include_artifact_snapshots": include_snaps,
        "use_model_reported_token_count": True,
    }
    return {
        "experiments": {
            CASCADE_CHECKPOINTER_KEY: {
                value_field: json.dumps(cfg, ensure_ascii=False, separators=(",", ":")),
            }
        }
    }

_THINKING_SPECS: list[tuple[str, str, int]] = [
    ("low", "Low", 1),
    ("medium", "Medium", 2),
    ("high", "High", 3),
    ("xhigh", "Extra", 4),
    ("max", "Max", 4),
    ("ultra", "Ultra", 4),
]

_LEVEL_NUM_BY_SUFFIX: dict[str, int] = {
    "off": 0,
    "minimal": 1,
    "low": 1,
    "medium": 2,
    "high": 3,
    "xhigh": 4,
    "max": 4,
    "ultra": 4,
}


def _pick_thinking_levels(model: BYOMModelConfig) -> list[tuple[str, str, int]]:
    if not model.reasoning:
        return []
    if not model.thinking_efforts:
        return [("low", "Low", 1), ("high", "High", 3)]
    wanted = {e.strip().lower() for e in model.thinking_efforts if e.strip()}
    out = [spec for spec in _THINKING_SPECS if spec[0] in wanted]
    return out or [("high", "High", 3)]


def _alloc_slot(used_slots: set[str]) -> str:
    for n in range(BYOM_SLOT_LOW_START, BYOM_SLOT_LOW_END + 1):
        slot = f"MODEL_PLACEHOLDER_M{n}"
        if slot not in used_slots:
            used_slots.add(slot)
            return slot
    for n in range(BYOM_SLOT_HIGH_START, BYOM_SLOT_HIGH_END + 1):
        slot = f"MODEL_PLACEHOLDER_M{n}"
        if slot not in used_slots:
            used_slots.add(slot)
            return slot
    return ""


def _safe_wire_ref(provider: BYOMProviderConfig, model: BYOMModelConfig, effort: str = "") -> str:
    seg_p = quote(provider.id, safe="-_.~")
    seg_m = "/".join(quote(s, safe="-_.~") for s in model.id.split("/") if s)
    ref = f"{seg_p}/{seg_m}" if seg_m else seg_p
    if effort:
        ref = f"{ref}@{effort}"
    return f"gemini-api://{ref}"


def _build_catalog_entry(
    *,
    slot: str,
    model_url: str,
    provider: BYOMProviderConfig,
    model: BYOMModelConfig,
    cfg: BYOMConfig,
    display_name: str,
    thinking_level: int,
    quota_info: dict[str, Any] | None = None,
    native_checkpoint_max_tokens: int = 0,
    native_checkpoint_token_threshold: int = 0,
    native_checkpoint_model: str = "",
    native_checkpoint_strip_snapshots: bool = False,
    checkpointer_value_field: str = "stringValue",
) -> dict[str, Any]:
    supports_img = model.supports_images or cfg.routing.multimodal_auto_route
    supports_vid = model.supports_video or cfg.routing.multimodal_auto_route
    mime_types: dict[str, bool] = {"text/plain": True}
    if supports_img:
        mime_types.update({
            "image/png": True,
            "image/jpeg": True,
            "image/webp": True,
            "image/gif": True,
        })
    if supports_vid:
        mime_types["video/mp4"] = True

    eff_ctx = effective_byom_context_window(model, native_checkpoint_max_tokens)
    max_out = model.max_tokens if model.max_tokens > 0 else 65536
    # Pad maxTokens by host output reserve so Antigravity does not compact prematurely
    # below the effective context window (whether model default or Native Max Token Limit).
    catalog_max_tok = eff_ctx + max(max_out, HOST_OUTPUT_RESERVE)

    entry: dict[str, Any] = {
        "model": slot,
        "displayName": display_name,
        "modelUrl": model_url,
        "maxTokens": catalog_max_tok,
        "maxOutputTokens": max_out,
        "recommended": True,
        "supportsThinking": model.reasoning,
        "supportsThoughtCirculation": model.reasoning,
        "supportsImages": supports_img,
        "supportsVideo": supports_vid,
        "supportsPdf": False,
        "supportedMimeTypes": mime_types,
        "apiProvider": "API_PROVIDER_GOOGLE_GEMINI",
        "modelProvider": "MODEL_PROVIDER_GOOGLE",
        "toolFormatterType": "TOOL_FORMATTER_TYPE_NONE",
        "iconDetails": model_icon_details(provider, model),
        "modelExperiments": _build_model_experiments(
            slot=slot,
            max_tok=eff_ctx,
            max_out=max_out,
            native_checkpoint_max_tokens=native_checkpoint_max_tokens,
            native_checkpoint_token_threshold=native_checkpoint_token_threshold,
            native_checkpoint_model=native_checkpoint_model,
            native_checkpoint_strip_snapshots=native_checkpoint_strip_snapshots,
            value_field=checkpointer_value_field,
        ),
        "quotaInfo": dict(quota_info) if quota_info else {"remainingFraction": 1.0},
    }
    if model.reasoning:
        entry["thinkingLevel"] = thinking_level
    return entry


def _append_to_agent_model_sorts(doc: dict[str, Any], added_keys: list[str]) -> None:
    if not added_keys:
        return
    sorts = doc.get("agentModelSorts")
    if not isinstance(sorts, list) or not sorts:
        return
    for sort_entry in sorts:
        if not isinstance(sort_entry, dict):
            continue
        groups = sort_entry.get("groups")
        if not isinstance(groups, list) or not groups:
            continue
        first_group = groups[0]
        if not isinstance(first_group, dict):
            continue
        model_ids = first_group.get("modelIds")
        if not isinstance(model_ids, list):
            model_ids = []
            first_group["modelIds"] = model_ids
        existing = set(model_ids)
        for key in added_keys:
            if key not in existing:
                model_ids.append(key)
                existing.add(key)
        break


def _quota_info_from_chatgpt_quota(chatgpt_quota: dict[str, Any] | None) -> dict[str, Any] | None:
    """Convert normalized ChatGPT quota dict into Antigravity ``quotaInfo``."""
    if not isinstance(chatgpt_quota, dict):
        return None
    primary = chatgpt_quota.get("primary") if isinstance(chatgpt_quota.get("primary"), dict) else None
    secondary = chatgpt_quota.get("secondary") if isinstance(chatgpt_quota.get("secondary"), dict) else None
    windows = [w for w in (primary, secondary) if w is not None and w.get("remaining_fraction") is not None]
    if not windows:
        return None
    tightest = min(windows, key=lambda w: float(w.get("remaining_fraction", 1.0)))
    rem_frac = 0.0 if chatgpt_quota.get("limit_reached") else float(tightest.get("remaining_fraction", 1.0))
    info: dict[str, Any] = {"remainingFraction": round(max(0.0, min(1.0, rem_frac)), 4)}
    reset_iso = str(tightest.get("reset_time_iso") or "").strip()
    if reset_iso:
        info["resetTime"] = reset_iso
    return info


def inject_byom_models_into_catalog(
    doc: dict[str, Any],
    cfg: BYOMConfig,
    *,
    chatgpt_quota: dict[str, Any] | None = None,
    native_checkpoint_max_tokens: int = 0,
    native_checkpoint_token_threshold: int = 0,
    native_checkpoint_model: str = "",
    native_checkpoint_strip_snapshots: bool = False,
) -> int:
    """Inject enabled, non-hidden BYOM models into ``fetchAvailableModels`` JSON in place.

    Returns the number of catalog entries injected.
    """
    if not cfg.enabled or not isinstance(doc, dict):
        return 0

    models_map = doc.get("models")
    if not isinstance(models_map, dict):
        models_map = {}
        doc["models"] = models_map

    checkpointer_value_field = _detect_checkpointer_value_field(doc)
    grouped_map = doc.get("groupedModels")
    use_grouped = isinstance(grouped_map, dict) and len(grouped_map) > 0

    used_slots: set[str] = {
        str(entry.get("model"))
        for entry in models_map.values()
        if isinstance(entry, dict) and entry.get("model")
    }
    occupied_keys: set[str] = set(models_map.keys())
    if isinstance(grouped_map, dict):
        occupied_keys.update(grouped_map.keys())

    added_keys: list[str] = []
    first_orch_plan: tuple[BYOMProviderConfig, BYOMModelConfig] | None = None

    chatgpt_quota_info = _quota_info_from_chatgpt_quota(chatgpt_quota)

    for provider in cfg.providers:
        if not provider.enabled:
            continue
        is_cgpt_provider = (
            (provider.auth_mode or "").strip().lower() == "chatgpt-codex"
            or (provider.id or "").strip().lower() == "chatgpt"
        )
        prov_quota_info = chatgpt_quota_info if is_cgpt_provider else None
        for model in provider.models:
            if not model.enabled or model.hidden:
                continue

            base_key = f"byom/{model.effective_alias()}"
            if base_key in occupied_keys:
                base_key = f"byom/{provider.id}/{model.id.lower()}"
                while base_key in occupied_keys:
                    base_key += "-"
            occupied_keys.add(base_key)

            if first_orch_plan is None and (not model.roles or "orchestrator" in model.roles):
                first_orch_plan = (provider, model)

            levels = _pick_thinking_levels(model)
            display_name = model.display_name()

            if use_grouped and model.reasoning and len(levels) > 1:
                want_default = (model.default_thinking_level or "high").lower()
                group_levels: list[dict[str, str]] = []
                variant_keys: list[str] = []
                default_idx = -1
                for suffix, lvl_display, lvl_num in levels:
                    slot = _alloc_slot(used_slots)
                    if not slot:
                        break
                    vkey = f"{base_key}-{suffix}"
                    occupied_keys.add(vkey)
                    models_map[vkey] = _build_catalog_entry(
                        slot=slot,
                        model_url=_safe_wire_ref(provider, model, suffix),
                        provider=provider,
                        model=model,
                        cfg=cfg,
                        display_name=f"{display_name} ({lvl_display})",
                        thinking_level=lvl_num,
                        quota_info=prov_quota_info,
                        native_checkpoint_max_tokens=native_checkpoint_max_tokens,
                        native_checkpoint_token_threshold=native_checkpoint_token_threshold,
                        native_checkpoint_model=native_checkpoint_model,
                        native_checkpoint_strip_snapshots=native_checkpoint_strip_snapshots,
                        checkpointer_value_field=checkpointer_value_field,
                    )
                    if suffix == want_default:
                        default_idx = len(variant_keys)
                    variant_keys.append(vkey)
                    group_levels.append({"thinkingSuffix": suffix, "thinkingDisplayName": lvl_display})

                if variant_keys:
                    if default_idx < 0:
                        default_idx = 0
                    default_suffix = group_levels[default_idx]["thinkingSuffix"]
                    added_keys.append(variant_keys[default_idx])
                    for idx, vk in enumerate(variant_keys):
                        if idx != default_idx:
                            added_keys.append(vk)
                    grouped_map[base_key] = {
                        "displayName": display_name,
                        "defaultThinkingSuffix": default_suffix,
                        "supportedThinkingLevels": group_levels,
                    }
            else:
                slot = _alloc_slot(used_slots)
                if not slot:
                    continue
                def_suffix = (model.default_thinking_level or "high").lower() if model.reasoning else ""
                models_map[base_key] = _build_catalog_entry(
                    slot=slot,
                    model_url=_safe_wire_ref(provider, model, def_suffix),
                    provider=provider,
                    model=model,
                    cfg=cfg,
                    display_name=display_name,
                    thinking_level=_LEVEL_NUM_BY_SUFFIX.get(def_suffix, 3),
                    quota_info=prov_quota_info,
                    native_checkpoint_max_tokens=native_checkpoint_max_tokens,
                    native_checkpoint_token_threshold=native_checkpoint_token_threshold,
                    native_checkpoint_model=native_checkpoint_model,
                    native_checkpoint_strip_snapshots=native_checkpoint_strip_snapshots,
                    checkpointer_value_field=checkpointer_value_field,
                )
                added_keys.append(base_key)

    if added_keys and cfg.unlock_orchestrator and "gemini-pro-orchestrator" not in models_map and first_orch_plan:
        orch_p, orch_m = first_orch_plan
        slot = _alloc_slot(used_slots)
        if slot:
            def_suffix = (orch_m.default_thinking_level or "high").lower() if orch_m.reasoning else ""
            entry = _build_catalog_entry(
                slot=slot,
                model_url=_safe_wire_ref(orch_p, orch_m, def_suffix),
                provider=orch_p,
                model=orch_m,
                cfg=cfg,
                display_name="Orchestrator",
                thinking_level=_LEVEL_NUM_BY_SUFFIX.get(def_suffix, 3),
                native_checkpoint_max_tokens=native_checkpoint_max_tokens,
                native_checkpoint_token_threshold=native_checkpoint_token_threshold,
                native_checkpoint_model=native_checkpoint_model,
                native_checkpoint_strip_snapshots=native_checkpoint_strip_snapshots,
                checkpointer_value_field=checkpointer_value_field,
            )
            entry["recommended"] = False
            models_map["gemini-pro-orchestrator"] = entry
            added_keys.append("gemini-pro-orchestrator")

    _append_to_agent_model_sorts(doc, added_keys)
    return len(added_keys)


def _append_unique(first: list[str], second: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in list(first) + list(second):
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def inject_orchestrator_roles(doc: dict[str, Any], cfg: BYOMConfig) -> bool:
    """Inject BYOM model keys into ``orchestrator-model-roles`` experiment flag."""
    if not cfg.enabled or not isinstance(doc, dict):
        return False

    orch_keys: list[str] = []
    exec_keys: list[str] = []
    for p in cfg.providers:
        if not p.enabled:
            continue
        for m in p.models:
            if not m.enabled or m.hidden:
                continue
            key = f"byom/{m.effective_alias()}"
            if not m.roles or "orchestrator" in m.roles:
                orch_keys.append(key)
            if not m.roles or "executor" in m.roles:
                exec_keys.append(key)

    if not orch_keys and not exec_keys:
        return False

    # Support listExperiments (`flags`), AICode fetchConfig (`experimentConfig.experimentFlags`),
    # and flat `experimentFlags`.
    container: dict[str, Any] = doc
    container_key = "flags"
    flags = doc.get("flags")
    if not isinstance(flags, list):
        exp_cfg = doc.get("experimentConfig")
        if isinstance(exp_cfg, dict):
            container = exp_cfg
            container_key = "experimentFlags"
            flags = exp_cfg.get("experimentFlags")
            if not isinstance(flags, list):
                flags = []
                exp_cfg["experimentFlags"] = flags
        else:
            flags = doc.get("experimentFlags")
            container_key = "experimentFlags"
    if not isinstance(flags, list):
        return False

    target_flag: dict[str, Any] | None = None
    for item in flags:
        if isinstance(item, dict) and item.get("name") == "orchestrator-model-roles":
            target_flag = item
            break

    roles = {
        "orchestrators": ["gemini-4-neon", "gemini-4-carbon", "gemini-4-argon", "claude-opus-5-5"],
        "executors": ["gemini-4-hydrogen", "claude-sonnet-5-5"],
    }
    if target_flag and isinstance(target_flag.get("stringValue"), str) and target_flag["stringValue"].strip():
        try:
            parsed = json.loads(target_flag["stringValue"])
            if isinstance(parsed, dict):
                roles["orchestrators"] = list(parsed.get("orchestrators") or roles["orchestrators"])
                roles["executors"] = list(parsed.get("executors") or roles["executors"])
        except Exception:
            pass

    if cfg.unlock_orchestrator:
        roles["orchestrators"] = _append_unique(orch_keys, roles["orchestrators"])
        roles["executors"] = _append_unique(exec_keys, roles["executors"])
    else:
        roles["orchestrators"] = _append_unique(roles["orchestrators"], orch_keys)
        roles["executors"] = _append_unique(roles["executors"], exec_keys)

    encoded = json.dumps(roles, ensure_ascii=False, separators=(",", ":"))
    if target_flag is not None:
        target_flag["stringValue"] = encoded
    else:
        flags.append({"name": "orchestrator-model-roles", "stringValue": encoded})
        container[container_key] = flags
    return True


def sanitize_cloudcode_doc(doc: Any) -> bool:
    """Strip any legacy BYOM-synthetic thought signatures in place (fail-open).

    Genuine native Google signatures are never touched.
    """
    modified = False
    if isinstance(doc, dict):
        for v in doc.values():
            if sanitize_cloudcode_doc(v):
                modified = True
        for key in ("thoughtSignature", "thought_signature"):
            sig = doc.get(key)
            if isinstance(sig, str) and is_synthetic_thought_signature(sig):
                if "functionCall" in doc or "function_call" in doc:
                    doc[key] = PLACEHOLDER_THOUGHT_SIGNATURE
                else:
                    del doc[key]
                modified = True
    elif isinstance(doc, list):
        for item in doc:
            if sanitize_cloudcode_doc(item):
                modified = True
    return modified

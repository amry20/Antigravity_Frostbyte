"""Interactive card & XML elicitation parsers for FrostByte Gemini Web Relay.

Parses Gemini Web interactive UI payloads:
- Text-embedded ``<ElicitationsGroup>`` / ``<Elicitation>`` / ``<FollowUp>`` blocks
- ``hNvQHb`` extension card ``151`` (multi-question questionnaire)
- ``hNvQHb`` extension card ``154`` (action confirmation card)
"""

from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any, Callable

ELICITATIONS_GROUP_RE = re.compile(
    r"<ElicitationsGroup\b[^>]*>(.*?)</ElicitationsGroup>",
    re.DOTALL | re.IGNORECASE,
)
ELICITATION_RE = re.compile(
    r"<Elicitation\b([^>]*?)(?:/>|>(.*?)</Elicitation>)",
    re.DOTALL | re.IGNORECASE,
)
FOLLOW_UP_RE = re.compile(
    r"<FollowUp\b([^>]*)>(.*?)</FollowUp>",
    re.DOTALL | re.IGNORECASE,
)
SEQUENCE_BLOCK_RE = re.compile(
    r"<Sequence\b[^>]*>(.*?)</Sequence>",
    re.DOTALL | re.IGNORECASE,
)
STEP_BLOCK_RE = re.compile(
    r"<Step\b([^>]*)>(.*?)</Step>",
    re.DOTALL | re.IGNORECASE,
)
EXPANSION_BLOCK_RE = re.compile(
    r"<Expansion\b([^>]*)>(.*?)</Expansion>",
    re.DOTALL | re.IGNORECASE,
)
ACTION_CARD_URL_RE = re.compile(
    r"https?://googleusercontent\.com/action_card_content/[A-Za-z0-9_-]+"
)
XML_ATTR_RE = re.compile(r'([A-Za-z0-9_:-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')


def _parse_xml_attrs(attr_str: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in XML_ATTR_RE.finditer(attr_str):
        val = match.group(2) if match.group(2) is not None else (match.group(3) or "")
        attrs[match.group(1)] = html_lib.unescape(val.strip())
    return attrs


def _clean_display_xml(text: str) -> str:
    if not text:
        return ""
    cleaned = text

    def _format_sequence(match: re.Match[str]) -> str:
        inner = match.group(1) or ""
        steps: list[str] = []
        for idx, sm in enumerate(STEP_BLOCK_RE.finditer(inner), 1):
            attrs = _parse_xml_attrs(sm.group(1) or "")
            label = attrs.get("label") or attrs.get("title") or ""
            body = (sm.group(2) or "").strip()
            head = f"{idx}. **{label}**" if label else f"{idx}."
            steps.append(f"{head} {body}".strip())
        rem = STEP_BLOCK_RE.sub("", inner).strip()
        if steps:
            joined = "\n".join(steps)
            return f"{joined}\n{rem}".strip() if rem else joined
        return rem

    cleaned = SEQUENCE_BLOCK_RE.sub(_format_sequence, cleaned)

    def _format_expansion(match: re.Match[str]) -> str:
        attrs = _parse_xml_attrs(match.group(1) or "")
        term = attrs.get("term") or ""
        body = (match.group(2) or "").strip()
        if term and body:
            return f"{term} ({body})"
        return term or body

    cleaned = EXPANSION_BLOCK_RE.sub(_format_expansion, cleaned)
    return cleaned


def extract_prompts_from_text(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Extract XML interactive elicitations and clean display tags from response text."""
    if not text:
        return "", []
    cleaned = _clean_display_xml(text)
    prompts: list[dict[str, Any]] = []

    def _parse_elicit_item(attrs_raw: str, body_raw: str) -> dict[str, Any] | None:
        attrs = _parse_xml_attrs(attrs_raw)
        question = attrs.get("question") or attrs.get("prompt") or ""
        raw_opts = attrs.get("options") or ""
        options: list[dict[str, str]] = []
        if raw_opts:
            try:
                parsed_opts = json.loads(raw_opts)
                if isinstance(parsed_opts, list):
                    for opt in parsed_opts:
                        val = str(opt or "").strip()
                        if val:
                            options.append({"label": val, "value": val})
            except json.JSONDecodeError:
                for opt in re.split(r"[,|;]", raw_opts):
                    val = opt.strip()
                    if val:
                        options.append({"label": val, "value": val})
        body_clean = (body_raw or "").strip()
        if not question and body_clean:
            question = body_clean
        if not question and not options:
            return None
        return {"question": question, "options": options, "allow_custom": True}

    def _replace_group(match: re.Match[str]) -> str:
        inner = match.group(1) or ""
        items: list[dict[str, Any]] = []
        for em in ELICITATION_RE.finditer(inner):
            item = _parse_elicit_item(em.group(1) or "", em.group(2) or "")
            if item:
                items.append(item)
        if items:
            prompts.append({"kind": "elicitations", "source": "xml", "questions": items})
        return ""

    cleaned = ELICITATIONS_GROUP_RE.sub(_replace_group, cleaned)

    standalone: list[dict[str, Any]] = []

    def _replace_single(match: re.Match[str]) -> str:
        item = _parse_elicit_item(match.group(1) or "", match.group(2) or "")
        if item:
            standalone.append(item)
        return ""

    cleaned = ELICITATION_RE.sub(_replace_single, cleaned)
    if standalone:
        prompts.append({"kind": "elicitations", "source": "xml", "questions": standalone})

    followups: list[str] = []

    def _replace_followup(match: re.Match[str]) -> str:
        body = (match.group(2) or "").strip()
        if body:
            followups.append(body)
        return ""

    cleaned = FOLLOW_UP_RE.sub(_replace_followup, cleaned)
    if followups:
        prompts.append({"kind": "follow_up", "source": "xml", "suggestions": followups})

    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, prompts


def _parse_card_151(payload: Any) -> dict[str, Any] | None:
    """Parse ``hNvQHb`` extension key ``151`` (multi-question questionnaire)."""
    if not isinstance(payload, list) or not payload:
        return None
    raw_questions = payload[0] if isinstance(payload[0], list) else []
    questions: list[dict[str, Any]] = []
    for q in raw_questions:
        if not isinstance(q, list):
            continue
        q_text = str(q[0] or "").strip() if len(q) > 0 and q[0] is not None else ""
        q_header = str(q[1] or "").strip() if len(q) > 1 and q[1] is not None else ""
        raw_opts = q[2] if len(q) > 2 and isinstance(q[2], list) else []
        options: list[dict[str, str]] = []
        for opt in raw_opts:
            if isinstance(opt, list) and opt:
                label = str(opt[0] or "").strip()
                val = str(opt[1] or label).strip() if len(opt) > 1 and opt[1] is not None else label
                if label or val:
                    options.append({"label": label or val, "value": val or label})
            elif isinstance(opt, str) and opt.strip():
                val = opt.strip()
                options.append({"label": val, "value": val})
        if q_text or options:
            questions.append(
                {
                    "question": q_text,
                    "header": q_header,
                    "options": options,
                    "allow_custom": True,
                }
            )
    if not questions:
        return None
    return {
        "kind": "questionnaire",
        "source": "card_151",
        "questions": questions,
    }


def _extract_action_button(btn_group: Any, role: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    if not isinstance(btn_group, list):
        return out
    for btn in btn_group:
        if not isinstance(btn, list) or not btn:
            continue
        label = str(btn[0] or "").strip()
        value = label
        if len(btn) > 1 and isinstance(btn[1], list):
            for elem in reversed(btn[1]):
                if isinstance(elem, str) and elem.strip():
                    value = elem.strip()
                    break
        if label or value:
            out.append({"role": role, "label": label or value, "value": value or label})
    return out


def _parse_card_154(payload: Any, card_url: str = "") -> dict[str, Any] | None:
    """Parse ``hNvQHb`` extension key ``154`` (action confirmation card)."""
    if not isinstance(payload, list) or not payload:
        return None
    title = str(payload[0] or "").strip() if len(payload) > 0 and payload[0] is not None else ""
    summary_text = str(payload[1] or "").strip() if len(payload) > 1 and payload[1] is not None else ""
    warning = str(payload[2] or "").strip() if len(payload) > 2 and payload[2] is not None else ""
    footnote = str(payload[6] or "").strip() if len(payload) > 6 and payload[6] is not None else ""

    details: list[dict[str, str]] = []
    raw_details = payload[11] if len(payload) > 11 and isinstance(payload[11], list) else []
    for item in raw_details:
        if isinstance(item, list) and item:
            k = str(item[0] or "").strip()
            v = str(item[1] or "").strip() if len(item) > 1 and item[1] is not None else ""
            if k or v:
                details.append({"label": k, "value": v})

    options: list[dict[str, str]] = []
    if len(payload) > 3:
        options.extend(_extract_action_button(payload[3], "primary"))
    if len(payload) > 4:
        options.extend(_extract_action_button(payload[4], "secondary"))

    if not title and not options and not details:
        return None
    return {
        "kind": "action_card",
        "source": "card_154",
        "title": title,
        "summary": summary_text,
        "warning": warning,
        "footnote": footnote,
        "details": details,
        "options": options,
        "card_url": card_url,
    }


def extract_prompts_from_card_container(container: Any) -> list[dict[str, Any]]:
    """Recursively scan ``cand[12]`` in ``hNvQHb`` responses for ``151``/``154`` cards."""
    prompts: list[dict[str, Any]] = []
    seen_sigs: set[str] = set()

    def _walk(node: Any, nearby_url: str = "") -> None:
        if isinstance(node, dict):
            cur_url = nearby_url
            for v in node.values():
                if isinstance(v, str):
                    m = ACTION_CARD_URL_RE.search(v)
                    if m:
                        cur_url = m.group(0)
            if "151" in node:
                parsed_151 = _parse_card_151(node["151"])
                if parsed_151:
                    sig = json.dumps(parsed_151, ensure_ascii=False, sort_keys=True)
                    if sig not in seen_sigs:
                        seen_sigs.add(sig)
                        prompts.append(parsed_151)
            if "154" in node:
                parsed_154 = _parse_card_154(node["154"], card_url=cur_url)
                if parsed_154:
                    sig = json.dumps(parsed_154, ensure_ascii=False, sort_keys=True)
                    if sig not in seen_sigs:
                        seen_sigs.add(sig)
                        prompts.append(parsed_154)
            for v in node.values():
                if isinstance(v, (list, dict)):
                    _walk(v, cur_url)
        elif isinstance(node, list):
            cur_url = nearby_url
            for v in node:
                if isinstance(v, str):
                    m = ACTION_CARD_URL_RE.search(v)
                    if m:
                        cur_url = m.group(0)
            for v in node:
                if isinstance(v, (list, dict)):
                    _walk(v, cur_url)

    _walk(container)
    return prompts


def format_questionnaire_answer(
    questions: list[dict[str, Any]],
    answers: list[str],
    locale: str = "",
) -> str:
    """Format multi-question answers into Gemini Web's expected reply text."""
    total = len(questions)
    sample_text = " ".join(
        str(q.get("question") or "") + " " + str(q.get("header") or "") for q in questions
    )
    use_zh = locale.lower().startswith("zh") or bool(re.search(r"[\u4e00-\u9fff]", sample_text))
    lines = [f"已回答 {total} 个问题" if use_zh else f"Answered {total} questions", ""]
    for idx, q in enumerate(questions):
        q_text = str(q.get("question") or q.get("header") or f"Question {idx + 1}").strip()
        ans = str(answers[idx] if idx < len(answers) else "").strip()
        lines.append(f"**{q_text}**")
        lines.append(ans or "(empty)")
        lines.append("")
    return "\n".join(lines).strip()


def has_blocking_prompt(prompts: list[dict[str, Any]]) -> bool:
    return any(p.get("kind") in ("questionnaire", "action_card") for p in prompts)


def pick_primary_prompt(prompts: list[dict[str, Any]]) -> dict[str, Any] | None:
    for kind in ("questionnaire", "action_card", "elicitations", "follow_up"):
        for p in prompts:
            if p.get("kind") == kind:
                return p
    return prompts[0] if prompts else None


def needs_card_hydration(summary: dict[str, Any]) -> bool:
    if not isinstance(summary, dict) or not summary.get("conversationId"):
        return False
    prompts = summary.get("interactive_prompts") or []
    if any(p.get("kind") in ("questionnaire", "action_card") for p in prompts):
        return False
    raw_text = str(summary.get("text") or "")
    stripped = raw_text.strip()
    if not stripped:
        return True
    if ACTION_CARD_URL_RE.search(stripped):
        return True
    if "您确定要继续执行此操作吗" in stripped or "Are you sure you want to proceed" in stripped:
        return True
    if stripped.endswith((":", "：")) and len(stripped) <= 320:
        return True
    return False


def _extract_thoughts_from_cand(cand: list[Any]) -> list[str]:
    thoughts: list[str] = []
    if len(cand) > 37 and isinstance(cand[37], list):
        for item in cand[37]:
            if isinstance(item, list):
                for sub in item:
                    if isinstance(sub, str) and sub.strip():
                        thoughts.append(sub.strip())
            elif isinstance(item, str) and item.strip():
                thoughts.append(item.strip())
    return thoughts


def parse_hnvqhb_turns(
    raw_turns: list[Any],
    cid: str = "",
) -> list[dict[str, Any]]:
    """Parse ``hNvQHb`` batchexecute turn payloads into normalized turn dicts."""
    parsed_turns: list[dict[str, Any]] = []
    for t in raw_turns:
        if not isinstance(t, list) or not t:
            continue
        ids = t[0] if isinstance(t[0], list) else []
        t_cid = str(ids[0]) if len(ids) > 0 and ids[0] else cid
        req_id = str(ids[1]) if len(ids) > 1 and ids[1] else ""

        user_text = ""
        if len(t) > 2 and isinstance(t[2], list) and t[2]:
            if isinstance(t[2][0], list) and t[2][0] and isinstance(t[2][0][0], str):
                user_text = t[2][0][0]
            elif isinstance(t[2][0], str):
                user_text = t[2][0]

        resp_id = ""
        raw_ans = ""
        thoughts: list[str] = []
        card_prompts: list[dict[str, Any]] = []

        if len(t) > 3 and isinstance(t[3], list) and t[3]:
            cands = t[3][0] if isinstance(t[3][0], list) else []
            cand: list[Any] = []
            if cands:
                if isinstance(cands[0], list) and cands[0] and isinstance(cands[0][0], str):
                    cand = cands[0]
                elif isinstance(cands[0], str):
                    cand = cands
            if cand:
                resp_id = str(cand[0] or "")
                if len(cand) > 1 and isinstance(cand[1], list) and cand[1] and isinstance(cand[1][0], str):
                    raw_ans = cand[1][0]
                thoughts = _extract_thoughts_from_cand(cand)
                if len(cand) > 12 and cand[12] is not None:
                    card_prompts.extend(extract_prompts_from_card_container(cand[12]))

        display_text, xml_prompts = extract_prompts_from_text(raw_ans)
        all_prompts = card_prompts + xml_prompts
        parsed_turns.append(
            {
                "conversationId": t_cid,
                "requestId": req_id,
                "responseId": resp_id,
                "user_text": user_text,
                "assistant_text": raw_ans,
                "display_text": display_text,
                "thoughts": thoughts,
                "interactive_prompts": all_prompts,
            }
        )
    return parsed_turns


def hydrate_interactive_summary(
    summary: dict[str, Any],
    *,
    fetch_turns_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
    history_limit: int = 3,
) -> dict[str, Any]:
    """Enrich a stream summary with XML prompts and optional ``hNvQHb`` card hydration."""
    raw_text = str(summary.get("text") or "")
    display_text, xml_prompts = extract_prompts_from_text(raw_text)
    summary["display_text"] = display_text

    prompts: list[dict[str, Any]] = list(summary.get("interactive_prompts") or [])
    if xml_prompts and not any(p.get("kind") == "elicitations" for p in prompts):
        prompts.extend(xml_prompts)

    cid = str(summary.get("conversationId") or "")
    want_req = str(summary.get("requestId") or "")
    want_resp = str(summary.get("responseId") or "")
    has_turn_output = bool(raw_text.strip() or want_req or want_resp or prompts)
    if fetch_turns_fn is not None and has_turn_output and needs_card_hydration(
        {**summary, "interactive_prompts": prompts}
    ):
        try:
            turns = fetch_turns_fn(cid, max(3, int(history_limit)))
        except Exception:  # noqa: BLE001
            turns = []
        target_turn: dict[str, Any] | None = None
        for t in turns:
            if (want_req and t.get("requestId") == want_req) or (
                want_resp and t.get("responseId") == want_resp
            ):
                target_turn = t
                break
        if target_turn is None and turns and (raw_text.strip() or prompts):
            target_turn = turns[0]

        if target_turn is not None:
            for p in target_turn.get("interactive_prompts") or []:
                if p not in prompts:
                    prompts.append(p)
            if not raw_text.strip() and target_turn.get("assistant_text"):
                summary["text"] = str(target_turn["assistant_text"])
                disp2, _ = extract_prompts_from_text(summary["text"])
                summary["display_text"] = disp2
            if not summary.get("thoughts") and target_turn.get("thoughts"):
                summary["thoughts"] = list(target_turn["thoughts"])
            if not summary.get("responseId") and target_turn.get("responseId"):
                summary["responseId"] = str(target_turn["responseId"])
            if not summary.get("requestId") and target_turn.get("requestId"):
                summary["requestId"] = str(target_turn["requestId"])

    summary["interactive_prompts"] = prompts
    return summary

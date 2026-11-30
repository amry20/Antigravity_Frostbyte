"""Read-only transcript composition analysis for MITM summarization feasibility (Fase A)."""
import json, sys, base64
from pathlib import Path
from collections import defaultdict

path = Path(sys.argv[1])
roles = defaultdict(lambda: {"msgs": 0, "chars": 0, "calls": 0, "results": 0, "thought": 0, "thought_sig": 0})
total_chars = 0

def classify(part) -> str:
    t = part.get("type") or part.get("thought", None) and "thought" or "text"
    if part.get("thought") is True: return "thought"
    if "thoughtSignature" in part or part.get("thoughtSignature"): return "thought_sig"
    return part.get("type", "unknown")

for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
    line = line.strip()
    if not line: continue
    try: rec = json.loads(line)
    except json.JSONDecodeError: continue
    # find message-like objects anywhere
    msg = None
    if isinstance(rec, dict):
        if "role" in rec and "parts" in rec: msg = rec
        elif "message" in rec and isinstance(rec["message"], dict): msg = rec["message"]
        elif rec.get("type") == "message" and isinstance(rec.get("message"), dict): msg = rec["message"]
    if msg is None:
        # maybe structure {"type":"user|model","parts":...} etc.
        role = rec.get("role") or rec.get("author") or rec.get("type") or "unknown"
        parts = rec.get("parts") or rec.get("content") or []
        if not isinstance(parts, list): parts = []
        if not parts and not role: continue
        msg = {"role": role, "parts": parts}
    role = msg.get("role", "unknown")
    parts = msg.get("parts", [])
    m = roles[role]
    m["msgs"] += 1
    for p in parts if isinstance(parts, list) else []:
        if not isinstance(p, dict): continue
        k = classify(p)
        txt = p.get("text", "")
        n = len(txt) if isinstance(txt, str) else 0
        m["chars"] += n; total_chars += n
        if k == "thought": m["thought"] += 1
        if k == "thought_sig": m["thought_sig"] += 1
        if p.get("functionCall") is not None: m["calls"] += 1
        if p.get("functionResponse") is not None: m["results"] += 1

print(f"file: {path.name}  total text chars: {total_chars}")
print(f"{'role':12} {'msgs':>5} {'chars':>9} {'calls':>6} {'results':>8} {'thought':>8} {'sig':>5}")
for role, m in sorted(roles.items(), key=lambda kv: -kv[1]['chars']):
    print(f"{role:12} {m['msgs']:>5} {m['chars']:>9} {m['calls']:>6} {m['results']:>8} {m['thought']:>8} {m['thought_sig']:>5}")

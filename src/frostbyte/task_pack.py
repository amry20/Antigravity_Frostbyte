"""Bounded, deterministic task-context ranking and packing."""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any

from .dev_tools import _find_related_tests, _is_test_file, derive_test_commands, find_transitive_importer_tests
from .refs import find_references
from .symbol_reader import build_index_from_bytes

_STOP = frozenset('the and for with from this that into add fix bug update change make new in to of a on is be as or by at an it how what why where when does do'.split())
_GENERIC = frozenset('get set run main init load save read write parse check close test data name path format render update handle process build create delete list search'.split())
_WORD = re.compile(r'[^\W\d]\w*', re.UNICODE)
_SUB = re.compile(r'[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|\d+')
_REF = re.compile(r'^\[ref\] (.+?):\d+\|')


@lru_cache(maxsize=8192)
def _tokens(text: str) -> tuple[str, ...]:
    out = {}
    for word in _WORD.findall(text):
        for term in (word.lower(), *(p.lower() for part in word.split('_') for p in _SUB.findall(part))):
            if len(term) > 1 and term not in _STOP:
                out[term] = None
    return tuple(out)


def tokenize_task_query(query: str) -> list[str]:
    return list(_tokens(query[:4096]))


def _is_test_rel(rel: str) -> bool:
    path = Path(rel)
    return _is_test_file(path) or any(part.lower() in {'test', 'tests'} for part in path.parts[:-1])


def _local_file(root: Path, rel: str) -> Path | None:
    if any(ord(ch) < 32 for ch in rel):
        return None
    try:
        resolved = (root / rel).resolve()
        return resolved if resolved.is_relative_to(root) else None
    except (OSError, RuntimeError, ValueError):
        return None


def _read_complete_bounded(path: Path, file_cache: dict[Path, bytes]) -> bytes | None:
    raw = file_cache.get(path)
    if raw is not None:
        return raw if raw else None
    try:
        with path.open('rb') as stream:
            raw = stream.read(1_048_577)
    except OSError:
        file_cache[path] = b''
        return None
    if not raw or len(raw) > 1_048_576 or b'\x00' in raw[:1024]:
        file_cache[path] = b''
        return None
    file_cache[path] = raw
    return raw


def _read_words(path: Path, file_cache: dict[Path, bytes]) -> set[str]:
    raw = _read_complete_bounded(path, file_cache)
    if raw is None:
        return set()
    return set(_WORD.findall(raw[:524288].decode('utf-8-sig', errors='replace').lower()))


def rank_files_simple_1hop(
    root: Path,
    files_map: dict[str, dict[str, Any]],
    query: str,
    *,
    max_files: int = 40,
    local_paths: dict[str, Path] | None = None,
    file_cache: dict[Path, bytes] | None = None,
) -> tuple[list[tuple[str, float, list[dict[str, Any]]]], list[dict[str, Any]]]:
    root = root.resolve()
    terms = set(tokenize_task_query(query))
    if not terms:
        return [], []
    explicit_test = bool(terms & {'test', 'tests', 'pytest', 'spec'})
    defs: dict[str, set[str]] = defaultdict(set)
    docfreq: Counter[str] = Counter()
    rows: dict[str, list[dict[str, Any]]] = {}
    path_hits: dict[str, set[str]] = {}
    for rel, entry in sorted(files_map.items()):
        if any(ord(ch) < 32 for ch in rel):
            continue
        path_terms = set(_tokens(rel))
        path_hits[rel] = path_terms & terms
        for sym in entry.get('symbols', []):
            qual = sym['qualname']
            name = qual.rsplit('.', 1)[-1].lower()
            if len(name) > 2 and name.lstrip('_') not in _GENERIC:
                defs[name].add(rel)
            path_terms.update(_tokens(qual))
        docfreq.update(path_terms)
    idf = {t: 1 + math.log((len(files_map) + 1) / (docfreq[t] + 1)) for t in terms}
    def weight(tokens: set[str]) -> float:
        return sum(idf[t] for t in sorted(tokens))
    scores = {}
    for rel, path_match in path_hits.items():
        factor = 0.55 if not explicit_test and _is_test_rel(rel) else 1.0
        path_score = weight(path_match)
        rows[rel] = []
        for sym in files_map[rel].get('symbols', []):
            qual = sym['qualname']
            name = qual.rsplit('.', 1)[-1].lower()
            overlap = terms.intersection(_tokens(qual))
            score = factor * (3 * idf.get(name, 0) + 1.5 * weight(overlap) + path_score + 0.25 * len(overlap | path_match))
            rows[rel].append(dict(sym, rel=rel, score=score))
        scores[rel] = max((r['score'] for r in rows[rel]), default=path_score * factor)
    seeds = [rel for rel in sorted(scores, key=lambda rel: (-scores[rel], rel)) if scores[rel] > 0 and not _is_test_rel(rel)][:8]
    lexical = {name: paths for name, paths in defs.items() if 1 <= len(paths) <= 6}
    boost: dict[tuple[str, str], float] = {}
    seed_names: dict[str, float] = {}
    cache = file_cache if file_cache is not None else {}
    for seed in seeds:
        seed_path = local_paths.get(seed) if local_paths is not None else _local_file(root, seed)
        words = _read_words(seed_path, cache) if seed_path is not None else set()
        for name in sorted(words & lexical.keys()):
            confidence = 1 + math.log((len(files_map) + 1) / (len(lexical[name]) + 1))
            for target in lexical[name] - {seed}:
                key = (target, name)
                boost[key] = max(boost.get(key, 0), 0.35 * scores[seed] * confidence)
        candidates = sorted(rows[seed], key=lambda r: (-r['score'], r['start_line'], r['qualname']))
        for row in candidates:
            name = row['qualname'].rsplit('.', 1)[-1].lower()
            if row['score'] > 0 and name in lexical:
                seed_names[name] = max(seed_names.get(name, 0), row['score'])
    seed_names = dict(sorted(seed_names.items(), key=lambda pair: (-pair[1], pair[0]))[:8])
    reverse = {}
    if seed_names:
        ascii_seeds = all(n.isascii() for n in seed_names)
        if ascii_seeds:
            seed_matchers = [
                (n.encode('ascii'), re.compile(rb'\b' + re.escape(n.encode('ascii')) + rb'\b'), sc)
                for n, sc in seed_names.items()
            ]
        else:
            seed_re = re.compile(r'\b(?:' + '|'.join(re.escape(n) for n in seed_names) + r')\b')
        for rel in [rel for rel in sorted(scores) if not _is_test_rel(rel) and rel not in seeds][:250]:
            path = local_paths.get(rel) if local_paths is not None else _local_file(root, rel)
            if path is None:
                continue
            raw = _read_complete_bounded(path, cache)
            if raw is None:
                continue
            if ascii_seeds:
                chunk = raw[3:131075] if raw.startswith(b'\xef\xbb\xbf') else raw[:131072]
                low = chunk.lower()
                for nb, nre, sc in seed_matchers:
                    if nb in low and nre.search(low):
                        reverse[rel] = 0.35 * sc
                        break
            else:
                text = raw[:131072].decode('utf-8-sig', errors='replace').lower()
                reverse[rel] = 0.35 * max((seed_names[m[0]] for m in seed_re.finditer(text)), default=0)
    for rel, items in rows.items():
        factor = 0.55 if not explicit_test and _is_test_rel(rel) else 1.0
        for row in items:
            name = row['qualname'].rsplit('.', 1)[-1].lower()
            amount = boost.get((rel, name), 0) * factor
            # Neighbors improve recall but may not displace the strongest direct match.
            row['score'] += min(amount, scores[seeds[0]] * 0.45) if seeds else 0
        scores[rel] = max(scores[rel], max((r['score'] for r in items), default=0)) + reverse.get(rel, 0)
    key = lambda r: (-r['score'], r['rel'], r['start_line'], r['qualname'])
    ranked = [(rel, scores[rel], sorted(rows[rel], key=key)) for rel in sorted(scores, key=lambda r: (-scores[r], r)) if scores[rel] > 0]
    symbols = sorted((row for _, _, items in ranked for row in items if row['score'] > 0), key=key)
    return ranked[:max_files], symbols


def _bytes(text: str) -> int:
    return len(text.encode('utf-8'))


def build_task_pack(root: Path, files_map: dict[str, dict[str, Any]], query: str, *, max_bytes: int = 8192, index_dir: Path | None = None, hint_style: str = 'mcp', telemetry: dict[str, Any] | None = None) -> tuple[int, str, int, int]:
    root = root.resolve()
    budget = max(0, max_bytes)
    raw_bytes = sum(int(item.get('raw_bytes', 0)) for item in files_map.values())
    if telemetry is not None:
        telemetry['verified_slices'] = []

    def result(code: int, text: str) -> tuple[int, str, int, int]:
        return code, text, raw_bytes, _bytes(text)

    def message(code: int, text: str) -> tuple[int, str, int, int]:
        return result(code, text.encode()[:budget].decode('utf-8', errors='ignore'))

    if not query.strip():
        return message(1, '[frostbyte map: pack=true requires a non-empty query]')
    local_paths = {rel: p for rel in sorted(files_map) if (p := _local_file(root, rel)) is not None}
    file_cache: dict[Path, bytes] = {}
    ranked, symbols = rank_files_simple_1hop(root, files_map, query, max_files=len(files_map), local_paths=local_paths, file_cache=file_cache)
    if not ranked:
        return message(0, f'[frostbyte task pack: 0/{len(files_map)} files matched task query]')
    header = '[frostbyte task pack: static, bounded evidence]'
    reserve = _bytes(header) + 194
    if budget < reserve:
        return message(0, '[frostbyte task pack: budget too small; increase max_bytes]')
    portions = (30, 38, 14, 10, 8)
    room = budget - reserve
    carry = 0
    parts = []

    def quota(section: int) -> int:
        return room * portions[section] // 100 + carry

    def append(section: int, candidates: list[str]) -> int:
        nonlocal carry
        carry = quota(section)
        shown = 0
        for line in candidates:
            cost = _bytes(line) + 1
            if cost > carry:
                break
            parts.append(line)
            carry -= cost
            shown += 1
        return shown

    ranking = [f"r={i}: {s['rel']}:L{s['start_line']} {s['qualname']} ({s['kind']}, score={s['score']:.1f})" for i, s in enumerate(symbols, 1)]
    rows_shown = append(0, ranking)
    key = next((s for s in symbols if not _is_test_rel(s['rel'])), symbols[0] if symbols else None)
    mode, bodies = 'none', 0
    evidence = None
    source_files = list(local_paths.values())
    callers: list[str] = []
    ref_files: set[str] = set()
    if key:
        rel, name = key['rel'], key['qualname']
        path = local_paths.get(rel)
        if hint_style == 'cli':
            pointer = f'next: frostbyte read {rel!r} --symbol {name!r}'
        else:
            pointer = f"next: fb_read_slices(requests=[{{'path': {rel!r}, 'symbol': {name!r}}}])"
        mode = 'pointer_only'
        block = pointer
        if path is not None:
            try:
                before = path.stat()
                with path.open('rb') as stream:
                    raw = stream.read(1_048_577)
                after = path.stat()
                if len(raw) <= 1_048_576 and (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size):
                    sig = f'sha256:{hashlib.sha256(raw).hexdigest()}'
                    file_cache[path] = b'' if b'\x00' in raw[:1024] else raw
                    lines = raw.decode('utf-8-sig').splitlines()
                    idx = build_index_from_bytes(str(path), raw)
                    sym = next((s for s in idx.symbols if s.qualname == name and s.start_line == key['start_line']), None)
                    total = len(lines)
                    choices = []
                    if total and len(raw) <= quota(1) and sum(s['rel'] == rel for s in symbols[:5]) >= 3:
                        choices.append((1, total, 'file_view', f'file_view=1, {total}L'))
                    if sym and 1 <= sym.start_line <= sym.end_line <= total:
                        choices.append((sym.start_line, sym.end_line, 'full_symbol', f'key symbol {name} of {total}'))
                    for lo, hi, style, label in choices:
                        slab = '\n'.join([f'### {rel}:{lo}-{hi} ({label})', *(f'{i}: {lines[i - 1]}' for i in range(lo, hi + 1))])
                        if '\x00' not in slab and _bytes(slab) + 1 <= quota(1):
                            mode, block = style, slab
                            evidence = (path, lo, hi, sig, slab)
                            break
            except (OSError, ValueError, RecursionError):
                pass
        bodies = append(1, [block]) if evidence else 0
        if evidence is None:
            append(1, [pointer] if _bytes(pointer) + 1 <= quota(1) else ['next: read top-ranked symbol'])
        if quota(2) >= 100:
            _, refs, _, _, _ = find_references(name, root, limit=12, max_bytes=quota(2), index_dir=index_dir, code_only=True, source_files=source_files[:500], file_cache=file_cache)
            for line in refs.splitlines():
                match = _REF.match(line)
                if match:
                    callers.append(line)
                    ref_files.add(match[1])
    else:
        append(1, [])
    refs_shown = append(2, callers)
    primary_seeds = list(dict.fromkeys([*([key['rel']] if key else []), *(r[0] for r in ranked[:4])]))
    all_seeds = list(dict.fromkeys([*primary_seeds, *sorted(ref_files)]))
    tests = _find_related_tests(root, all_seeds, ref_files, source_files=source_files)
    extra_tests = find_transitive_importer_tests(root, primary_seeds, source_files=source_files, file_cache=file_cache, validated_paths=local_paths) if quota(3) >= 80 else []
    secondary_seeds = [r for r in sorted(ref_files) if r not in set(primary_seeds)]
    if quota(3) >= 80 and secondary_seeds and len(tests) + len(extra_tests) < 12:
        extra_tests = list(extra_tests) + find_transitive_importer_tests(root, secondary_seeds, source_files=source_files, file_cache=file_cache, validated_paths=local_paths)
    tests = list(dict.fromkeys(tests + [path for path, _ in extra_tests]))
    tests_shown = append(3, [f'test: {path}' for path in tests[:12]])
    commands, unknown = derive_test_commands(root, tests[:tests_shown])
    for line in [*(f'run: {cmd}' for cmd in commands), *(['run_unknown: verify test runner'] if unknown else [])]:
        if _bytes(line) + 1 <= carry:
            parts.append(line)
            carry -= _bytes(line) + 1
    ranked_paths = {s['rel'] for s in symbols[:rows_shown]}
    tail = [f'file: {rel}' for rel, _, _ in ranked if rel not in ranked_paths]
    tail_shown = append(4, tail)
    ledger = (f'[pack-ledger: budget={budget} B | ranking={rows_shown}/{len(ranking)} | body={bodies}/{int(key is not None)} ({mode})'
              f' | callers={refs_shown}/{len(callers)} candidates | tests={tests_shown}/{len(tests)} | tail={tail_shown}/{len(tail)}]')
    rendered = '\n'.join([header, ledger, *parts])
    if _bytes(rendered) > budget:
        return message(0, '[frostbyte task pack: budget too small for complete blocks]')
    if telemetry is not None and bodies and evidence:
        telemetry['verified_slices'] = [evidence]
    return result(0, rendered)

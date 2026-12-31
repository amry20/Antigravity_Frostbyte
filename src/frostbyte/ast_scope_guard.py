"""Gate #6: Zero-token AST & Symtable Scope / Control-Flow Integrity Guard for Python edits.

Mechanically blocks edits BEFORE writing to disk when they introduce:
- **6A (Undefined names):** New undefined variable/symbol references (``NameError`` /
  ``UnboundLocalError``) such as accidentally clipping an assignment or ``if``/``except``
  binding line (e.g. ``mcm = ...`` or ``_code = ...``).
- **6B (Unreachable dead code):** New statements placed immediately after an unconditional
  ``return``, ``raise``, ``break``, or ``continue`` in the same block (e.g. accidentally
  clipping ``if path == "/api/epoch-memory":`` right after ``return``).
- **6C (Duplicate literal dict keys):** Newly introduced duplicate constant keys inside the
  same dictionary literal.

All checks are strictly **delta-based** (comparing ``new_text`` against ``orig_text``) so
pre-existing legacy debt in untouched parts of a file never causes false positives.
"""

from __future__ import annotations

import ast
import builtins
from collections import Counter
from pathlib import Path
import symtable

PYTHON_SOURCE_SUFFIXES = frozenset({".py", ".pyi"})

_BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins)) | frozenset(
    {
        "__name__",
        "__file__",
        "__doc__",
        "__package__",
        "__spec__",
        "__annotations__",
        "__loader__",
        "__cached__",
        "__builtins__",
        "__path__",
        "__all__",
        "__debug__",
        "__class__",
        "__slots__",
        "__qualname__",
        "__module__",
        "__dict__",
    }
)


def _has_star_import(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if any(alias.name == "*" for alias in node.names):
                return True
    return False


def _collect_global_assigned_names(tree: ast.Module) -> set[str]:
    """Collect names explicitly declared ``global x`` anywhere in the module."""
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            out.update(node.names)
    return out


def _collect_undefined_refs(
    src: str,
    tree: ast.Module,
    *,
    filename: str = "<edit>",
) -> tuple[dict[tuple[str, str], int], dict[str, set[str]]]:
    """Return ``(undefined_map, scope_locals_map)`` using stdlib ``symtable``.

    - ``undefined_map`` maps ``(scope_qualname, name) -> scope_lineno``.
    - ``scope_locals_map`` maps ``scope_qualname -> set of locally defined names``.
    """
    try:
        top = symtable.symtable(src, filename, "exec")
    except SyntaxError:
        return {}, {}

    has_star = _has_star_import(tree)
    global_decls = _collect_global_assigned_names(tree)

    top_defined: set[str] = set()
    for s in top.get_symbols():
        if s.is_assigned() or s.is_imported() or s.is_namespace():
            top_defined.add(s.get_name())
    allowed_globals = top_defined | global_decls | _BUILTIN_NAMES

    undefined: dict[tuple[str, str], int] = {}
    scope_locals: dict[str, set[str]] = {}

    def _walk(tbl: symtable.SymbolTable, qual_prefix: str, enclosing_locals: set[str]) -> None:
        t_type = tbl.get_type()
        t_name = tbl.get_name()
        if qual_prefix:
            scope_qual = f"{qual_prefix}.{t_name}" if t_name != "top" else qual_prefix
        else:
            scope_qual = "<module>" if t_name == "top" else t_name

        local_defined: set[str] = set()
        for s in tbl.get_symbols():
            if s.is_assigned() or s.is_parameter() or s.is_imported() or s.is_namespace():
                local_defined.add(s.get_name())

        if scope_qual in scope_locals:
            scope_locals[scope_qual] |= local_defined
        else:
            scope_locals[scope_qual] = set(local_defined)

        visible_here = allowed_globals | enclosing_locals | local_defined
        if not has_star:
            for s in tbl.get_symbols():
                name = s.get_name()
                if not s.is_referenced():
                    continue
                if name in visible_here:
                    continue
                # Skip special dunder / comprehension implicit symbols (e.g. ".0")
                if name.startswith("."):
                    continue
                undefined[(scope_qual, name)] = int(tbl.get_lineno() or 1)

        # Class body names are NOT lexical enclosing scope for nested methods/functions.
        child_enclosing = (
            enclosing_locals
            if t_type == "class"
            else (enclosing_locals | local_defined)
        )
        for child in tbl.get_children():
            _walk(child, "" if t_name == "top" else scope_qual, child_enclosing)

    _walk(top, "", set())
    return undefined, scope_locals


def _find_name_load_lines(tree: ast.Module, name: str, scope_start_line: int) -> list[int]:
    """Return sorted line numbers of ``ast.Name(Load)`` occurrences of ``name`` at or after ``scope_start_line``."""
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == name:
            ln = int(getattr(node, "lineno", 0) or 0)
            if ln >= scope_start_line:
                lines.add(ln)
    return sorted(lines)


def _find_name_load_line(tree: ast.Module, name: str, scope_start_line: int) -> int:
    """Find the first line number for an ``ast.Name(Load)`` of ``name`` at or after ``scope_start_line``."""
    lines = _find_name_load_lines(tree, name, scope_start_line)
    return lines[0] if lines else scope_start_line


def _collect_unreachable_stmts(tree: ast.Module) -> list[tuple[str, int, str, str]]:
    """Return list of ``(scope_qualname, lineno, terminator_kind, dead_stmt_kind)``."""
    found: list[tuple[str, int, str, str]] = []

    def _scan_block(stmts: list[ast.stmt], scope_qual: str) -> None:
        for idx, stmt in enumerate(stmts):
            if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                if idx + 1 < len(stmts):
                    nxt = stmts[idx + 1]
                    term_kind = type(stmt).__name__.lower()
                    dead_kind = type(nxt).__name__
                    found.append((scope_qual, int(getattr(nxt, "lineno", 1) or 1), term_kind, dead_kind))
                    break
            _visit_node(stmt, scope_qual)

    def _visit_node(node: ast.AST, scope_qual: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            child_qual = node.name if scope_qual == "<module>" else f"{scope_qual}.{node.name}"
            _scan_block(list(node.body), child_qual)
            return
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            _scan_block(list(node.body), scope_qual)
            if node.orelse:
                _scan_block(list(node.orelse), scope_qual)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            _scan_block(list(node.body), scope_qual)
            return
        if isinstance(node, ast.Try) or (hasattr(ast, "TryStar") and isinstance(node, ast.TryStar)):
            _scan_block(list(node.body), scope_qual)
            for h in node.handlers:
                _scan_block(list(h.body), scope_qual)
            if node.orelse:
                _scan_block(list(node.orelse), scope_qual)
            if node.finalbody:
                _scan_block(list(node.finalbody), scope_qual)
            return
        if hasattr(ast, "Match") and isinstance(node, ast.Match):
            for c in node.cases:
                _scan_block(list(c.body), scope_qual)

    _scan_block(list(tree.body), "<module>")
    return found


def _collect_duplicate_dict_keys(tree: ast.Module) -> list[tuple[str, str, int]]:
    """Return list of ``(scope_qualname, key_repr, lineno)`` for duplicate constant dict keys."""
    found: list[tuple[str, str, int]] = []

    def _visit(node: ast.AST, scope_qual: str) -> None:
        cur_scope = scope_qual
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            cur_scope = node.name if scope_qual == "<module>" else f"{scope_qual}.{node.name}"
        elif isinstance(node, ast.Dict):
            seen: dict[tuple[type, object], int] = {}
            for k in node.keys:
                if isinstance(k, ast.Constant) and isinstance(k.value, (str, int, float, bool, type(None))):
                    sig = (type(k.value), k.value)
                    ln = int(getattr(k, "lineno", getattr(node, "lineno", 1)) or 1)
                    if sig in seen:
                        found.append((cur_scope, repr(k.value), ln))
                    else:
                        seen[sig] = ln
        for child in ast.iter_child_nodes(node):
            _visit(child, cur_scope)

    _visit(tree, "<module>")
    return found


def check_python_scope_and_control_flow(
    path: Path,
    new_text: str,
    orig_text: str,
    *,
    display_name: str | None = None,
) -> list[str]:
    """Gate #6: mechanically block newly introduced undefined names, unreachable code, or duplicate dict keys.

    Compares ``new_text`` against ``orig_text`` so pre-existing issues in untouched parts of
    a file are never falsely blamed on the current edit. Returns concise error strings
    (empty list when clean).
    """
    if path.suffix.lower() not in PYTHON_SOURCE_SUFFIXES:
        return []
    from .edit_guards import is_self_host_workspace, self_host_bypass_enabled

    if self_host_bypass_enabled() and is_self_host_workspace(path):
        return []
    label = display_name or str(path)
    new_text = new_text.lstrip("\ufeff")
    orig_text = orig_text.lstrip("\ufeff") if orig_text else orig_text

    try:
        new_tree = ast.parse(new_text, filename=label)
    except SyntaxError:
        return []  # Syntax gate handles parse failures.

    orig_tree: ast.Module | None = None
    if orig_text:
        try:
            orig_tree = ast.parse(orig_text, filename=label)
        except SyntaxError:
            orig_tree = None

    errors: list[str] = []

    # --- Gate #6A: Newly introduced undefined names (NameError / UnboundLocalError) ---
    new_undef, _ = _collect_undefined_refs(new_text, new_tree, filename=label)
    if orig_tree is not None:
        orig_undef, orig_locals = _collect_undefined_refs(orig_text, orig_tree, filename=label)
    else:
        orig_undef, orig_locals = {}, {}

    # Also detect vanished local names even when a module uses star imports.
    if _has_star_import(new_tree) and orig_locals:
        # Check if any previously-local name in a scope is now referenced but no longer defined there.
        try:
            new_top = symtable.symtable(new_text, label, "exec")
        except SyntaxError:
            new_top = None
        if new_top is not None:
            def _check_star_vanished(tbl: symtable.SymbolTable, prefix: str) -> None:
                t_name = tbl.get_name()
                qual = ("<module>" if t_name == "top" else (f"{prefix}.{t_name}" if prefix else t_name))
                prev_locs = orig_locals.get(qual)
                if prev_locs and t_name != "top":
                    cur_def = {
                        s.get_name()
                        for s in tbl.get_symbols()
                        if s.is_assigned() or s.is_parameter() or s.is_imported() or s.is_namespace()
                    }
                    for s in tbl.get_symbols():
                        nm = s.get_name()
                        if s.is_referenced() and nm in prev_locs and nm not in cur_def:
                            new_undef[(qual, nm)] = int(tbl.get_lineno() or 1)
                for ch in tbl.get_children():
                    _check_star_vanished(ch, "" if t_name == "top" else qual)

            _check_star_vanished(new_top, "")

    orig_undef_lines: set[tuple[str, int]] = set()
    if orig_tree is not None and orig_undef:
        for (o_sq, o_nm), o_sln in orig_undef.items():
            for o_ln in _find_name_load_lines(orig_tree, o_nm, o_sln):
                orig_undef_lines.add((o_sq, o_ln))

    for (scope_qual, name), scope_ln in sorted(new_undef.items(), key=lambda kv: (kv[1], kv[0])):
        if (scope_qual, name) in orig_undef:
            continue
        exact_ln = _find_name_load_line(new_tree, name, scope_ln)
        # Do not false-positive when a batch rename replaces an already-undefined symbol on the same line
        # (e.g. `x = old_api(1)` -> `x = new_api(1)` in a standalone snippet with no imports).
        if (scope_qual, exact_ln) in orig_undef_lines and name not in orig_locals.get(scope_qual, set()):
            continue
        errors.append(
            f"{label}:{exact_ln}: Gate #6 (undefined name): '{name}' in {scope_qual} is not defined "
            f"(possible clipped assignment, header, or typo)"
        )

    # --- Gate #6B: Newly introduced unreachable code after return/raise/break/continue ---
    new_dead = _collect_unreachable_stmts(new_tree)
    orig_dead = _collect_unreachable_stmts(orig_tree) if orig_tree is not None else []
    orig_dead_counts = Counter((sq, tk, dk) for sq, _ln, tk, dk in orig_dead)
    seen_dead_counts: Counter[tuple[str, str, str]] = Counter()
    for sq, ln, tk, dk in new_dead:
        key = (sq, tk, dk)
        seen_dead_counts[key] += 1
        if seen_dead_counts[key] > orig_dead_counts[key]:
            errors.append(
                f"{label}:{ln}: Gate #6 (unreachable code): {dk} immediately follows '{tk}' in {sq} "
                f"(possible clipped 'if'/'elif'/'else' header)"
            )

    # --- Gate #6C: Newly introduced duplicate constant dictionary keys ---
    new_dups = _collect_duplicate_dict_keys(new_tree)
    orig_dups = _collect_duplicate_dict_keys(orig_tree) if orig_tree is not None else []
    orig_dup_counts = Counter((sq, kr) for sq, kr, _ln in orig_dups)
    seen_dup_counts: Counter[tuple[str, str]] = Counter()
    for sq, kr, ln in new_dups:
        key = (sq, kr)
        seen_dup_counts[key] += 1
        if seen_dup_counts[key] > orig_dup_counts[key]:
            errors.append(
                f"{label}:{ln}: Gate #6 (duplicate dict key): key {kr} appears multiple times in dict literal in {sq}"
            )

    return errors


def check_python_file_integrity(path: Path, *, display_name: str | None = None) -> list[str]:
    """Standalone syntax + Gate #6 check for a Python file on disk (used by PostToolUse hooks).

    Unlike ``check_python_scope_and_control_flow``, this checks a single on-disk revision
    for syntax errors, undefined references, and unreachable statements.
    """
    if path.suffix.lower() not in PYTHON_SOURCE_SUFFIXES or not path.is_file():
        return []
    label = display_name or str(path)
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    try:
        tree = ast.parse(text, filename=label)
    except SyntaxError as exc:
        return [f"{label}:{exc.lineno or 1}: SyntaxError: {exc.msg}"]
    errors: list[str] = []
    undef, _ = _collect_undefined_refs(text, tree, filename=label)
    for (scope_qual, name), scope_ln in sorted(undef.items(), key=lambda kv: (kv[1], kv[0]))[:5]:
        exact_ln = _find_name_load_line(tree, name, scope_ln)
        errors.append(f"{label}:{exact_ln}: Gate #6 (undefined name): '{name}' in {scope_qual} is not defined")
    for sq, ln, tk, dk in _collect_unreachable_stmts(tree)[:5]:
        errors.append(f"{label}:{ln}: Gate #6 (unreachable code): {dk} immediately follows '{tk}' in {sq}")
    return errors

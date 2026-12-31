"""Gate #5: Zero-token AST Typed-Attribute & Keyword-Argument Guard for Python edits.

Validates newly introduced attribute accesses on closed local classes (e.g.
``provider.preset`` on a typed ``BYOMProviderConfig``) and keyword arguments on
local functions, methods, and dataclass/class constructors (e.g.
``BYOMRoutingConfig(fast_model=...)``) against workspace + staged ASTs before
``fb_apply_edits`` writes to disk.

Conservative by design (zero false positives):
- Skips classes with ``__getattr__``/``__getattribute__``, unknown external bases,
  ``Protocol``/``TypedDict``, or dynamic decorators.
- Skips functions/constructors with ``**kwargs`` or unknown wrapper decorators.
- Diff-aware: only rejects violations newly introduced by the edit (or all
  violations in newly created files).
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import difflib
from pathlib import Path
import threading
from typing import Any

from ._edit_text import PYTHON_SOURCE_SUFFIXES

from .edit_guards import (
    _candidate_pkg_roots,
    _file_sig,
    _norm_key,
    _resolve_local_module_file,
)

_SAFE_FUNC_DECORATORS = frozenset({
    "staticmethod",
    "classmethod",
    "property",
    "contextmanager",
    "lru_cache",
    "cache",
    "cached_property",
    "override",
    "abstractmethod",
    "final",
    "fixture",
})

_SAFE_CLASS_DECORATORS = frozenset({
    "dataclass",
    "final",
})

_CLOSED_STDLIB_BASES = frozenset({
    "object",
    "Enum",
    "IntEnum",
    "StrEnum",
    "Flag",
    "IntFlag",
    "NamedTuple",
})

_OPEN_BASES = frozenset({
    "Protocol",
    "TypedDict",
    "dict",
    "SimpleNamespace",
    "Namespace",
    "MagicMock",
    "Mock",
    "BaseHTTPRequestHandler",
    "TestCase",
    "Exception",
    "BaseException",
})

_COMMON_DUNDERS = frozenset({
    "__class__", "__dict__", "__doc__", "__module__", "__qualname__",
    "__annotations__", "__slots__", "__weakref__", "__dataclass_fields__",
    "__dataclass_params__", "__match_args__", "__name__", "__mro__",
})


@dataclass
class _FuncInfo:
    name: str
    kwargs: set[str]
    accepts_var_kw: bool


@dataclass
class _ClassInfo:
    name: str
    bases: list[str] = field(default_factory=list)
    is_dataclass: bool = False
    is_open: bool = False
    members: set[str] = field(default_factory=set)
    field_types: dict[str, str] = field(default_factory=dict)
    element_types: dict[str, str] = field(default_factory=dict)
    methods: dict[str, _FuncInfo] = field(default_factory=dict)
    own_init: _FuncInfo | None = None
    dataclass_fields: set[str] = field(default_factory=set)


@dataclass
class _ModuleModel:
    classes: dict[str, _ClassInfo] = field(default_factory=dict)
    functions: dict[str, _FuncInfo] = field(default_factory=dict)
    imports: dict[str, tuple[int, str, str]] = field(default_factory=dict)
    module_imports: dict[str, tuple[int, str]] = field(default_factory=dict)


_MODEL_LOCK = threading.Lock()
_MODEL_CACHE: dict[str, tuple[tuple[int, int], _ModuleModel]] = {}


def _decorator_tail(node: ast.expr) -> str:
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return ""


def _extract_func_info(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    is_method: bool = False,
) -> _FuncInfo:
    dec_names = [_decorator_tail(d) for d in node.decorator_list]
    is_static = "staticmethod" in dec_names
    unknown_dec = any(d and d not in _SAFE_FUNC_DECORATORS for d in dec_names)
    args = node.args
    accepts_var_kw = bool(args.kwarg is not None) or unknown_dec
    regular = [a.arg for a in args.args]
    if is_method and not is_static and regular:
        regular = regular[1:]
    kwonly = [a.arg for a in args.kwonlyargs]
    return _FuncInfo(
        name=node.name,
        kwargs=set(regular) | set(kwonly),
        accepts_var_kw=accepts_var_kw,
    )


def _is_classvar_ann(ann: ast.expr | None) -> bool:
    if ann is None:
        return False
    if isinstance(ann, ast.Name):
        return ann.id == "ClassVar"
    if isinstance(ann, ast.Attribute):
        return ann.attr == "ClassVar"
    if isinstance(ann, ast.Subscript):
        return _is_classvar_ann(ann.value)
    return False


def _is_dataclass_init_false(value: ast.expr | None) -> bool:
    if not isinstance(value, ast.Call):
        return False
    tail = _decorator_tail(value.func)
    if tail != "field":
        return False
    for kw in value.keywords:
        if kw.arg == "init" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
            return True
    return False


def _unwrap_type_name(ann: ast.expr | None) -> tuple[str, str]:
    """Return ``(direct_type_name, container_elem_type_name)`` from an annotation AST."""
    if ann is None:
        return "", ""
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        try:
            parsed = ast.parse(ann.value, mode="eval").body
        except SyntaxError:
            return "", ""
        return _unwrap_type_name(parsed)
    if isinstance(ann, ast.Name):
        return ann.id, ""
    if isinstance(ann, ast.Attribute):
        return ann.attr, ""
    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        left_t, left_e = _unwrap_type_name(ann.left)
        right_t, right_e = _unwrap_type_name(ann.right)
        if left_t and left_t != "None":
            return left_t, left_e
        if right_t and right_t != "None":
            return right_t, right_e
        return "", ""
    if isinstance(ann, ast.Subscript):
        base_t, _ = _unwrap_type_name(ann.value)
        if base_t in {"Optional", "Union"}:
            if isinstance(ann.slice, ast.Tuple):
                for elt in ann.slice.elts:
                    et, ee = _unwrap_type_name(elt)
                    if et and et != "None":
                        return et, ee
                return "", ""
            return _unwrap_type_name(ann.slice)
        if base_t in {"list", "List", "set", "Set", "frozenset", "Sequence", "Iterable", "Iterator"}:
            et, _ = _unwrap_type_name(ann.slice)
            return "", et
        if base_t in {"tuple", "Tuple"}:
            if isinstance(ann.slice, ast.Tuple) and ann.slice.elts:
                et, _ = _unwrap_type_name(ann.slice.elts[0])
                return "", et
            et, _ = _unwrap_type_name(ann.slice)
            return "", et
    return "", ""


def _parse_module_model(text: str) -> _ModuleModel | None:
    try:
        tree = ast.parse(text.removeprefix("\ufeff"))
    except SyntaxError:
        return None
    model = _ModuleModel()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            lvl = int(node.level or 0)
            for alias in node.names:
                if alias.name == "*":
                    continue
                local_name = alias.asname or alias.name
                model.imports[local_name] = (lvl, mod, alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local_name = alias.asname or alias.name.split(".", 1)[0]
                model.module_imports[local_name] = (0, alias.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            model.functions[node.name] = _extract_func_info(node, is_method=False)
        elif isinstance(node, ast.ClassDef):
            dec_names = [_decorator_tail(d) for d in node.decorator_list]
            is_dc = "dataclass" in dec_names
            unknown_cls_dec = any(d and d not in _SAFE_CLASS_DECORATORS for d in dec_names)
            bases: list[str] = []
            is_open = unknown_cls_dec
            for b in node.bases:
                bt, _ = _unwrap_type_name(b)
                if bt:
                    bases.append(bt)
                    if bt in _OPEN_BASES:
                        is_open = True
                else:
                    is_open = True
            for kw in node.keywords:
                if kw.arg == "metaclass":
                    is_open = True

            cinfo = _ClassInfo(name=node.name, bases=bases, is_dataclass=is_dc, is_open=is_open)
            cinfo.members.update(_COMMON_DUNDERS)

            for item in node.body:
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    fname = item.target.id
                    cinfo.members.add(fname)
                    ft, et = _unwrap_type_name(item.annotation)
                    if ft:
                        cinfo.field_types[fname] = ft
                    if et:
                        cinfo.element_types[fname] = et
                    if is_dc and not _is_classvar_ann(item.annotation) and not _is_dataclass_init_false(item.value):
                        cinfo.dataclass_fields.add(fname)
                elif isinstance(item, ast.Assign):
                    for tgt in item.targets:
                        if isinstance(tgt, ast.Name):
                            cinfo.members.add(tgt.id)
                            if tgt.id == "__slots__":
                                if isinstance(item.value, (ast.Tuple, ast.List, ast.Set)):
                                    for elt in item.value.elts:
                                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                            cinfo.members.add(elt.value)
                elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    cinfo.members.add(item.name)
                    if item.name in {"__getattr__", "__getattribute__"}:
                        cinfo.is_open = True
                    finfo = _extract_func_info(item, is_method=True)
                    cinfo.methods[item.name] = finfo
                    if item.name == "__init__":
                        cinfo.own_init = finfo
                    # Scan method body for self.<attr> assignments and setattr(self, "<str>", ...)
                    for sub in ast.walk(item):
                        if isinstance(sub, ast.Attribute) and isinstance(sub.ctx, ast.Store):
                            if isinstance(sub.value, ast.Name) and sub.value.id == "self":
                                cinfo.members.add(sub.attr)
                        elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Attribute):
                            if isinstance(sub.target.value, ast.Name) and sub.target.value.id == "self":
                                cinfo.members.add(sub.target.attr)
                                ft, et = _unwrap_type_name(sub.annotation)
                                if ft:
                                    cinfo.field_types[sub.target.attr] = ft
                                if et:
                                    cinfo.element_types[sub.target.attr] = et
                        elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "setattr":
                            if len(sub.args) >= 2 and isinstance(sub.args[0], ast.Name) and sub.args[0].id == "self":
                                if isinstance(sub.args[1], ast.Constant) and isinstance(sub.args[1].value, str):
                                    cinfo.members.add(sub.args[1].value)
                                else:
                                    cinfo.is_open = True
            model.classes[node.name] = cinfo
    return model


def _load_module_model(path: Path, *, staged: dict[Path, str] | None = None) -> _ModuleModel | None:
    resolved = path.resolve()
    if staged:
        for sp, stext in staged.items():
            if _norm_key(sp) == _norm_key(resolved):
                return _parse_module_model(stext)
    sig = _file_sig(resolved)
    if sig is None:
        return None
    key = _norm_key(resolved)
    with _MODEL_LOCK:
        cached = _MODEL_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1]
    try:
        text = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    model = _parse_module_model(text)
    if model is None:
        return None
    with _MODEL_LOCK:
        if len(_MODEL_CACHE) > 256:
            _MODEL_CACHE.clear()
        _MODEL_CACHE[key] = (sig, model)
    return model


@dataclass
class _ResolvedClass:
    name: str
    is_open: bool
    members: set[str]
    field_types: dict[str, str]
    element_types: dict[str, str]
    methods: dict[str, _FuncInfo]
    init_kwargs: set[str] | None
    init_accepts_var_kw: bool
    owner_file: Path


class _SymbolResolver:
    """Resolves local classes & functions across workspace + staged modules."""

    def __init__(self, file_path: Path, pkg_roots: list[Path], staged: dict[Path, str] | None) -> None:
        self.file_path = file_path.resolve()
        self.pkg_roots = pkg_roots
        self.staged = staged
        self._class_cache: dict[tuple[str, str], _ResolvedClass | None] = {}

    def resolve_symbol(
        self,
        mod_path: Path,
        mod_model: _ModuleModel,
        name: str,
        *,
        depth: int = 0,
    ) -> tuple[str, Any, Path] | None:
        """Return ``('class', _ClassInfo, owner_path)`` or ``('func', _FuncInfo, owner_path)``."""
        if depth > 4:
            return None
        if name in mod_model.classes:
            return ("class", mod_model.classes[name], mod_path)
        if name in mod_model.functions:
            return ("func", mod_model.functions[name], mod_path)
        imp = mod_model.imports.get(name)
        if imp is not None:
            lvl, mod, orig_name = imp
            target = _resolve_local_module_file(mod_path, level=lvl, module=mod, pkg_roots=self.pkg_roots)
            if target is not None:
                tmod = _load_module_model(target, staged=self.staged)
                if tmod is not None:
                    return self.resolve_symbol(target, tmod, orig_name, depth=depth + 1)
        return None

    def resolve_class(
        self,
        mod_path: Path,
        mod_model: _ModuleModel,
        name: str,
        *,
        visiting: set[tuple[str, str]] | None = None,
    ) -> _ResolvedClass | None:
        ckey = (_norm_key(mod_path), name)
        if ckey in self._class_cache:
            return self._class_cache[ckey]
        seen = set(visiting or ())
        if ckey in seen:
            return None
        seen.add(ckey)

        sym = self.resolve_symbol(mod_path, mod_model, name)
        if sym is None or sym[0] != "class":
            self._class_cache[ckey] = None
            return None
        _, cinfo, owner_path = sym
        owner_model = _load_module_model(owner_path, staged=self.staged)
        if owner_model is None:
            self._class_cache[ckey] = None
            return None

        is_open = cinfo.is_open
        members = set(cinfo.members)
        field_types = dict(cinfo.field_types)
        element_types = dict(cinfo.element_types)
        methods = dict(cinfo.methods)
        dc_fields = set(cinfo.dataclass_fields)
        init_kwargs: set[str] | None = None
        init_var_kw = False

        base_inits: list[tuple[set[str] | None, bool]] = []
        for bname in cinfo.bases:
            if bname in _CLOSED_STDLIB_BASES:
                continue
            resolved_base = self.resolve_class(owner_path, owner_model, bname, visiting=seen)
            if resolved_base is None:
                is_open = True
                continue
            if resolved_base.is_open:
                is_open = True
            members.update(resolved_base.members)
            for fk, fv in resolved_base.field_types.items():
                field_types.setdefault(fk, fv)
            for ek, ev in resolved_base.element_types.items():
                element_types.setdefault(ek, ev)
            for mk, mv in resolved_base.methods.items():
                methods.setdefault(mk, mv)
            base_inits.append((resolved_base.init_kwargs, resolved_base.init_accepts_var_kw))

        if cinfo.own_init is not None:
            init_kwargs = set(cinfo.own_init.kwargs)
            init_var_kw = cinfo.own_init.accepts_var_kw
        elif cinfo.is_dataclass:
            merged_dc = set(dc_fields)
            for bk, bvar in base_inits:
                if bvar:
                    init_var_kw = True
                elif bk is not None:
                    merged_dc.update(bk)
            init_kwargs = merged_dc
        elif base_inits:
            init_kwargs, init_var_kw = base_inits[0]
        else:
            init_var_kw = True

        res = _ResolvedClass(
            name=cinfo.name,
            is_open=is_open,
            members=members,
            field_types=field_types,
            element_types=element_types,
            methods=methods,
            init_kwargs=init_kwargs,
            init_accepts_var_kw=init_var_kw,
            owner_file=owner_path,
        )
        self._class_cache[ckey] = res
        return res


def _suggest(missing: str, valid: set[str], limit: int = 5) -> str:
    public = sorted(x for x in valid if not x.startswith("__"))
    close = difflib.get_close_matches(missing, public, n=limit, cutoff=0.45)
    if close:
        return f" Did you mean: {', '.join(close)}?"
    sample = public[:8]
    tail = ", ..." if len(public) > 8 else ""
    return f" Valid: {', '.join(sample)}{tail}" if sample else ""


def _analyze_violations(
    path: Path,
    text: str,
    *,
    resolver: _SymbolResolver,
    label: str,
) -> list[tuple[tuple[str, str, str], str]]:
    """Return list of ``((kind, owner, bad_name), message)`` violations for *text*."""
    try:
        tree = ast.parse(text.removeprefix("\ufeff"))
    except SyntaxError:
        return []
    mod_model = _parse_module_model(text)
    if mod_model is None:
        return []

    violations: list[tuple[tuple[str, str, str], str]] = []
    seen_line_keys: set[tuple[int, str, str, str]] = set()

    def _add(lineno: int, kind: str, owner: str, bad: str, msg: str) -> None:
        lk = (lineno, kind, owner, bad)
        if lk not in seen_line_keys:
            seen_line_keys.add(lk)
            violations.append(((kind, owner, bad), msg))

    def _resolve_expr_class(
        expr: ast.expr,
        env_types: dict[str, _ResolvedClass],
    ) -> _ResolvedClass | None:
        if isinstance(expr, ast.Name):
            return env_types.get(expr.id)
        if isinstance(expr, ast.Attribute):
            parent_cls = _resolve_expr_class(expr.value, env_types)
            if parent_cls is not None:
                ft = parent_cls.field_types.get(expr.attr)
                if ft:
                    owner_mod = _load_module_model(parent_cls.owner_file, staged=resolver.staged)
                    if owner_mod is not None:
                        return resolver.resolve_class(parent_cls.owner_file, owner_mod, ft)
        return None

    def _resolve_expr_elem_class(
        expr: ast.expr,
        env_types: dict[str, _ResolvedClass],
        env_elems: dict[str, _ResolvedClass],
    ) -> _ResolvedClass | None:
        if isinstance(expr, ast.Name):
            return env_elems.get(expr.id)
        if isinstance(expr, ast.Attribute):
            parent_cls = _resolve_expr_class(expr.value, env_types)
            if parent_cls is not None:
                et = parent_cls.element_types.get(expr.attr)
                if et:
                    owner_mod = _load_module_model(parent_cls.owner_file, staged=resolver.staged)
                    if owner_mod is not None:
                        return resolver.resolve_class(parent_cls.owner_file, owner_mod, et)
        return None

    def _check_expr(
        node: ast.AST,
        env_types: dict[str, _ResolvedClass],
        enclosing_cls: str | None,
    ) -> None:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Attribute):
                attr = sub.attr
                if attr.startswith("__") and attr.endswith("__"):
                    continue
                if (
                    enclosing_cls
                    and isinstance(sub.ctx, ast.Store)
                    and isinstance(sub.value, ast.Name)
                    and sub.value.id == "self"
                ):
                    continue
                cls = _resolve_expr_class(sub.value, env_types)
                if cls is not None and not cls.is_open and attr not in cls.members:
                    ln = int(getattr(sub, "lineno", 1))
                    _add(
                        ln,
                        "attr",
                        cls.name,
                        attr,
                        f"AttrError guard ({label}:{ln}): '{cls.name}' has no attribute '{attr}'.{_suggest(attr, cls.members)}",
                    )
            elif isinstance(sub, ast.Call) and sub.keywords:
                ln = int(getattr(sub, "lineno", 1))
                kw_names = [kw.arg for kw in sub.keywords if kw.arg is not None]
                if not kw_names:
                    continue
                callee_name = ""
                valid_kwargs: set[str] | None = None
                accepts_var_kw = True

                if isinstance(sub.func, ast.Name):
                    sym = resolver.resolve_symbol(path, mod_model, sub.func.id)
                    if sym is not None:
                        kind, info, _ = sym
                        callee_name = sub.func.id
                        if kind == "func":
                            valid_kwargs = info.kwargs
                            accepts_var_kw = info.accepts_var_kw
                        elif kind == "class":
                            rcls = resolver.resolve_class(path, mod_model, sub.func.id)
                            if rcls is not None:
                                valid_kwargs = rcls.init_kwargs
                                accepts_var_kw = rcls.init_accepts_var_kw
                elif isinstance(sub.func, ast.Attribute):
                    cls = _resolve_expr_class(sub.func.value, env_types)
                    if cls is not None and sub.func.attr in cls.methods:
                        minfo = cls.methods[sub.func.attr]
                        callee_name = f"{cls.name}.{sub.func.attr}"
                        valid_kwargs = minfo.kwargs
                        accepts_var_kw = minfo.accepts_var_kw

                if not accepts_var_kw and valid_kwargs is not None:
                    for kw in kw_names:
                        if kw not in valid_kwargs:
                            _add(
                                ln,
                                "kwarg",
                                callee_name,
                                kw,
                                f"KwargError guard ({label}:{ln}): '{callee_name}()' got unexpected keyword argument '{kw}'.{_suggest(kw, valid_kwargs)}",
                            )

    def _walk_stmts(
        stmts: list[ast.stmt],
        env_types: dict[str, _ResolvedClass],
        env_elems: dict[str, _ResolvedClass],
        enclosing_cls: str | None,
    ) -> None:
        local_types = dict(env_types)
        local_elems = dict(env_elems)
        for st in stmts:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _check_func(st, local_types, local_elems, enclosing_cls=enclosing_cls)
            elif isinstance(st, ast.ClassDef):
                rcls = resolver.resolve_class(path, mod_model, st.name)
                for item in st.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        m_types = dict(local_types)
                        if rcls is not None:
                            m_types["self"] = rcls
                        _check_func(item, m_types, local_elems, enclosing_cls=st.name)
            elif isinstance(st, ast.AnnAssign):
                if st.value is not None:
                    _check_expr(st.value, local_types, enclosing_cls)
                if isinstance(st.target, ast.Name):
                    dt, et = _unwrap_type_name(st.annotation)
                    if dt:
                        rc = resolver.resolve_class(path, mod_model, dt)
                        if rc is not None:
                            local_types[st.target.id] = rc
                    if et:
                        re_c = resolver.resolve_class(path, mod_model, et)
                        if re_c is not None:
                            local_elems[st.target.id] = re_c
            elif isinstance(st, ast.Assign):
                _check_expr(st.value, local_types, enclosing_cls)
                for tgt in st.targets:
                    _check_expr(tgt, local_types, enclosing_cls)
                if len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                    vname = st.targets[0].id
                    bound_cls: _ResolvedClass | None = None
                    if isinstance(st.value, ast.Call) and isinstance(st.value.func, ast.Name):
                        bound_cls = resolver.resolve_class(path, mod_model, st.value.func.id)
                    else:
                        bound_cls = _resolve_expr_class(st.value, local_types)
                    if bound_cls is not None:
                        local_types[vname] = bound_cls
                    else:
                        local_types.pop(vname, None)
            elif isinstance(st, (ast.For, ast.AsyncFor)):
                _check_expr(st.iter, local_types, enclosing_cls)
                loop_types = dict(local_types)
                if isinstance(st.target, ast.Name):
                    ec = _resolve_expr_elem_class(st.iter, local_types, local_elems)
                    if ec is not None:
                        loop_types[st.target.id] = ec
                    else:
                        loop_types.pop(st.target.id, None)
                _walk_stmts(st.body, loop_types, local_elems, enclosing_cls)
                if st.orelse:
                    _walk_stmts(st.orelse, local_types, local_elems, enclosing_cls)
            elif isinstance(st, ast.If):
                _check_expr(st.test, local_types, enclosing_cls)
                _walk_stmts(st.body, local_types, local_elems, enclosing_cls)
                if st.orelse:
                    _walk_stmts(st.orelse, local_types, local_elems, enclosing_cls)
            elif isinstance(st, (ast.With, ast.AsyncWith)):
                for item in st.items:
                    _check_expr(item.context_expr, local_types, enclosing_cls)
                _walk_stmts(st.body, local_types, local_elems, enclosing_cls)
            elif isinstance(st, ast.Try):
                _walk_stmts(st.body, local_types, local_elems, enclosing_cls)
                for h in st.handlers:
                    _walk_stmts(h.body, local_types, local_elems, enclosing_cls)
                if st.orelse:
                    _walk_stmts(st.orelse, local_types, local_elems, enclosing_cls)
                if st.finalbody:
                    _walk_stmts(st.finalbody, local_types, local_elems, enclosing_cls)
            elif isinstance(st, ast.While):
                _check_expr(st.test, local_types, enclosing_cls)
                _walk_stmts(st.body, local_types, local_elems, enclosing_cls)
                if st.orelse:
                    _walk_stmts(st.orelse, local_types, local_elems, enclosing_cls)
            else:
                _check_expr(st, local_types, enclosing_cls)

    def _check_func(
        fn: ast.FunctionDef | ast.AsyncFunctionDef,
        parent_types: dict[str, _ResolvedClass],
        parent_elems: dict[str, _ResolvedClass],
        *,
        enclosing_cls: str | None,
    ) -> None:
        f_types = dict(parent_types)
        f_elems = dict(parent_elems)
        all_args = list(fn.args.posonlyargs) + list(fn.args.args) + list(fn.args.kwonlyargs)
        for arg in all_args:
            if arg.annotation is None:
                continue
            dt, et = _unwrap_type_name(arg.annotation)
            if dt:
                rc = resolver.resolve_class(path, mod_model, dt)
                if rc is not None:
                    f_types[arg.arg] = rc
            if et:
                re_c = resolver.resolve_class(path, mod_model, et)
                if re_c is not None:
                    f_elems[arg.arg] = re_c
        _walk_stmts(fn.body, f_types, f_elems, enclosing_cls)

    _walk_stmts(tree.body, {}, {}, enclosing_cls=None)
    return violations


def check_python_members_and_kwargs(
    path: Path,
    new_text: str,
    orig_text: str,
    *,
    root: Path | None = None,
    display_name: str | None = None,
    staged: dict[Path, str] | None = None,
) -> list[str]:
    """Gate #5: validate newly introduced typed attributes and local kwargs against ASTs.

    Returns a list of concise error messages (empty list when clean).
    """
    if path.suffix.lower() not in PYTHON_SOURCE_SUFFIXES:
        return []
    from .edit_guards import is_self_host_workspace, self_host_bypass_enabled

    if self_host_bypass_enabled() and is_self_host_workspace(path):
        return []
    pkg_roots = _candidate_pkg_roots(path, root)
    label = display_name or str(path)
    resolver = _SymbolResolver(path, pkg_roots, staged)
    new_viols = _analyze_violations(path, new_text, resolver=resolver, label=label)
    if not new_viols:
        return []
    if orig_text:
        orig_viols = _analyze_violations(path, orig_text, resolver=resolver, label=label)
        orig_keys = {k for k, _ in orig_viols}
        return [msg for k, msg in new_viols if k not in orig_keys]
    return [msg for _, msg in new_viols]

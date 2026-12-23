"""Built-in libclang AST state-design checks for embedded C/C++ governance."""

from __future__ import annotations

import ctypes
import re
import subprocess
from pathlib import Path
from typing import Any


STATE_DESIGN_METRIC_RULES: frozenset[str] = frozenset({
    "oel-struct-field-count",
    "oel-struct-bool-count",
    "oel-file-static-count",
    "oel-file-static-bool-count",
})
STATE_DESIGN_ENTITY_RULES: frozenset[str] = frozenset({
    "oel-external-mutable-global",
})
STATE_DESIGN_RULES: frozenset[str] = STATE_DESIGN_METRIC_RULES | STATE_DESIGN_ENTITY_RULES

DEFAULT_STATE_DESIGN_CONFIG: dict[str, Any] = {
    "enabled": True,
    "required": False,
    "policy": "blocking",
    "max_external_mutable_globals": 0,
    "max_struct_fields": 12,
    "max_struct_bools": 3,
    "max_file_statics": 6,
    "max_file_static_bools": 2,
    "exempt_packed_structs": True,
    "exempt_section_globals": True,
    "exempt_symbol_prefixes": [],
}

_CXCURSOR_STRUCT_DECL = 2
_CXCURSOR_UNION_DECL = 3
_CXCURSOR_CLASS_DECL = 4
_CXCURSOR_FIELD_DECL = 6
_CXCURSOR_VAR_DECL = 9
_CXCURSOR_TYPEDEF_DECL = 20
_CXCURSOR_NAMESPACE = 22
_CXCURSOR_LINKAGE_SPEC = 23
_CXCURSOR_CLASS_TEMPLATE = 31
_CXCURSOR_CLASS_TEMPLATE_PARTIAL_SPEC = 32
_CXCURSOR_INVALID_FILE = 70
_CXCURSOR_TRANSLATION_UNIT = 300
_CXCURSOR_UNEXPOSED_ATTR = 400
_CXCURSOR_PACKED_ATTR = 408

_RECORD_DECL_KINDS = (
    _CXCURSOR_STRUCT_DECL,
    _CXCURSOR_CLASS_DECL,
    _CXCURSOR_CLASS_TEMPLATE,
    _CXCURSOR_CLASS_TEMPLATE_PARTIAL_SPEC,
)

_CXTYPE_BOOL = 3
_CXTYPE_CONSTANT_ARRAY = 112
_CXTYPE_INCOMPLETE_ARRAY = 114
_CXTYPE_VARIABLE_ARRAY = 115
_ARRAY_TYPE_KINDS = (_CXTYPE_CONSTANT_ARRAY, _CXTYPE_INCOMPLETE_ARRAY, _CXTYPE_VARIABLE_ARRAY)

_CXLINKAGE_INTERNAL = 2
_CXLINKAGE_EXTERNAL = 4

_CX_SC_EXTERN = 2

_PRAGMA_PACK_RE = re.compile(r"^\s*#\s*pragma\s+pack\s*\(([^)]*)\)")


def normalize_state_design_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = dict(DEFAULT_STATE_DESIGN_CONFIG)
    if isinstance(raw, dict):
        cfg.update(raw)
    cfg["exempt_symbol_prefixes"] = [str(p) for p in (cfg.get("exempt_symbol_prefixes") or ()) if str(p)]
    return cfg


def _rel_posix(fname: str, root_resolved: Path) -> str | None:
    if not fname:
        return None
    try:
        resolved = Path(fname).resolve()
        if not resolved.is_relative_to(root_resolved):
            return None
        return resolved.relative_to(root_resolved).as_posix()
    except OSError:
        return None


def _is_mutable_object_type(lib, cx_type) -> bool:
    cur = lib.clang_getCanonicalType(cx_type)
    while True:
        if lib.clang_isConstQualifiedType(cur):
            return False
        if cur.kind not in _ARRAY_TYPE_KINDS:
            return True
        cur = lib.clang_getCanonicalType(lib.clang_getArrayElementType(cur))


def _is_bool_type(lib, cx_type, cx_str_fn) -> bool:
    canon = lib.clang_getCanonicalType(cx_type)
    if canon.kind == _CXTYPE_BOOL:
        return True
    spelling = cx_str_fn(lib, lib.clang_getTypeSpelling(cx_type))
    tokens = [tok for tok in spelling.replace("*", " * ").split() if tok not in ("const", "volatile", "restrict", "__restrict", "__restrict__")]
    return tokens == ["bool"] or tokens == ["_Bool"]


def _cursor_tokens(lib, tu, cursor, token_cls, cx_str_fn) -> list[str]:
    extent = lib.clang_getCursorExtent(cursor)
    tokens = ctypes.POINTER(token_cls)()
    num_tokens = ctypes.c_uint(0)
    lib.clang_tokenize(tu, extent, ctypes.byref(tokens), ctypes.byref(num_tokens))
    try:
        return [cx_str_fn(lib, lib.clang_getTokenSpelling(tu, tokens[idx])) for idx in range(num_tokens.value)]
    finally:
        if num_tokens.value > 0:
            lib.clang_disposeTokens(tu, tokens, num_tokens)


def _has_section_attr(lib, tu, children, token_cls, cx_str_fn) -> bool:
    """Detect top-level section(...)/__section__(...) attributes, never nested args like aligned(section(1))."""
    for child in children:
        if child.kind < _CXCURSOR_UNEXPOSED_ATTR:
            continue
        toks = _cursor_tokens(lib, tu, child, token_cls, cx_str_fn)
        if not toks:
            continue
        # Strip outer `__attribute__(( ... ))` or `[[ ... ]]` wrapper so depth == 0 means top-level attribute list.
        start = 0
        end = len(toks)
        if toks[0] in ("__attribute__", "__attribute") and len(toks) >= 5 and toks[1] == "(" and toks[2] == "(":
            start = 3
            if toks[-1] == ")" and toks[-2] == ")":
                end = len(toks) - 2
        elif len(toks) >= 4 and toks[0] == "[" and toks[1] == "[":
            start = 2
            if toks[-1] == "]" and toks[-2] == "]":
                end = len(toks) - 2
        depth = 0
        for idx in range(start, end):
            tok = toks[idx]
            if tok == "(":
                depth += 1
                continue
            if tok == ")":
                depth = max(0, depth - 1)
                continue
            if depth == 0 and tok in ("section", "__section__"):
                if idx + 1 < end and toks[idx + 1] == "(":
                    if idx == start or toks[idx - 1] in (",", "::", "("):
                        return True
    return False


_LINE_MARKER_RE = re.compile(r'^#\s+(\d+)\s+"([^"]+)"')


def _preprocessed_pack_map(clang_exe: str | None, source_file: str, compile_args: list[str] | None, root_resolved: Path) -> dict[str, set[int]]:
    """Run real preprocessor (`clang -E`) once on demand to compute active `#pragma pack(1|2)` lines across `#if` and `#include`."""
    packed_by_file: dict[str, set[int]] = {}
    if not clang_exe:
        return packed_by_file
    filtered: list[str] = []
    skip_next = False
    for arg in (compile_args or ()):
        if skip_next:
            skip_next = False
            continue
        if arg in ("-o", "-MF", "-MT", "-MQ"):
            skip_next = True
            continue
        if arg in ("-c", "-S", "-E", "-fsyntax-only"):
            continue
        filtered.append(arg)
    cmd = [clang_exe, "-E", *filtered, source_file]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return packed_by_file
    if proc.returncode != 0:
        return packed_by_file

    cur_file: str | None = _rel_posix(source_file, root_resolved)
    cur_line = 1
    current_pack: int | None = None
    stack: list[int | None] = []
    for raw_line in proc.stdout.splitlines():
        lm = _LINE_MARKER_RE.match(raw_line)
        if lm:
            cur_line = int(lm.group(1))
            marker_path = lm.group(2).replace("\\\\", "\\")
            cur_file = _rel_posix(marker_path, root_resolved)
            continue
        pm = _PRAGMA_PACK_RE.match(raw_line)
        if pm:
            args = [part.strip() for part in pm.group(1).split(",") if part.strip()]
            if not args:
                current_pack = None
            elif args[0] == "push":
                stack.append(current_pack)
                for item in args[1:]:
                    if item.isdigit():
                        current_pack = int(item)
                        break
            elif args[0] == "pop":
                current_pack = stack.pop() if stack else None
            elif args[0].isdigit():
                current_pack = int(args[0])
        elif current_pack in (1, 2) and cur_file is not None:
            packed_by_file.setdefault(cur_file, set()).add(cur_line)
        cur_line += 1
    return packed_by_file


def _strip_array_element_type(lib, cx_type):
    cur = lib.clang_getCanonicalType(cx_type)
    while cur.kind in _ARRAY_TYPE_KINDS:
        cur = lib.clang_getCanonicalType(lib.clang_getArrayElementType(cur))
    return cur


def _is_packed_struct(
    lib,
    struct_cursor,
    children,
    direct_fields,
    rel_file: str,
    line_no: int,
    children_of,
    get_preproc_pack_map,
) -> bool:
    if any(child.kind == _CXCURSOR_PACKED_ATTR for child in children):
        return True
    struct_type = lib.clang_getCanonicalType(lib.clang_getCursorType(struct_cursor))
    struct_align = int(lib.clang_Type_getAlignOf(struct_type))
    max_unpacked_field_align = 1
    for field in direct_fields:
        if any(fc.kind == _CXCURSOR_PACKED_ATTR for fc in children_of(field)):
            continue
        if lib.clang_Cursor_isBitField(field):
            continue
        elem = _strip_array_element_type(lib, lib.clang_getCursorType(field))
        f_align = int(lib.clang_Type_getAlignOf(elem))
        if f_align > max_unpacked_field_align:
            max_unpacked_field_align = f_align
        # Detect compressed layout even when an explicit aligned(N) attribute raises outer struct alignment.
        off_bits = int(lib.clang_Cursor_getOffsetOfField(field))
        if off_bits >= 0 and f_align > 1 and (off_bits % (f_align * 8)) != 0:
            return True
    if struct_align > 0 and max_unpacked_field_align > struct_align:
        return True
    # Consult real preprocessor `#pragma pack(1|2)` map on demand (covers pack(2) of shorts, pure-byte pack(1),
    # pack(1)+aligned(4), and cross-include pack blocks while remaining immune to #if 0 and comments).
    pack_map = get_preproc_pack_map()
    return line_no in pack_map.get(rel_file, ())


def _is_unnamed_spelling(name: str) -> bool:
    return (
        not name
        or "(unnamed" in name
        or "(anonymous" in name
    )


def _matches_prefix(name: str, prefixes: list[str]) -> bool:
    if not name:
        return False
    leaf = name.rsplit("::", 1)[-1]
    return any(name.startswith(prefix) or leaf.startswith(prefix) for prefix in prefixes)


def _short_label(text: str, max_len: int = 36) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def _format_struct_fields_msg(name: str, val: int, thr: int) -> str:
    label = _short_label(name, 36)
    return (
        f"struct '{label}' has {val} direct fields (threshold {thr}). "
        "Split cohesive sub-structs/arrays or use explicit FSM/table-driven design instead of flat fields; "
        "avoid opaque bitmasks."
    )


def _format_struct_bools_msg(name: str, val: int, thr: int) -> str:
    label = _short_label(name, 36)
    return (
        f"struct '{label}' has {val} bool fields (threshold {thr}). "
        "Replace mutually exclusive flags with an explicit FSM enum state or isolate event lifecycles in a sub-struct; "
        "avoid opaque bitmasks."
    )


def _format_file_statics_msg(rel_file: str, val: int, thr: int) -> str:
    label = _short_label(rel_file, 36)
    return (
        f"file '{label}' defines {val} mutable file-scope statics (threshold {thr}). "
        "Consolidate module state into a cohesive context struct, explicit FSM, or table/strategy dispatch "
        "instead of scattered globals."
    )


def _format_file_static_bools_msg(rel_file: str, val: int, thr: int) -> str:
    label = _short_label(rel_file, 36)
    return (
        f"file '{label}' defines {val} mutable file-scope bools (threshold {thr}). "
        "Replace scattered bool flags with an explicit FSM enum state or cohesive sub-struct lifecycle; "
        "avoid opaque bitmasks."
    )


def _format_external_global_msg(name: str, thr: int) -> str:
    label = _short_label(name, 40)
    return (
        f"external mutable global definition '{label}' (threshold {thr}). "
        "Narrow to file-scope 'static' behind narrow APIs, make top-level 'const', "
        "or add a scoped suppression with reason."
    )


def _semantic_scope_parts(lib, cursor, location_of, cx_str_fn) -> tuple[str, ...]:
    """Walk semantic parents to recover enclosing namespaces/records even for out-of-namespace definitions like `int A::g = 1;`."""
    parts: list[str] = []
    cur = cursor
    for _ in range(32):
        parent = lib.clang_getCursorSemanticParent(cur)
        if parent.kind in (0, _CXCURSOR_INVALID_FILE, _CXCURSOR_TRANSLATION_UNIT):
            break
        if parent.kind == _CXCURSOR_NAMESPACE:
            _, ln, col = location_of(parent)
            name = cx_str_fn(lib, lib.clang_getCursorSpelling(parent)) or f"<anon_ns@L{ln}C{col}>"
            parts.append(name)
        elif parent.kind in _RECORD_DECL_KINDS:
            _, ln, col = location_of(parent)
            raw = cx_str_fn(lib, lib.clang_getCursorSpelling(parent))
            parts.append(f"<anon>@L{ln}C{col}" if _is_unnamed_spelling(raw) else raw)
        cur = parent
    parts.reverse()
    return tuple(parts)


def _strip_outer_qualifier(type_spelling: str) -> str:
    """Strip leading struct/class keyword and outer namespace qualifiers without splitting inside template `<...>` args."""
    s = type_spelling.strip()
    for prefix in ("struct ", "class "):
        if s.startswith(prefix):
            s = s[len(prefix):].strip()
    head, sep, tail = s.partition("<")
    leaf_head = head.rsplit("::", 1)[-1].strip()
    return f"{leaf_head}{sep}{tail}" if sep else leaf_head


def _record_leaf_name(lib, node, typedef_names: dict[str, str], ln: int, col: int, cx_str_fn) -> str:
    canon = lib.clang_getCanonicalCursor(node)
    usr = cx_str_fn(lib, lib.clang_getCursorUSR(canon))
    raw_name = cx_str_fn(lib, lib.clang_getCursorSpelling(node))
    if _is_unnamed_spelling(raw_name) or bool(lib.clang_Cursor_isAnonymous(node)):
        return typedef_names.get(usr, "")
    # For explicit/partial template specializations, clang_getTypeSpelling preserves template arguments (e.g. `Box<A::T>`).
    type_spelling = cx_str_fn(lib, lib.clang_getTypeSpelling(lib.clang_getCursorType(node)))
    if "<" in type_spelling and ">" in type_spelling:
        leaf = _strip_outer_qualifier(type_spelling)
        if leaf and not _is_unnamed_spelling(leaf):
            return leaf
    return raw_name


def _is_single_decl_linkage_spec(lib, tu, linkage_cursor, token_cls, cx_str_fn) -> bool:
    """Return True for single-declaration `extern "C" int decl;` (no brace block)."""
    toks = _cursor_tokens(lib, tu, linkage_cursor, token_cls, cx_str_fn)
    return "{" not in toks


def collect_state_design_issues(
    lib,
    tu,
    root_cursor,
    source_file: str,
    root_resolved: Path,
    state_config: dict[str, Any],
    *,
    children_of,
    location_of,
    cx_str_fn,
    token_cls,
    clang_exe: str | None = None,
    compile_args: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Inspect one parsed libclang TU for struct bloat, bool flag explosion, file statics, and mutable globals."""
    cfg = normalize_state_design_config(state_config)
    if not cfg.get("enabled", True):
        return []

    severity = "warning" if cfg.get("policy") == "report_only" else "error"
    max_ext = int(cfg["max_external_mutable_globals"])
    max_fields = int(cfg["max_struct_fields"])
    max_sbools = int(cfg["max_struct_bools"])
    max_statics = int(cfg["max_file_statics"])
    max_fbools = int(cfg["max_file_static_bools"])
    exempt_packed = bool(cfg.get("exempt_packed_structs", True))
    exempt_section = bool(cfg.get("exempt_section_globals", True))
    exempt_prefixes: list[str] = list(cfg.get("exempt_symbol_prefixes", []))

    preproc_pack_cache: list[dict[str, set[int]] | None] = [None]

    def _get_preproc_pack_map() -> dict[str, set[int]]:
        if preproc_pack_cache[0] is None:
            preproc_pack_cache[0] = _preprocessed_pack_map(clang_exe, source_file, compile_args, root_resolved)
        return preproc_pack_cache[0]

    typedef_names: dict[str, str] = {}

    # Collect (node, scope_parts, in_single_linkage_decl) across TU, namespaces, and extern "C" blocks.
    scoped_decls: list[tuple[Any, tuple[str, ...], bool]] = []

    def _collect_decls(parent, scope: tuple[str, ...], single_linkage: bool) -> None:
        for child in children_of(parent):
            if child.kind == _CXCURSOR_LINKAGE_SPEC:
                is_single = single_linkage or _is_single_decl_linkage_spec(lib, tu, child, token_cls, cx_str_fn)
                _collect_decls(child, scope, is_single)
            elif child.kind == _CXCURSOR_NAMESPACE:
                _, ns_ln, _ = location_of(child)
                ns_name = cx_str_fn(lib, lib.clang_getCursorSpelling(child)) or f"<anon_ns@L{ns_ln}>"
                _collect_decls(child, (*scope, ns_name), single_linkage)
            else:
                scoped_decls.append((child, scope, single_linkage))

    _collect_decls(root_cursor, (), False)

    # Pass 1: map record USR -> typedef name so anonymous `typedef struct { ... } Foo_T;` gets a stable entity key.
    def _index_typedefs(node) -> None:
        if node.kind == _CXCURSOR_TYPEDEF_DECL:
            td_name = cx_str_fn(lib, lib.clang_getCursorSpelling(node))
            if td_name:
                underlying = lib.clang_getCanonicalType(lib.clang_getTypedefDeclUnderlyingType(node))
                decl = lib.clang_getTypeDeclaration(underlying)
                if decl.kind in (_CXCURSOR_STRUCT_DECL, _CXCURSOR_CLASS_DECL):
                    canon_decl = lib.clang_getCanonicalCursor(decl)
                    usr = cx_str_fn(lib, lib.clang_getCursorUSR(canon_decl))
                    if usr and usr not in typedef_names:
                        typedef_names[usr] = td_name
        elif node.kind in _RECORD_DECL_KINDS:
            for sub in children_of(node):
                if sub.kind == _CXCURSOR_TYPEDEF_DECL or sub.kind in _RECORD_DECL_KINDS:
                    _index_typedefs(sub)

    for node, _, _ in scoped_decls:
        _index_typedefs(node)

    issues: list[dict[str, Any]] = []
    seen_structs: set[tuple[str, str]] = set()
    ext_globals_by_usr: dict[str, dict[str, Any]] = {}
    file_statics_by_usr: dict[str, dict[str, Any]] = {}

    def _visit_record(node, scope: tuple[str, ...], parent_is_record: bool = False) -> None:
        if node.kind not in _RECORD_DECL_KINDS:
            return
        if not lib.clang_isCursorDefinition(node):
            return
        fname, ln, col = location_of(node)
        rel = _rel_posix(fname, root_resolved)
        base_name = _record_leaf_name(lib, node, typedef_names, ln, col, cx_str_fn)
        is_anon_embedded = parent_is_record and (not base_name or bool(lib.clang_Cursor_isAnonymousRecordDecl(node)))
        sem_scope = _semantic_scope_parts(lib, node, location_of, cx_str_fn) or scope
        leaf_key = base_name or f"<anon>@L{ln}C{col}"
        qualified_name = "::".join((*sem_scope, leaf_key)) if sem_scope else leaf_key
        children = children_of(node)

        if rel is not None and ln >= 1 and not is_anon_embedded:
            struct_key = (rel, qualified_name)
            if struct_key not in seen_structs and not _matches_prefix(qualified_name, exempt_prefixes):
                seen_structs.add(struct_key)
                direct_fields = [c for c in children if c.kind == _CXCURSOR_FIELD_DECL]
                # Anonymous embedded struct/union members without a named FieldDecl still occupy a direct member slot.
                anon_record_members = [
                    c for c in children
                    if c.kind in (_CXCURSOR_STRUCT_DECL, _CXCURSOR_UNION_DECL)
                    and bool(lib.clang_Cursor_isAnonymousRecordDecl(c))
                ]
                field_count = len(direct_fields) + len(anon_record_members)
                bool_count = sum(1 for f in direct_fields if _is_bool_type(lib, lib.clang_getCursorType(f), cx_str_fn))
                if (field_count > max_fields or bool_count > max_sbools) and not (
                    exempt_packed and _is_packed_struct(
                        lib, node, children, direct_fields, rel, ln, children_of, _get_preproc_pack_map,
                    )
                ):
                    if field_count > max_fields:
                        issues.append({
                            "file": fname,
                            "line": ln,
                            "column": col,
                            "rule": "oel-struct-field-count",
                            "severity": severity,
                            "message": _format_struct_fields_msg(qualified_name, field_count, max_fields),
                            "metric": {"entity": f"struct_fields:{rel}:{qualified_name}", "value": field_count, "threshold": max_fields},
                        })
                    if bool_count > max_sbools:
                        issues.append({
                            "file": fname,
                            "line": ln,
                            "column": col,
                            "rule": "oel-struct-bool-count",
                            "severity": severity,
                            "message": _format_struct_bools_msg(qualified_name, bool_count, max_sbools),
                            "metric": {"entity": f"struct_bools:{rel}:{qualified_name}", "value": bool_count, "threshold": max_sbools},
                        })

        next_scope = (*sem_scope, leaf_key)
        for child in children:
            if child.kind in _RECORD_DECL_KINDS:
                _visit_record(child, next_scope, parent_is_record=True)

    for node, scope, single_linkage in scoped_decls:
        if node.kind in _RECORD_DECL_KINDS:
            _visit_record(node, scope, parent_is_record=False)
            continue
        if node.kind == _CXCURSOR_TYPEDEF_DECL:
            for child in children_of(node):
                if child.kind in _RECORD_DECL_KINDS:
                    _visit_record(child, scope, parent_is_record=False)
            continue
        if node.kind != _CXCURSOR_VAR_DECL:
            continue
        fname, ln, col = location_of(node)
        rel = _rel_posix(fname, root_resolved)
        if rel is None or ln < 1:
            continue

        storage = int(lib.clang_Cursor_getStorageClass(node))
        is_def = bool(lib.clang_isCursorDefinition(node))
        init = lib.clang_Cursor_getVarDeclInitializer(node)
        has_init = init.kind not in (0, _CXCURSOR_INVALID_FILE)
        # Skip pure `extern int g;` and C++ single-statement `extern "C" int decl;` declarations without initializer.
        if (storage == _CX_SC_EXTERN or single_linkage) and not is_def and not has_init:
            continue

        var_type = lib.clang_getCursorType(node)
        if not _is_mutable_object_type(lib, var_type):
            continue

        raw_var_name = cx_str_fn(lib, lib.clang_getCursorSpelling(node))
        if not raw_var_name:
            continue
        sem_scope = _semantic_scope_parts(lib, node, location_of, cx_str_fn) or scope
        var_name = "::".join((*sem_scope, raw_var_name)) if sem_scope else raw_var_name
        if _matches_prefix(var_name, exempt_prefixes):
            continue

        children = children_of(node)
        has_sec = _has_section_attr(lib, tu, children, token_cls, cx_str_fn)
        linkage = int(lib.clang_getCursorLinkage(node))
        canon = lib.clang_getCanonicalCursor(node)
        usr = cx_str_fn(lib, lib.clang_getCursorUSR(canon)) or f"{rel}:{var_name}"
        is_bool = _is_bool_type(lib, var_type, cx_str_fn)

        entry = {
            "file": fname,
            "rel": rel,
            "line": ln,
            "column": col,
            "name": var_name,
            "is_bool": is_bool,
            "has_def": is_def or has_init,
            "has_section": has_sec,
        }

        if linkage == _CXLINKAGE_EXTERNAL:
            prev = ext_globals_by_usr.get(usr)
            if prev is None:
                ext_globals_by_usr[usr] = entry
            else:
                merged_section = prev["has_section"] or entry["has_section"]
                chosen = entry if (entry["has_def"] and not prev["has_def"]) else prev
                chosen["has_section"] = merged_section
                ext_globals_by_usr[usr] = chosen
        elif linkage == _CXLINKAGE_INTERNAL:
            prev = file_statics_by_usr.get(usr)
            if prev is None:
                file_statics_by_usr[usr] = entry
            else:
                chosen = entry if (entry["has_def"] and not prev["has_def"]) else prev
                file_statics_by_usr[usr] = chosen

    ext_entries = [
        item for item in sorted(ext_globals_by_usr.values(), key=lambda item: (item["rel"], item["line"], item["column"], item["name"]))
        if not (exempt_section and item["has_section"])
    ]
    ext_by_file: dict[str, list[dict[str, Any]]] = {}
    for item in ext_entries:
        ext_by_file.setdefault(item["rel"], []).append(item)
    for rel, items in ext_by_file.items():
        if len(items) > max_ext:
            for item in items:
                issues.append({
                    "file": item["file"],
                    "line": item["line"],
                    "column": item["column"],
                    "rule": "oel-external-mutable-global",
                    "severity": severity,
                    "message": _format_external_global_msg(item["name"], max_ext),
                    "metric": {"entity": f"global:{rel}:{item['name']}", "value": 1, "threshold": max_ext},
                })

    statics_by_file: dict[str, list[dict[str, Any]]] = {}
    for item in sorted(file_statics_by_usr.values(), key=lambda item: (item["rel"], item["line"], item["column"], item["name"])):
        statics_by_file.setdefault(item["rel"], []).append(item)
    for rel, static_entries in statics_by_file.items():
        total_statics = len(static_entries)
        if total_statics > max_statics:
            anchor = static_entries[0]
            issues.append({
                "file": anchor["file"],
                "line": anchor["line"],
                "column": anchor["column"],
                "rule": "oel-file-static-count",
                "severity": severity,
                "message": _format_file_statics_msg(rel, total_statics, max_statics),
                "metric": {"entity": f"file_statics:{rel}", "value": total_statics, "threshold": max_statics},
            })
        bool_statics = [item for item in static_entries if item["is_bool"]]
        if len(bool_statics) > max_fbools:
            anchor = bool_statics[0]
            issues.append({
                "file": anchor["file"],
                "line": anchor["line"],
                "column": anchor["column"],
                "rule": "oel-file-static-bool-count",
                "severity": severity,
                "message": _format_file_static_bools_msg(rel, len(bool_statics), max_fbools),
                "metric": {"entity": f"file_static_bools:{rel}", "value": len(bool_statics), "threshold": max_fbools},
            })

    return issues

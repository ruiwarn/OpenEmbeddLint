"""Strict Clang frontend diagnostics and private libclang AST packed-member escape detection."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ctypes
import json
import math
from pathlib import Path
import sys
from typing import Sequence

from .checks import (
    _run_logs,
    append_issue,
    effective_exclude_dirs,
    is_context_error,
    is_excluded_header_issue,
    record_tidy_output,
    relative,
    unavailable,
)
from .compilation import (
    SOURCE_SUFFIXES,
    compdb_sources,
    expand_response_arguments,
    find_compdb_entry,
    private_driver_arguments,
    resolve_entry_driver_arguments,
    sanitize_dependency_arguments,
    split_compiler_command,
)
from .execution import ERROR, FAIL, PASS, SKIP, CheckResult, Issue, Toolchain, ToolUnavailable, run_process


STRICT_ERROR_WARNINGS: tuple[str, ...] = (
    "-Waddress-of-packed-member",
    "-Wcast-align",
    "-Wvla",
    "-Walloca",
    "-Wimplicit-fallthrough",
    "-Wconditional-uninitialized",
    "-Wformat=2",
)
STRICT_ADVISORY_WARNINGS: tuple[str, ...] = (
    "-Wdouble-promotion",
    "-Wshadow",
    "-Wundef",
)
STRICT_ERROR_DIAGNOSTIC_CHECKS: tuple[str, ...] = (
    "clang-diagnostic-address-of-packed-member",
    "clang-diagnostic-cast-align",
    "clang-diagnostic-vla",
    "clang-diagnostic-vla-cxx-extension",
    "clang-diagnostic-alloca",
    "clang-diagnostic-implicit-fallthrough",
    "clang-diagnostic-conditional-uninitialized",
    "clang-diagnostic-format",
    "clang-diagnostic-format-security",
)
DEFAULT_ADVISORY_DIAGNOSTIC_RULES: tuple[str, ...] = (
    "clang-diagnostic-double-promotion",
    "clang-diagnostic-shadow",
    "clang-diagnostic-undef",
)


def strict_clang_extra_args(config: dict, *, force: bool = False) -> list[str]:
    """Return curated Clang frontend warning flags for --extra-arg-before injection."""
    section = config.get("compiler_diagnostics") or {}
    mode = "required" if force else section.get("mode", "auto")
    if mode == "off":
        return []
    custom = section.get("warning_flags")
    if isinstance(custom, list):
        return [str(flag) for flag in custom if str(flag).startswith("-W")]
    return [*STRICT_ERROR_WARNINGS, *STRICT_ADVISORY_WARNINGS]


def strict_clang_tidy_check_globs(config: dict, *, force: bool = False) -> list[str]:
    """Return clang-diagnostic-* check names so clang-tidy does not filter injected -W flags."""
    section = config.get("compiler_diagnostics") or {}
    mode = "required" if force else section.get("mode", "auto")
    if mode == "off":
        return []
    custom = section.get("warning_flags")
    if isinstance(custom, list):
        names = []
        for flag in custom:
            text = str(flag)
            if text.startswith("-W") and not text.startswith("-Wno-"):
                base = text[2:].split("=", 1)[0]
                if base:
                    names.append(f"clang-diagnostic-{base}")
        return names
    return [*STRICT_ERROR_DIAGNOSTIC_CHECKS, *DEFAULT_ADVISORY_DIAGNOSTIC_RULES]


def default_compiler_severity_overrides(config: dict, *, force: bool = False) -> list[dict]:
    """Promote curated strict frontend errors (even on custom .clang-tidy) and keep advisory ones as warning."""
    section = config.get("compiler_diagnostics") or {}
    mode = "required" if force else section.get("mode", "auto")
    if mode == "off":
        return []
    overrides = [{"check": rule, "severity": "error"} for rule in STRICT_ERROR_DIAGNOSTIC_CHECKS]
    overrides.extend({"check": rule, "severity": "warning"} for rule in DEFAULT_ADVISORY_DIAGNOSTIC_RULES)
    return overrides


# ---------- Isolated libclang AST worker (invoked via python -m / -c subprocess) ----------

class _CXString(ctypes.Structure):
    _fields_ = [("data", ctypes.c_void_p), ("private_flags", ctypes.c_uint)]


class _CXType(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_int), ("data", ctypes.c_void_p * 2)]


class _CXCursor(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_int), ("xdata", ctypes.c_int), ("data", ctypes.c_void_p * 3)]


class _CXSourceLocation(ctypes.Structure):
    _fields_ = [("ptr_data", ctypes.c_void_p * 2), ("int_data", ctypes.c_uint)]


class _CXSourceRange(ctypes.Structure):
    _fields_ = [("ptr_data", ctypes.c_void_p * 2), ("begin_int_data", ctypes.c_uint), ("end_int_data", ctypes.c_uint)]


class _CXToken(ctypes.Structure):
    _fields_ = [("int_data", ctypes.c_uint * 4), ("ptr_data", ctypes.c_void_p)]


_CXTYPE_VOID = 2
_CXTYPE_POINTER = 101
_CXTYPE_CONSTANT_ARRAY = 112
_CXTYPE_INCOMPLETE_ARRAY = 114
_CXTYPE_VARIABLE_ARRAY = 115

_CXCURSOR_UNEXPOSED_EXPR = 100
_CXCURSOR_MEMBER_REF_EXPR = 102
_CXCURSOR_PAREN_EXPR = 111
_CXCURSOR_UNARY_OPERATOR = 112
_CXCURSOR_ARRAY_SUBSCRIPT_EXPR = 113
_CXCURSOR_CSTYLE_CAST_EXPR = 117
_CXCURSOR_UNARY_EXPR = 136
_CXCURSOR_CXX_STATIC_CAST_EXPR = 124
_CXCURSOR_CXX_REINTERPRET_CAST_EXPR = 126
_CXCURSOR_CXX_CONST_CAST_EXPR = 127

_CAST_KINDS = {
    _CXCURSOR_CSTYLE_CAST_EXPR,
    _CXCURSOR_CXX_STATIC_CAST_EXPR,
    _CXCURSOR_CXX_REINTERPRET_CAST_EXPR,
    _CXCURSOR_CXX_CONST_CAST_EXPR,
}


def _load_libclang(dll_path: str):
    lib = ctypes.CDLL(dll_path)
    lib.clang_getCString.argtypes = [_CXString]
    lib.clang_getCString.restype = ctypes.c_char_p
    lib.clang_disposeString.argtypes = [_CXString]
    lib.clang_createIndex.argtypes = [ctypes.c_int, ctypes.c_int]
    lib.clang_createIndex.restype = ctypes.c_void_p
    lib.clang_disposeIndex.argtypes = [ctypes.c_void_p]
    lib.clang_parseTranslationUnit.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_char_p), ctypes.c_int,
        ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
    ]
    lib.clang_parseTranslationUnit.restype = ctypes.c_void_p
    lib.clang_disposeTranslationUnit.argtypes = [ctypes.c_void_p]
    lib.clang_getTranslationUnitCursor.argtypes = [ctypes.c_void_p]
    lib.clang_getTranslationUnitCursor.restype = _CXCursor
    lib.clang_getCursorType.argtypes = [_CXCursor]
    lib.clang_getCursorType.restype = _CXType
    lib.clang_getCanonicalType.argtypes = [_CXType]
    lib.clang_getCanonicalType.restype = _CXType
    lib.clang_Type_getAlignOf.argtypes = [_CXType]
    lib.clang_Type_getAlignOf.restype = ctypes.c_longlong
    lib.clang_Type_getSizeOf.argtypes = [_CXType]
    lib.clang_Type_getSizeOf.restype = ctypes.c_longlong
    lib.clang_Cursor_getOffsetOfField.argtypes = [_CXCursor]
    lib.clang_Cursor_getOffsetOfField.restype = ctypes.c_longlong
    lib.clang_getCursorSpelling.argtypes = [_CXCursor]
    lib.clang_getCursorSpelling.restype = _CXString
    lib.clang_getCursorReferenced.argtypes = [_CXCursor]
    lib.clang_getCursorReferenced.restype = _CXCursor
    lib.clang_getCursorSemanticParent.argtypes = [_CXCursor]
    lib.clang_getCursorSemanticParent.restype = _CXCursor
    lib.clang_getPointeeType.argtypes = [_CXType]
    lib.clang_getPointeeType.restype = _CXType
    lib.clang_getArrayElementType.argtypes = [_CXType]
    lib.clang_getArrayElementType.restype = _CXType
    lib.clang_getCursorLocation.argtypes = [_CXCursor]
    lib.clang_getCursorLocation.restype = _CXSourceLocation
    lib.clang_getExpansionLocation.argtypes = [
        _CXSourceLocation, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
    ]
    lib.clang_getFileName.argtypes = [ctypes.c_void_p]
    lib.clang_getFileName.restype = _CXString
    lib.clang_getNumDiagnostics.argtypes = [ctypes.c_void_p]
    lib.clang_getNumDiagnostics.restype = ctypes.c_uint
    lib.clang_getDiagnostic.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    lib.clang_getDiagnostic.restype = ctypes.c_void_p
    lib.clang_disposeDiagnostic.argtypes = [ctypes.c_void_p]
    lib.clang_getDiagnosticSeverity.argtypes = [ctypes.c_void_p]
    lib.clang_getDiagnosticSeverity.restype = ctypes.c_int
    lib.clang_getDiagnosticSpelling.argtypes = [ctypes.c_void_p]
    lib.clang_getDiagnosticSpelling.restype = _CXString
    lib.clang_getCursorExtent.argtypes = [_CXCursor]
    lib.clang_getCursorExtent.restype = _CXSourceRange
    lib.clang_tokenize.argtypes = [ctypes.c_void_p, _CXSourceRange, ctypes.POINTER(ctypes.POINTER(_CXToken)), ctypes.POINTER(ctypes.c_uint)]
    lib.clang_disposeTokens.argtypes = [ctypes.c_void_p, ctypes.POINTER(_CXToken), ctypes.c_uint]
    lib.clang_getTokenSpelling.argtypes = [ctypes.c_void_p, _CXToken]
    lib.clang_getTokenSpelling.restype = _CXString
    lib.clang_visitChildren.argtypes = [
        _CXCursor, ctypes.CFUNCTYPE(ctypes.c_int, _CXCursor, _CXCursor, ctypes.c_void_p), ctypes.c_void_p,
    ]
    lib.clang_visitChildren.restype = ctypes.c_uint
    return lib


def _cx_str(lib, value: _CXString) -> str:
    try:
        raw = lib.clang_getCString(value)
        return raw.decode("utf-8", "replace") if raw else ""
    finally:
        lib.clang_disposeString(value)


def _pointee_required_align(lib, pointer_type: _CXType) -> int:
    canon = lib.clang_getCanonicalType(pointer_type)
    if canon.kind != _CXTYPE_POINTER:
        return 1
    pointee = lib.clang_getCanonicalType(lib.clang_getPointeeType(canon))
    if pointee.kind == _CXTYPE_VOID:
        return 1
    align = int(lib.clang_Type_getAlignOf(pointee))
    return align if align > 0 else 1


def analyze_packed_escapes_in_process(dll_path: str, source_file: str, compile_args: Sequence[str], root_str: str) -> dict:
    """Parse one translation unit via libclang and detect unaligned packed-member escapes."""
    lib = _load_libclang(dll_path)
    idx = lib.clang_createIndex(0, 0)
    encoded = [arg.encode("utf-8") for arg in compile_args]
    c_args = (ctypes.c_char_p * len(encoded))(*encoded)
    tu = lib.clang_parseTranslationUnit(idx, source_file.encode("utf-8"), c_args, len(encoded), None, 0, 0)
    if not tu:
        lib.clang_disposeIndex(idx)
        return {"error": f"libclang failed to parse translation unit: {source_file}", "issues": []}

    fatal_errors: list[str] = []
    try:
        for diag_i in range(lib.clang_getNumDiagnostics(tu)):
            diag = lib.clang_getDiagnostic(tu, diag_i)
            try:
                # CXDiagnostic_Error = 3, CXDiagnostic_Fatal = 4
                if lib.clang_getDiagnosticSeverity(diag) >= 3:
                    fatal_errors.append(_cx_str(lib, lib.clang_getDiagnosticSpelling(diag)))
            finally:
                lib.clang_disposeDiagnostic(diag)

        root_resolved = Path(root_str).resolve()
        visitor_cb = ctypes.CFUNCTYPE(ctypes.c_int, _CXCursor, _CXCursor, ctypes.c_void_p)
        issues: list[dict] = []
        seen: set[tuple[str, int, int, str]] = set()

        def _children_of(cursor: _CXCursor) -> list[_CXCursor]:
            items: list[_CXCursor] = []

            def _collect(child: _CXCursor, _parent: _CXCursor, _client) -> int:
                items.append(child)
                return 1  # CXChildVisit_Continue

            lib.clang_visitChildren(cursor, visitor_cb(_collect), None)
            return items

        def _location(cursor: _CXCursor) -> tuple[str, int, int]:
            loc = lib.clang_getCursorLocation(cursor)
            f_ptr = ctypes.c_void_p()
            ln, col, off = ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint()
            lib.clang_getExpansionLocation(loc, ctypes.byref(f_ptr), ctypes.byref(ln), ctypes.byref(col), ctypes.byref(off))
            fname = _cx_str(lib, lib.clang_getFileName(f_ptr)) if f_ptr.value else ""
            return fname, int(ln.value), int(col.value)

        def _effective_pointer_align(ancestors: list[_CXCursor], start_type: _CXType) -> int:
            """Walk up immediately enclosing casts/parens/implicit pointer conversions to find final target alignment."""
            effective = start_type
            for anc in reversed(ancestors):
                if anc.kind == _CXCURSOR_PAREN_EXPR:
                    continue
                if anc.kind in _CAST_KINDS or anc.kind == _CXCURSOR_UNEXPOSED_EXPR:
                    anc_type = lib.clang_getCanonicalType(lib.clang_getCursorType(anc))
                    if anc_type.kind == _CXTYPE_POINTER:
                        effective = anc_type
                        continue
                break
            return _pointee_required_align(lib, effective)

        def _is_address_of_unary(node: _CXCursor) -> bool:
            """Distinguish unary '&' from pointer '++'/'--' by checking the leading token."""
            extent = lib.clang_getCursorExtent(node)
            tokens = ctypes.POINTER(_CXToken)()
            num_tokens = ctypes.c_uint(0)
            lib.clang_tokenize(tu, extent, ctypes.byref(tokens), ctypes.byref(num_tokens))
            try:
                if num_tokens.value == 0:
                    return False
                first = _cx_str(lib, lib.clang_getTokenSpelling(tu, tokens[0]))
                return first == "&"
            finally:
                if num_tokens.value > 0:
                    lib.clang_disposeTokens(tu, tokens, num_tokens)

        def _member_chain_alignment(member: _CXCursor) -> tuple[int, int, int, str, str, int] | None:
            """Accumulate outer record alignment, byte offsets, and embedded array strides, stopping at pointer dereferences."""
            chain: list[_CXCursor] = []
            strides: list[int] = []
            cur = member
            while cur.kind == _CXCURSOR_MEMBER_REF_EXPR:
                chain.append(cur)
                kids = _children_of(cur)
                if not kids:
                    break
                base = _unwrap_parens(kids[0])
                if base.kind == _CXCURSOR_UNEXPOSED_EXPR:
                    bk = _children_of(base)
                    if len(bk) == 1:
                        base = _unwrap_parens(bk[0])
                # Stop at any pointer dereference boundary (e.g. f->ref->x): pointee alignment is independent of f's layout
                base_type = lib.clang_getCanonicalType(lib.clang_getCursorType(base))
                if base_type.kind == _CXTYPE_POINTER:
                    break
                if base.kind == _CXCURSOR_MEMBER_REF_EXPR:
                    cur = base
                    continue
                if base.kind == _CXCURSOR_ARRAY_SUBSCRIPT_EXPR:
                    # Step through embedded struct arrays (e.g. f->records[i].x), but NOT pointer indexing (ptr[i].x)
                    next_member = None
                    for sk in _children_of(base):
                        cand = _unwrap_parens(sk)
                        if cand.kind == _CXCURSOR_UNEXPOSED_EXPR:
                            ck = _children_of(cand)
                            if len(ck) == 1:
                                cand = _unwrap_parens(ck[0])
                        if cand.kind == _CXCURSOR_MEMBER_REF_EXPR:
                            cand_type = lib.clang_getCanonicalType(lib.clang_getCursorType(cand))
                            if cand_type.kind in (_CXTYPE_CONSTANT_ARRAY, _CXTYPE_INCOMPLETE_ARRAY, _CXTYPE_VARIABLE_ARRAY):
                                elem_t = lib.clang_getCanonicalType(lib.clang_getArrayElementType(cand_type))
                                elem_sz = max(1, int(lib.clang_Type_getSizeOf(elem_t)))
                                strides.append(elem_sz)
                                next_member = cand
                            break
                    if next_member is not None:
                        cur = next_member
                        continue
                break
            if not chain:
                return None
            # chain[0] is innermost field, chain[-1] is outermost field on the dereferenced base struct
            total_off_bits = 0
            min_record_align: int | None = None
            outermost_rec_name = ""
            for node in chain:
                fdecl = lib.clang_getCursorReferenced(node)
                ob = int(lib.clang_Cursor_getOffsetOfField(fdecl))
                if ob < 0:
                    return None
                total_off_bits += ob
                rdecl = lib.clang_getCursorSemanticParent(fdecl)
                rtype = lib.clang_getCanonicalType(lib.clang_getCursorType(rdecl))
                ralign = int(lib.clang_Type_getAlignOf(rtype))
                if ralign <= 0:
                    return None
                if min_record_align is None or ralign < min_record_align:
                    min_record_align = ralign
                    outermost_rec_name = _cx_str(lib, lib.clang_getCursorSpelling(rdecl)) or "<packed struct>"
            leaf_decl = lib.clang_getCursorReferenced(chain[0])
            leaf_type = lib.clang_getCanonicalType(lib.clang_getCursorType(leaf_decl))
            if leaf_type.kind in (_CXTYPE_CONSTANT_ARRAY, _CXTYPE_INCOMPLETE_ARRAY, _CXTYPE_VARIABLE_ARRAY):
                elem_type = lib.clang_getCanonicalType(lib.clang_getArrayElementType(leaf_type))
                elem_align = int(lib.clang_Type_getAlignOf(elem_type))
            else:
                elem_align = int(lib.clang_Type_getAlignOf(leaf_type))
            field_name = _cx_str(lib, lib.clang_getCursorSpelling(leaf_decl)) or "<member>"
            combined_stride = 0
            for st in strides:
                combined_stride = st if combined_stride == 0 else math.gcd(combined_stride, st)
            return min_record_align or 1, total_off_bits, elem_align, field_name, outermost_rec_name, combined_stride

        def _check_member_escape(member: _CXCursor, escape_node: _CXCursor, ancestors: list[_CXCursor], *, is_array_decay: bool, stride: int = 0) -> None:
            fname, ln, col = _location(escape_node)
            if not fname or ln < 1:
                return
            try:
                if not Path(fname).resolve().is_relative_to(root_resolved):
                    return
            except OSError:
                return

            info = _member_chain_alignment(member)
            if info is None:
                return
            record_align, off_bits, elem_align, field_name, rec_name, chain_stride = info
            if elem_align <= 1:
                return
            eff_stride = stride
            if chain_stride > 0:
                eff_stride = chain_stride if eff_stride == 0 else math.gcd(eff_stride, chain_stride)
            if record_align >= elem_align and (off_bits % (elem_align * 8)) == 0 and (eff_stride == 0 or (eff_stride % elem_align) == 0):
                return

            escape_type = lib.clang_getCanonicalType(lib.clang_getCursorType(escape_node))
            target_align = _effective_pointer_align(ancestors, escape_type)
            if target_align <= 1:
                return

            if off_bits % 8 != 0:
                guaranteed = 1
            else:
                off_bytes = off_bits // 8
                guaranteed = math.gcd(record_align, off_bytes) if off_bytes else record_align
                if eff_stride > 0:
                    guaranteed = math.gcd(guaranteed, eff_stride)
            if guaranteed >= target_align:
                return

            kind_desc = "array decay" if is_array_decay else "address-of"
            key = (fname, ln, col, field_name)
            if key in seen:
                return
            seen.add(key)
            issues.append({
                "file": fname,
                "line": ln,
                "column": col,
                "rule": "packed-member-alignment",
                "severity": "error",
                "message": (
                    f"{kind_desc} of packed member '{field_name}' in '{rec_name}' "
                    f"(guaranteed align {guaranteed} B at offset {off_bits // 8} B, target pointer requires {target_align} B)"
                ),
            })

        def _unwrap_parens(node: _CXCursor) -> _CXCursor:
            cur = node
            while cur.kind == _CXCURSOR_PAREN_EXPR:
                kids = _children_of(cur)
                if len(kids) != 1:
                    break
                cur = kids[0]
            return cur

        def _walk(node: _CXCursor, ancestors: list[_CXCursor]) -> None:
            # Skip unevaluated sizeof/alignof expressions
            if node.kind == _CXCURSOR_UNARY_EXPR:
                return

            # Case 1: UnaryOperator(&) producing pointer to packed member or packed array element
            if node.kind == _CXCURSOR_UNARY_OPERATOR and _is_address_of_unary(node):
                node_type = lib.clang_getCanonicalType(lib.clang_getCursorType(node))
                if node_type.kind == _CXTYPE_POINTER:
                    kids = _children_of(node)
                    if len(kids) == 1:
                        inner = _unwrap_parens(kids[0])
                        if inner.kind == _CXCURSOR_MEMBER_REF_EXPR:
                            _check_member_escape(inner, node, ancestors, is_array_decay=False)
                        elif inner.kind == _CXCURSOR_ARRAY_SUBSCRIPT_EXPR:
                            sub_kids = _children_of(inner)
                            for sk in sub_kids:
                                cand = _unwrap_parens(sk)
                                if cand.kind == _CXCURSOR_UNEXPOSED_EXPR:
                                    ck = _children_of(cand)
                                    if len(ck) == 1:
                                        cand = _unwrap_parens(ck[0])
                                if cand.kind == _CXCURSOR_MEMBER_REF_EXPR:
                                    ft = lib.clang_getCanonicalType(lib.clang_getCursorType(cand))
                                    if ft.kind in (_CXTYPE_CONSTANT_ARRAY, _CXTYPE_INCOMPLETE_ARRAY, _CXTYPE_VARIABLE_ARRAY):
                                        et = lib.clang_getCanonicalType(lib.clang_getArrayElementType(ft))
                                        es = max(1, int(lib.clang_Type_getSizeOf(et)))
                                        _check_member_escape(cand, node, ancestors, is_array_decay=False, stride=es)
                                    break

            # Case 2: Implicit ArrayToPointerDecay (UnexposedExpr of Pointer type directly wrapping MemberRefExpr of Array type)
            if node.kind == _CXCURSOR_UNEXPOSED_EXPR:
                node_type = lib.clang_getCanonicalType(lib.clang_getCursorType(node))
                if node_type.kind == _CXTYPE_POINTER:
                    # Skip if directly used as base of ArraySubscriptExpr (e.g. f->arr[0] value read)
                    if not (ancestors and ancestors[-1].kind == _CXCURSOR_ARRAY_SUBSCRIPT_EXPR):
                        kids = _children_of(node)
                        if len(kids) == 1:
                            inner = _unwrap_parens(kids[0])
                            if inner.kind == _CXCURSOR_MEMBER_REF_EXPR:
                                inner_t = lib.clang_getCanonicalType(lib.clang_getCursorType(inner))
                                if inner_t.kind in (_CXTYPE_CONSTANT_ARRAY, _CXTYPE_INCOMPLETE_ARRAY, _CXTYPE_VARIABLE_ARRAY):
                                    _check_member_escape(inner, node, ancestors, is_array_decay=True)

            ancestors.append(node)
            for child in _children_of(node):
                _walk(child, ancestors)
            ancestors.pop()

        root_cursor = lib.clang_getTranslationUnitCursor(tu)
        for top in _children_of(root_cursor):
            fname, _, _ = _location(top)
            if fname:
                try:
                    if not Path(fname).resolve().is_relative_to(root_resolved):
                        continue
                except OSError:
                    continue
            _walk(top, [])
        return {"error": fatal_errors[0] if fatal_errors else None, "issues": issues}
    finally:
        lib.clang_disposeTranslationUnit(tu)
        lib.clang_disposeIndex(idx)


def _prepare_libclang_args(
    file: Path,
    root: Path,
    compdb: Path | None,
    toolchain: Toolchain,
    config: dict,
    driver_cache: dict,
) -> list[str]:
    is_cpp = file.suffix.lower() != ".c"
    if compdb is None:
        key = ("private", is_cpp, ())
        if key not in driver_cache:
            driver_cache[key] = private_driver_arguments(toolchain, is_cpp, root, [])
        driver_args, _ = driver_cache[key]
        return ["-std=c++17" if is_cpp else "-std=c11", f"-I{root}", *driver_args, *config.get("extra_args", [])]
    entry = find_compdb_entry(compdb, file)
    if entry is None:
        raise ValueError(f"no compilation database entry: {file}")
    entry_dir = Path(entry["directory"])
    driver_args, _ = resolve_entry_driver_arguments(entry, toolchain, is_cpp, entry_dir, cache=driver_cache)
    raw = entry.get("arguments") or split_compiler_command(entry["command"])
    expanded = expand_response_arguments(raw, entry_dir)
    sanitized = sanitize_dependency_arguments(expanded[1:])
    # Strip trailing source file path from sanitized flags; libclang receives it as source_file
    resolved_src = file.resolve()
    cleaned: list[str] = []
    for arg in sanitized:
        if not arg.startswith("-"):
            try:
                cand = Path(arg)
                cand = (entry_dir / cand).resolve() if not cand.is_absolute() else cand.resolve()
                if cand == resolved_src:
                    continue
            except OSError:
                pass
        cleaned.append(arg)
    return [*driver_args, *cleaned, *config.get("extra_args", [])]


def run_packed_escape_check(
    files: Sequence[Path],
    root: Path,
    toolchain: Toolchain,
    config: dict,
    timeout_s: float,
    logs: Path,
    compdb: Path | None,
    suppressions: Sequence[dict] = (),
    severity_overrides: Sequence[dict] = (),
    exclude_directories: Sequence[str] = (),
    jobs: int = 1,
    driver_cache: dict | None = None,
    force_required: bool = False,
) -> CheckResult:
    """Run isolated libclang AST packed-member alignment escape analysis on selected C/C++ TUs."""
    section = config.get("compiler_diagnostics") or {}
    mode = "required" if force_required else section.get("mode", "auto")
    packed_enabled = True if force_required else bool(section.get("packed_escape", True))
    required = force_required or mode == "required"
    if mode == "off" or not packed_enabled:
        return CheckResult("packed-alignment", "correctness", SKIP, required=False, reason="disabled by configuration")

    selected = [file for file in files if file.suffix.lower() in SOURCE_SUFFIXES]
    if compdb is not None:
        try:
            sources = compdb_sources(compdb)
        except ValueError as error:
            return unavailable("packed-alignment", "correctness", required, str(error))
        selected = [file for file in selected if file.resolve() in sources]
    elif not config.get("static", {}).get("allow_without_compdb", False):
        return CheckResult("packed-alignment", "correctness", ERROR if required else SKIP, required=required, reason="compilation database not found")

    if not selected:
        return CheckResult("packed-alignment", "correctness", ERROR if required else SKIP, required=required, reason="no C/C++ translation units selected")

    try:
        dll = toolchain.find_libclang()
    except ToolUnavailable as error:
        return unavailable("packed-alignment", "correctness", required, str(error))
    if dll is None:
        return unavailable("packed-alignment", "correctness", required, f"private libclang library missing under {toolchain.root}")

    result = CheckResult("packed-alignment", "correctness", PASS, required=required, tool=str(dll))
    cache = {} if driver_cache is None else driver_cache
    static_cfg = config.get("static") or {}
    scripts_dir = str((toolchain.skill_dir / "scripts").resolve())
    helper_code = (
        "import json, sys;"
        f"sys.path.insert(0, {json.dumps(scripts_dir)});"
        "from cverify.compiler import analyze_packed_escapes_in_process;"
        "payload = json.loads(sys.stdin.read());"
        "print(json.dumps(analyze_packed_escapes_in_process(payload['dll'], payload['file'], payload['args'], payload['root'])))"
    )

    prepared: list[tuple[int, Path, list[str], Path, str]] = []
    for index, file in enumerate(selected):
        try:
            c_args = _prepare_libclang_args(file, root, compdb, toolchain, static_cfg, cache)
        except (ToolUnavailable, ValueError) as error:
            result.status = ERROR
            result.reason = str(error)
            return result
        cwd = Path(find_compdb_entry(compdb, file)["directory"]) if compdb is not None else root
        payload = json.dumps({"dll": str(dll), "file": str(file), "args": c_args, "root": str(root)})
        prepared.append((index, file, [sys.executable, "-I", "-c", helper_code], cwd, payload))

    environment = toolchain.environment()

    def _run_one(item):
        index, file, argv, cwd, payload = item
        import subprocess, time as _time
        started = _time.monotonic()
        try:
            proc = subprocess.run(
                argv, input=payload, cwd=str(cwd), env=environment,
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout_s,
            )
            from .execution import ProcessResult
            log_file = logs / f"packed-alignment-{index}.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)
            log_file.write_text(proc.stdout + "\n" + proc.stderr, encoding="utf-8")
            return index, file, ProcessResult(argv, proc.returncode, proc.stdout, proc.stderr, _time.monotonic() - started, str(log_file))
        except subprocess.TimeoutExpired:
            from .execution import ProcessResult
            return index, file, ProcessResult(argv, None, "", "", timeout_s, timed_out=True)
        except OSError as err:
            from .execution import ProcessResult
            return index, file, ProcessResult(argv, None, "", "", _time.monotonic() - started, start_error=str(err))

    if jobs > 1 and len(prepared) > 1:
        with ThreadPoolExecutor(max_workers=min(jobs, len(prepared))) as pool:
            completed = list(pool.map(_run_one, prepared))
    else:
        completed = [_run_one(item) for item in prepared]

    exclude_dirs = effective_exclude_dirs(exclude_directories, files, root)
    selected_rel = {relative(file, root).replace("\\", "/") for file in files}
    line_cache: dict[str, list[str] | None] = {}
    for _, file, proc in completed:
        result.metrics.setdefault("runs", []).append(_run_logs(proc, root))
        result.duration_s += proc.duration_s
        result.files.append(relative(file, root))
        if proc.timed_out or proc.start_error or proc.exit_code != 0:
            result.status = ERROR
            result.reason = proc.start_error or (f"timeout after {timeout_s}s" if proc.timed_out else proc.stderr.strip() or f"libclang worker exited {proc.exit_code}")
            continue
        try:
            data = json.loads(proc.stdout)
        except ValueError as error:
            result.status = ERROR
            result.reason = f"cannot parse libclang output: {error}"
            continue
        if data.get("error"):
            result.status = ERROR
            result.reason = f"compilation context is incomplete: {data['error']}"
            result.issues.append(Issue(file=relative(file, root), rule="clang-diagnostic-error", severity="error", message=data["error"], dimension="environment"))
            continue
        for raw_issue in data.get("issues", []):
            issue = Issue(
                file=relative(raw_issue["file"], root),
                line=raw_issue["line"],
                column=raw_issue["column"],
                severity=raw_issue["severity"],
                message=raw_issue["message"],
                rule=raw_issue["rule"],
                dimension="correctness",
            )
            if not is_context_error(issue) and is_excluded_header_issue(issue, root, exclude_dirs, selected_rel):
                continue
            append_issue(result, issue, suppressions, root=root, line_cache=line_cache, severity_overrides=severity_overrides)

    if result.status == PASS and any(issue.severity == "error" for issue in result.issues):
        result.status = FAIL
    result.command = [str(dll), "<libclang packed-escape AST>"]
    return result


def run_strict_clang_syntax(
    files: Sequence[Path],
    root: Path,
    toolchain: Toolchain,
    config: dict,
    timeout_s: float,
    logs: Path,
    compdb: Path | None,
    suppressions: Sequence[dict] = (),
    severity_overrides: Sequence[dict] = (),
    exclude_directories: Sequence[str] = (),
    jobs: int = 1,
    driver_cache: dict | None = None,
) -> CheckResult:
    """Standalone private clang -fsyntax-only pass used when --skip-clang-tidy is combined with --strict-clang."""
    selected = [file for file in files if file.suffix.lower() in SOURCE_SUFFIXES]
    if compdb is not None:
        sources = compdb_sources(compdb)
        selected = [file for file in selected if file.resolve() in sources]
    if not selected:
        return CheckResult("clang-syntax", "correctness", ERROR, required=True, reason="no C/C++ translation units selected")

    try:
        clang_c = toolchain.require("clang")
        clang_cpp = toolchain.require("clang++")
    except ToolUnavailable as error:
        return unavailable("clang-syntax", "correctness", True, str(error))

    result = CheckResult("clang-syntax", "correctness", PASS, required=True, tool=str(clang_c))
    warn_flags = strict_clang_extra_args(config, force=True)
    cache = {} if driver_cache is None else driver_cache
    static_cfg = config.get("static") or {}
    prepared = []
    for index, file in enumerate(selected):
        is_cpp = file.suffix.lower() != ".c"
        try:
            c_args = _prepare_libclang_args(file, root, compdb, toolchain, static_cfg, cache)
        except (ToolUnavailable, ValueError) as error:
            result.status = ERROR
            result.reason = str(error)
            return result
        cwd = Path(find_compdb_entry(compdb, file)["directory"]) if compdb is not None else root
        argv = [
            clang_cpp if is_cpp else clang_c,
            "-fsyntax-only", "-fdiagnostics-show-option", "-fno-color-diagnostics",
            *c_args, *warn_flags, "-Werror", str(file),
        ]
        prepared.append((index, file, argv, cwd))

    env = toolchain.environment()

    def _run_one(item):
        index, file, argv, cwd = item
        return index, file, run_process(argv, cwd=cwd, timeout_s=timeout_s, log_path=logs / f"clang-syntax-{index}.log", extra_env=env)

    if jobs > 1 and len(prepared) > 1:
        with ThreadPoolExecutor(max_workers=min(jobs, len(prepared))) as pool:
            completed = list(pool.map(_run_one, prepared))
    else:
        completed = [_run_one(item) for item in prepared]

    exclude_dirs = effective_exclude_dirs(exclude_directories, files, root)
    selected_rel = {relative(file, root).replace("\\", "/") for file in files}
    line_cache: dict[str, list[str] | None] = {}
    merged_overrides = [*default_compiler_severity_overrides(config), *severity_overrides]
    for _, file, proc in completed:
        result.metrics.setdefault("runs", []).append(_run_logs(proc, root))
        result.duration_s += proc.duration_s
        result.files.append(relative(file, root))
        record_tidy_output(
            result, proc, root, suppressions, timeout_s,
            exclude_dirs=exclude_dirs, selected_rel=selected_rel, line_cache=line_cache,
            severity_overrides=merged_overrides,
        )
    if result.status == PASS and any(issue.severity == "error" for issue in result.issues):
        result.status = FAIL
    result.command = [str(clang_c), "-fsyntax-only", "<selected translation units>"]
    return result

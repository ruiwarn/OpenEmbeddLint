"""Policy-tampering guard for config files and newly added inline suppressions."""

from __future__ import annotations

import difflib
import json
import os
import re
from pathlib import Path
from typing import Sequence

from .compilation import HEADER_SUFFIXES, SOURCE_SUFFIXES
from .execution import ERROR, FAIL, PASS, CheckResult, Issue
from .incremental.snapshots import POLICY_FILES, file_digest


SOURCE_AND_HEADER_SUFFIXES = SOURCE_SUFFIXES | HEADER_SUFFIXES
_INLINE_SUPPRESSION_RE = re.compile(
    r"(?:"
    r"\bNOLINT(?:NEXTLINE|BEGIN|END)?(?:\s*\([^)]*\))?"
    r"|\bcppcheck-suppress\b(?:\s+\[[^\]]+\]|\s+[A-Za-z0-9_.*-]+)?"
    r"|#\s*pragma\s+(?:GCC|clang)\s+diagnostic\s+ignored\b[^\n]*"
    r"|_Pragma\s*\(\s*\"(?:GCC|clang)\s+diagnostic\s+ignored\b(?:\\.|[^\"\\])*\"\s*\)"
    r")"
)
_PRAGMA_LINE_RE = re.compile(r"^\s*#\s*pragma\b")
_MODE_RANK = {"off": 0, "report": 1, "fail": 2}


def parse_json_strict(text: str, source_label: str = "JSON") -> object:
    """Parse JSON rejecting duplicate keys and non-finite numbers."""

    def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        obj: dict[str, object] = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"duplicate JSON key {key!r} in {source_label}")
            obj[key] = value
        return obj

    def _no_non_finite(token: str) -> object:
        raise ValueError(f"non-finite JSON constant {token!r} in {source_label}")

    return json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_non_finite)


def _normalize_rel_path(raw: str) -> str:
    norm = raw.replace("\\", "/")
    return re.sub(r"^(?:\./)+", "", norm)


def _canonical_policy_content(path: Path) -> tuple[str, str | None]:
    if path.is_symlink():
        return "symlink:" + os.readlink(path), f"protected policy file must not be a symlink: {path.name}"
    if not path.is_file():
        return "", None
    raw = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    if path.suffix.lower() == ".json" or path.name == ".c-verify.json":
        try:
            parsed = parse_json_strict(raw, path.name)
        except ValueError as error:
            return raw, str(error)
        return json.dumps(parsed, sort_keys=True, ensure_ascii=False), None
    return raw, None


def _collect_policy_paths(tree: Path, extra_names: Sequence[str] = ()) -> dict[str, Path]:
    protected_names = set(POLICY_FILES) | {Path(name).name for name in extra_names if "/" not in name and "\\" not in name}
    protected_rel = {_normalize_rel_path(name) for name in extra_names if "/" in name or "\\" in name}
    found: dict[str, Path] = {}
    if not tree.is_dir():
        return found
    for path in tree.rglob("*"):
        if not (path.is_file() or path.is_symlink()):
            continue
        rel = path.relative_to(tree).as_posix()
        if rel.startswith(".git/"):
            continue
        if path.name in protected_names or rel in protected_rel:
            found[rel] = path
    return found


def _baseline_project_json(before: Path) -> tuple[dict, str | None]:
    candidate = before / ".c-verify.json"
    if candidate.is_symlink():
        return {}, "baseline .c-verify.json is a symlink and cannot be trusted"
    if not candidate.is_file():
        return {}, None
    try:
        parsed = parse_json_strict(candidate.read_text(encoding="utf-8"), "baseline .c-verify.json")
    except (OSError, ValueError) as error:
        return {}, f"cannot parse baseline .c-verify.json: {error}"
    return (parsed if isinstance(parsed, dict) else {}), None


def _baseline_policy_guard_config(before: Path, explicit_rel: str | None = None) -> tuple[dict, str | None]:
    parsed, err = _baseline_project_json(before)
    if err:
        return {}, err
    merged: dict = dict(parsed["policy_guard"]) if isinstance(parsed.get("policy_guard"), dict) else {}
    if explicit_rel:
        exp_path = before / explicit_rel
        if exp_path.is_symlink():
            return merged, f"baseline {explicit_rel} is a symlink and cannot be trusted"
        if exp_path.is_file():
            try:
                exp_parsed = parse_json_strict(exp_path.read_text(encoding="utf-8"), f"baseline {explicit_rel}")
            except (OSError, ValueError) as error:
                return merged, f"cannot parse baseline {explicit_rel}: {error}"
            if isinstance(exp_parsed, dict) and isinstance(exp_parsed.get("policy_guard"), dict):
                base_mode = merged.get("mode", "report")
                exp_mode = exp_parsed["policy_guard"].get("mode", "report")
                if _MODE_RANK.get(exp_mode, 1) >= _MODE_RANK.get(base_mode, 1):
                    merged["mode"] = exp_mode
                merged["protected_files"] = list(dict.fromkeys([
                    *(merged.get("protected_files") or ()),
                    *(exp_parsed["policy_guard"].get("protected_files") or ()),
                ]))
                if "check_inline_suppressions" in exp_parsed["policy_guard"]:
                    merged["check_inline_suppressions"] = bool(merged.get("check_inline_suppressions", True)) or bool(exp_parsed["policy_guard"]["check_inline_suppressions"])
    return merged, None


def _extract_repo_local_policy_paths(before: Path, after: Path, current_config: dict, explicit_config: str | None = None) -> list[str]:
    """Automatically protect repo-local explicit --config and format.config files."""
    extras: list[str] = []
    if explicit_config:
        try:
            exp = Path(explicit_config).resolve()
            for base in (after.resolve(), before.resolve()):
                if exp.is_relative_to(base):
                    extras.append(exp.relative_to(base).as_posix())
                    break
        except OSError:
            pass
    base_doc, _ = _baseline_project_json(before)
    for cfg in (base_doc, current_config):
        fmt_cfg = cfg.get("format") if isinstance(cfg, dict) else None
        if isinstance(fmt_cfg, dict) and isinstance(fmt_cfg.get("config"), str) and fmt_cfg["config"].strip():
            raw = fmt_cfg["config"].strip()
            p = Path(raw)
            if not p.is_absolute():
                extras.append(_normalize_rel_path(raw))
            else:
                try:
                    rp = p.resolve()
                    for base in (after.resolve(), before.resolve()):
                        if rp.is_relative_to(base):
                            extras.append(rp.relative_to(base).as_posix())
                            break
                except OSError:
                    pass
    return list(dict.fromkeys(extras))


def _explicit_config_rel(before: Path, after: Path, explicit_config: str | None) -> str | None:
    if not explicit_config:
        return None
    try:
        exp = Path(explicit_config).resolve()
        for base in (after.resolve(), before.resolve()):
            if exp.is_relative_to(base):
                return exp.relative_to(base).as_posix()
    except OSError:
        pass
    return None


def effective_policy_mode(
    before: Path,
    current_config: dict,
    *,
    cli_fail: bool = False,
    cli_allow: bool = False,
    explicit_rel: str | None = None,
) -> tuple[str, list[str], bool, str | None]:
    """Resolve effective mode so candidate config can strengthen but never weaken baseline protection."""
    if cli_allow:
        return "off", [], False, None
    base_cfg, base_err = _baseline_policy_guard_config(before, explicit_rel)
    curr_cfg = current_config.get("policy_guard") or {}
    base_mode = base_cfg.get("mode", "report")
    curr_mode = curr_cfg.get("mode", "report")
    if base_mode not in _MODE_RANK:
        base_mode = "report"
    if curr_mode not in _MODE_RANK:
        curr_mode = "report"
    mode = "fail" if cli_fail else (base_mode if _MODE_RANK[base_mode] >= _MODE_RANK[curr_mode] else curr_mode)
    protected = list(dict.fromkeys([*(base_cfg.get("protected_files") or ()), *(curr_cfg.get("protected_files") or ())]))
    check_inline = bool(base_cfg.get("check_inline_suppressions", True)) or bool(curr_cfg.get("check_inline_suppressions", True))
    return mode, protected, check_inline, base_err


def _strip_non_pragma_strings(line: str) -> str:
    """Mask string literals outside real #pragma directives and _Pragma(...) arguments."""
    if _PRAGMA_LINE_RE.match(line):
        return line
    out: list[str] = []
    idx = 0
    in_str: str | None = None
    while idx < len(line):
        ch = line[idx]
        if in_str is not None:
            if ch == "\\" and idx + 1 < len(line):
                out.append("  ")
                idx += 2
                continue
            if ch == in_str:
                in_str = None
            out.append(" ")
            idx += 1
            continue
        if line[idx:idx + 2] == "//":
            out.append(line[idx:])
            break
        if line[idx:idx + 2] == "/*":
            end = line.find("*/", idx + 2)
            if end == -1:
                out.append(line[idx:])
                break
            out.append(line[idx:end + 2])
            idx = end + 2
            continue
        # Preserve _Pragma("...") string argument intact so _Pragma diagnostic ignores are caught
        if line[idx:idx + 7] == "_Pragma":
            m = re.match(r'_Pragma\s*\(\s*"(?:\\.|[^"\\])*"\s*\)', line[idx:])
            if m:
                out.append(m.group(0))
                idx += len(m.group(0))
                continue
        if ch in ('"', "'"):
            in_str = ch
            out.append(" ")
            idx += 1
            continue
        out.append(ch)
        idx += 1
    return "".join(out)


def _join_logical_lines(lines: Sequence[str]) -> list[tuple[int, str]]:
    """Join backslash-continued lines while preserving the starting 1-based line number."""
    joined: list[tuple[int, str]] = []
    idx = 0
    while idx < len(lines):
        start_no = idx + 1
        buf = lines[idx]
        while buf.rstrip().endswith("\\") and idx + 1 < len(lines):
            buf = buf.rstrip()[:-1] + " " + lines[idx + 1].lstrip()
            idx += 1
        joined.append((start_no, buf))
        idx += 1
    return joined


def _strip_comments_for_code_key(text: str) -> str:
    """Return normalized code portion of a logical line (excluding comments and #pragma directives)."""
    if _PRAGMA_LINE_RE.match(text):
        return ""
    no_block = re.sub(r"/\*.*?\*/", " ", text)
    no_line = re.sub(r"//.*$", "", no_block)
    no_pragma = re.sub(r'_Pragma\s*\(\s*"(?:\\.|[^"\\])*"\s*\)', "", no_line)
    return re.sub(r"\s+", " ", no_pragma).strip()


def _extract_logical_suppression_keys(logical_lines: Sequence[tuple[int, str]]) -> dict[int, list[tuple[str, str]]]:
    """Map logical line index -> list of (token, effective_target_code_key)."""
    hits: dict[int, list[tuple[str, str]]] = {}
    code_keys = [_strip_comments_for_code_key(text) for _, text in logical_lines]
    for idx, (_line_no, logical) in enumerate(logical_lines):
        sanitized = _strip_non_pragma_strings(logical)
        matches = [m.group(0).strip() for m in _INLINE_SUPPRESSION_RE.finditer(sanitized)]
        if not matches:
            continue
        entries: list[tuple[str, str]] = []
        for tok in matches:
            next_code = ""
            for nxt in range(idx + 1, len(code_keys)):
                if code_keys[nxt]:
                    next_code = code_keys[nxt]
                    break
            if "NEXTLINE" in tok or not code_keys[idx]:
                target_key = next_code
            else:
                target_key = code_keys[idx]
            entries.append((tok, target_key))
        hits[idx] = entries
    return hits


def _added_inline_suppressions(before_path: Path, after_path: Path) -> list[tuple[int, str]]:
    if not after_path.is_file() or after_path.is_symlink():
        return []
    after_raw = after_path.read_text(encoding="utf-8", errors="replace").splitlines()
    after_logical = _join_logical_lines(after_raw)
    after_hits = _extract_logical_suppression_keys(after_logical)
    if not after_hits:
        return []
    if not before_path.is_file() or before_path.is_symlink():
        return [(after_logical[idx][0], tok) for idx in sorted(after_hits) for tok, _ in after_hits[idx]]
    before_raw = before_path.read_text(encoding="utf-8", errors="replace").splitlines()
    if before_raw == after_raw:
        return []
    before_logical = _join_logical_lines(before_raw)
    before_hits = _extract_logical_suppression_keys(before_logical)
    before_texts = [text for _, text in before_logical]
    after_texts = [text for _, text in after_logical]
    matcher = difflib.SequenceMatcher(None, before_texts, after_texts, autojunk=False)
    added: list[tuple[int, str]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        # Cancel only when BOTH the suppression token AND its effective target code match within the same hunk!
        old_hunk_keys: list[tuple[str, str]] = []
        for old_idx in range(i1, i2):
            old_hunk_keys.extend(before_hits.get(old_idx, ()))
        for new_idx in range(j1, j2):
            for key in after_hits.get(new_idx, ()):
                if key in old_hunk_keys:
                    old_hunk_keys.remove(key)
                else:
                    added.append((after_logical[new_idx][0], key[0]))
    return added


def evaluate_policy_guard(
    before: Path,
    after: Path,
    changed_sources: Sequence[str],
    renames: dict[str, str],
    current_config: dict,
    *,
    cli_fail: bool = False,
    cli_allow: bool = False,
    explicit_config: str | None = None,
) -> CheckResult:
    """Compare raw baseline/current policy files and inline suppressions before policy synchronization."""
    explicit_rel = _explicit_config_rel(before, after, explicit_config)
    mode, extra_protected, check_inline, base_err = effective_policy_mode(
        before, current_config, cli_fail=cli_fail, cli_allow=cli_allow, explicit_rel=explicit_rel,
    )
    if mode == "off":
        return CheckResult(
            "policy-guard", "project_rules", PASS, required=False,
            reason="policy changes explicitly allowed" if cli_allow else "disabled",
            metrics={"mode": "off", "gate_mode": "current", "explicitly_allowed": cli_allow},
        )

    auto_protected = _extract_repo_local_policy_paths(before, after, current_config, explicit_config)
    all_protected = list(dict.fromkeys([*extra_protected, *auto_protected]))

    severity = "error" if mode == "fail" else "warning"
    issues: list[Issue] = []
    errors: list[str] = []
    if base_err and mode == "fail":
        errors.append(base_err)

    before_policies = _collect_policy_paths(before, all_protected)
    after_policies = _collect_policy_paths(after, all_protected)
    for rel in sorted(set(before_policies) | set(after_policies)):
        b_path = before_policies.get(rel)
        a_path = after_policies.get(rel)
        if b_path is None and a_path is not None:
            _, parse_err = _canonical_policy_content(a_path)
            if parse_err:
                errors.append(parse_err)
            issues.append(Issue(
                file=rel, line=1, rule="policy-file-modified", severity=severity, dimension="project_rules",
                message=f"protected policy file added: {rel}",
            ))
        elif b_path is not None and a_path is None:
            issues.append(Issue(
                file=rel, line=1, rule="policy-file-modified", severity=severity, dimension="project_rules",
                message=f"protected policy file deleted: {rel}",
            ))
        elif b_path is not None and a_path is not None:
            b_canon, b_err = _canonical_policy_content(b_path)
            a_canon, a_err = _canonical_policy_content(a_path)
            if a_err:
                errors.append(a_err)
            elif b_err and mode == "fail":
                errors.append(b_err)
            if b_canon != a_canon or (b_path.is_symlink() != a_path.is_symlink()) or (
                b_path.is_symlink() and file_digest(b_path) != file_digest(a_path)
            ):
                issues.append(Issue(
                    file=rel, line=1, rule="policy-file-modified", severity=severity, dimension="project_rules",
                    message=f"protected policy file modified: {rel}",
                ))

    if check_inline:
        for rel in sorted(set(changed_sources)):
            if Path(rel).suffix.lower() not in SOURCE_AND_HEADER_SUFFIXES:
                continue
            old_rel = renames.get(rel, rel)
            for line_no, token in _added_inline_suppressions(before / old_rel, after / rel):
                issues.append(Issue(
                    file=rel, line=line_no, rule="policy-inline-suppression", severity=severity, dimension="project_rules",
                    message=f"new inline suppression directive added: {token}",
                ))

    if errors:
        return CheckResult(
            "policy-guard", "project_rules", ERROR, required=True,
            reason="; ".join(errors), issues=issues,
            metrics={"mode": mode, "gate_mode": "current"},
        )
    status = FAIL if (mode == "fail" and issues) else PASS
    return CheckResult(
        "policy-guard", "project_rules", status, required=(mode == "fail"),
        issues=issues,
        reason="protected policy or inline suppression changed without approval" if status == FAIL else None,
        metrics={"mode": mode, "gate_mode": "current", "checked_policy_files": sorted(set(before_policies) | set(after_policies))},
    )

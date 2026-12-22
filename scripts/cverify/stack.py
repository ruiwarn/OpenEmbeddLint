"""Static stack-usage analysis for GCC/Clang -fstack-usage (.su) and optional call graphs."""

from __future__ import annotations

import glob
import json
import re
from pathlib import Path
from typing import Sequence

from .checks import append_issue, relative
from .execution import ERROR, FAIL, PASS, SKIP, CheckResult, Issue
from .policy import parse_json_strict


_VCG_FIELD_RE = re.compile(r'(\w+)\s*:\s*"((?:[^"\\]|\\.)*)"')
_VCG_BYTES_RE = re.compile(r"(\d+)\s+bytes\s*\(([^)]+)\)")


def parse_su_line(line: str, root: Path) -> dict | None:
    """Parse one GCC/Clang .su line from right to left to preserve Windows drives and C++ colons."""
    stripped = line.strip()
    if not stripped:
        return None
    parts = stripped.rsplit("\t", 2)
    if len(parts) != 3:
        raise ValueError(f"malformed .su row (expected 3 tab-separated fields): {stripped}")
    location_and_func, raw_bytes, qualifier = parts[0].strip(), parts[1].strip(), parts[2].strip()
    try:
        frame_bytes = int(raw_bytes)
    except ValueError as error:
        raise ValueError(f"invalid stack byte count {raw_bytes!r}: {stripped}") from error
    if frame_bytes < 0:
        raise ValueError(f"negative stack byte count {frame_bytes}: {stripped}")

    # Split `<file>:<line>[:<col>]:<func>` carefully around Windows drive letters like `C:/...`
    match = re.match(r"^(?P<file>(?:[A-Za-z]:)?[^:]+):(?P<line>\d+)(?::(?P<col>\d+))?:(?P<func>.+)$", location_and_func)
    if match:
        file_rel = relative(match.group("file"), root)
        line_no = int(match.group("line"))
        col_no = int(match.group("col")) if match.group("col") else None
        func_name = match.group("func").strip()
    else:
        # Fallback for Clang lines without line/col: `<file>:<func>`
        fallback = re.match(r"^(?P<file>(?:[A-Za-z]:)?[^:]+):(?P<func>.+)$", location_and_func)
        if not fallback:
            raise ValueError(f"cannot parse .su location/function: {location_and_func}")
        file_rel = relative(fallback.group("file"), root)
        line_no = None
        col_no = None
        func_name = fallback.group("func").strip()

    qual_tokens = {tok.strip().lower() for tok in qualifier.split(",") if tok.strip()}
    known_qualifiers = {"static", "dynamic", "bounded"}
    if not qual_tokens or not qual_tokens.issubset(known_qualifiers) or ("static" in qual_tokens and "dynamic" in qual_tokens):
        raise ValueError(f"unknown or invalid .su qualifier {qualifier!r}: {stripped}")
    is_dynamic = "dynamic" in qual_tokens
    is_bounded = "bounded" in qual_tokens
    return {
        "file": file_rel,
        "line": line_no,
        "column": col_no,
        "function": func_name,
        "bytes": frame_bytes,
        "qualifier": qualifier,
        "dynamic_unbounded": is_dynamic and not is_bounded,
        "dynamic_bounded": is_dynamic and is_bounded,
    }


def _check_vcg_balanced_braces(text: str, path: Path) -> None:
    """Validate balanced braces outside quoted strings so truncated VCG files are never silently accepted."""
    depth = 0
    in_str = False
    idx = 0
    saw_brace = False
    while idx < len(text):
        ch = text[idx]
        if in_str:
            if ch == "\\" and idx + 1 < len(text):
                idx += 2
                continue
            if ch == '"':
                in_str = False
            idx += 1
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
            saw_brace = True
        elif ch == "}":
            depth -= 1
            if depth < 0:
                raise ValueError(f"malformed VCG callgraph (unexpected '}}'): {path}")
        idx += 1
    if in_str or depth != 0 or not saw_brace:
        raise ValueError(f"malformed or truncated VCG callgraph (unbalanced braces/quotes): {path}")


def _extract_vcg_blocks(text: str, keyword: str) -> list[str]:
    """Extract all `<keyword>: { ... }` blocks at brace level, rejecting malformed bodies."""
    blocks: list[str] = []
    pattern = re.compile(rf"\b{keyword}\s*:\s*\{{")
    for match in pattern.finditer(text):
        start = match.end()
        depth = 1
        in_str = False
        idx = start
        while idx < len(text) and depth > 0:
            ch = text[idx]
            if in_str:
                if ch == "\\" and idx + 1 < len(text):
                    idx += 2
                    continue
                if ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        blocks.append(text[start:idx])
                        break
            idx += 1
        if depth != 0:
            raise ValueError(f"truncated VCG {keyword} block")
    return blocks


def _parse_callgraph(path: Path, fmt: str) -> tuple[dict[str, list[str]], dict[str, int], set[str], set[str], set[str]]:
    """Return (edges, optional_node_bytes, indirect_callers, dynamic_nodes, known_nodes)."""
    text = path.read_text(encoding="utf-8", errors="replace")
    edges: dict[str, list[str]] = {}
    node_bytes: dict[str, int] = {}
    indirect_callers: set[str] = set()
    dynamic_nodes: set[str] = set()
    known_nodes: set[str] = set()
    if fmt == "json":
        doc = parse_json_strict(text, str(path))
        raw_edges = doc.get("edges") if isinstance(doc, dict) else None
        if not isinstance(raw_edges, dict):
            raise ValueError("JSON callgraph must be an object with an 'edges' map")
        for caller, callees in raw_edges.items():
            if not isinstance(callees, list):
                raise ValueError(f"callgraph edges for {caller!r} must be a list")
            c_str = str(caller)
            known_nodes.add(c_str)
            edges[c_str] = [str(c) for c in callees]
            known_nodes.update(edges[c_str])
        for field_name, target_set in (("indirect_callers", indirect_callers), ("dynamic_nodes", dynamic_nodes)):
            if field_name not in doc:
                continue
            raw_list = doc[field_name]
            if not isinstance(raw_list, list) or not all(isinstance(item, str) for item in raw_list):
                raise ValueError(f"callgraph '{field_name}' must be a list of strings")
            for caller in raw_list:
                target_set.add(caller)
                known_nodes.add(caller)
        return edges, node_bytes, indirect_callers, dynamic_nodes, known_nodes

    if fmt == "vcg":
        _check_vcg_balanced_braces(text, path)
        if not re.search(r"\bgraph\s*:\s*\{", text):
            raise ValueError(f"VCG callgraph missing top-level graph block: {path}")
        titles_to_name: dict[str, str] = {}
        for body in _extract_vcg_blocks(text, "node"):
            fields = dict(_VCG_FIELD_RE.findall(body))
            title = fields.get("title", "")
            if not title:
                raise ValueError(f"VCG node missing title: {path}")
            label = fields.get("label", "").replace("\\n", "\n")
            first_line = label.splitlines()[0].strip() if label else title
            name = first_line or title
            titles_to_name[title] = name
            known_nodes.add(name)
            bm = _VCG_BYTES_RE.search(label)
            if bm:
                node_bytes[name] = max(node_bytes.get(name, 0), int(bm.group(1)))
                qual_tokens = {tok.strip().lower() for tok in bm.group(2).split(",") if tok.strip()}
                if "dynamic" in qual_tokens and "bounded" not in qual_tokens:
                    dynamic_nodes.add(name)
            if "indirect" in label.lower():
                indirect_callers.add(name)
        for body in _extract_vcg_blocks(text, "edge"):
            fields = dict(_VCG_FIELD_RE.findall(body))
            raw_src = fields.get("sourcename", "")
            raw_dst = fields.get("targetname", "")
            if not raw_src or not raw_dst:
                raise ValueError(f"VCG edge missing sourcename or targetname: {path}")
            src = titles_to_name.get(raw_src, raw_src)
            dst = titles_to_name.get(raw_dst, raw_dst)
            known_nodes.add(src)
            known_nodes.add(dst)
            edges.setdefault(src, []).append(dst)
        if not titles_to_name and not edges:
            raise ValueError(f"VCG callgraph contains no recognizable nodes or edges: {path}")
        return edges, node_bytes, indirect_callers, dynamic_nodes, known_nodes

    raise ValueError(f"unsupported callgraph format: {fmt}")


def _longest_stack_path(
    root_name: str,
    edges: dict[str, list[str]],
    frame_by_func: dict[str, int],
    indirect_callers: set[str],
) -> tuple[int, list[str], bool, bool, list[str], set[str]]:
    """Compute worst-case static stack lower bound, path, cycle flag, indirect flag, missing callees, and all reachable nodes."""
    has_cycle = False
    has_indirect = False
    missing_frames: set[str] = set()
    reachable: set[str] = set()
    memo: dict[str, tuple[int, list[str]]] = {}
    visiting: set[str] = set()

    def _dfs(node: str) -> tuple[int, list[str]]:
        nonlocal has_cycle, has_indirect
        reachable.add(node)
        if node in visiting:
            has_cycle = True
            return 0, [f"{node}(cycle)"]
        if node in memo:
            return memo[node]
        visiting.add(node)
        if node in indirect_callers:
            has_indirect = True
        own = frame_by_func.get(node)
        if own is None:
            missing_frames.add(node)
            own = 0
        best_child = 0
        best_path: list[str] = []
        for callee in edges.get(node, ()):
            c_bytes, c_path = _dfs(callee)
            if c_bytes > best_child or (c_bytes == best_child and len(c_path) > len(best_path)):
                best_child = c_bytes
                best_path = c_path
        visiting.remove(node)
        result = (own + best_child, [node, *best_path])
        memo[node] = result
        return result

    total, path = _dfs(root_name)
    return total, path, has_cycle, has_indirect, sorted(missing_frames), reachable


def _expand_stack_path(raw: str, root: Path, output_dir: Path | None) -> str:
    value = raw.replace("{project_root}", str(root))
    if output_dir is not None:
        value = value.replace("{output_dir}", str(output_dir))
    return value


def run_stack_usage(
    config: dict,
    root: Path,
    *,
    output_dir: Path | None = None,
    suppressions: Sequence[dict] = (),
    severity_overrides: Sequence[dict] = (),
    check_id: str = "stack-usage",
    target_id: str | None = None,
) -> CheckResult:
    """Analyze GCC/Clang .su stack frames and optional call-graph budgets."""
    required = bool(config.get("required", True))
    if not config.get("enabled", False):
        return CheckResult(check_id, "correctness", SKIP, required=False, reason="stack usage not enabled")

    patterns = config.get("files") or config.get("su_globs") or []
    su_files: list[Path] = []
    for raw_pattern in patterns:
        expanded = _expand_stack_path(raw_pattern, root, output_dir)
        path = Path(expanded)
        matched = glob.glob(expanded, recursive=True) if path.is_absolute() else [str(p) for p in root.glob(expanded)]
        su_files.extend(Path(item).resolve() for item in matched if Path(item).is_file())
    su_files = sorted(set(su_files))
    if not su_files:
        return CheckResult(
            check_id, "correctness", ERROR if required else SKIP, required=required,
            reason="no .su stack-usage files matched configured patterns",
            gaps=["compile with -fstack-usage to produce .su files"],
            metrics={"gate_mode": "current", **({"target": target_id} if target_id else {})},
        )

    warn_bytes = int(config.get("warn_frame_bytes", 512))
    max_bytes = int(config.get("max_frame_bytes", 1024))
    disallow_dynamic = bool(config.get("disallow_dynamic_stack", True))
    excluded_funcs = set(config.get("exclude_functions") or ())

    frames: list[dict] = []
    try:
        for su_path in su_files:
            for line in su_path.read_text(encoding="utf-8", errors="replace").splitlines():
                parsed = parse_su_line(line, root)
                if parsed is not None:
                    frames.append(parsed)
    except (OSError, ValueError) as error:
        return CheckResult(check_id, "correctness", ERROR, required=required, reason=f"cannot parse .su file: {error}")

    if not frames:
        return CheckResult(
            check_id, "correctness", ERROR if required else SKIP, required=required,
            reason="matched .su stack-usage files contain zero function entries",
        )

    result = CheckResult(
        check_id, "correctness", PASS, required=required,
        files=sorted({frame["file"] for frame in frames}),
        metrics={
            "gate_mode": "current",
            "su_files": [relative(p, root) for p in su_files],
            "functions_checked": len(frames),
            "max_observed_bytes": max((f["bytes"] for f in frames), default=0),
            "warn_frame_bytes": warn_bytes,
            "max_frame_bytes": max_bytes,
            **({"target": target_id} if target_id else {}),
        },
    )

    line_cache: dict[str, list[str] | None] = {}
    frame_by_func: dict[str, int] = {}
    ambiguous_funcs: set[str] = set()
    seen_func_file: dict[str, str] = {}
    for frame in frames:
        func = frame["function"]
        if func in seen_func_file and seen_func_file[func] != frame["file"]:
            ambiguous_funcs.add(func)
        seen_func_file[func] = frame["file"]
        frame_by_func[func] = max(frame_by_func.get(func, 0), frame["bytes"])
        if func in excluded_funcs:
            continue
        if disallow_dynamic and frame["dynamic_unbounded"]:
            result.issues.append(Issue(
                file=frame["file"], line=frame["line"], column=frame["column"],
                rule="stack-dynamic-unbounded", severity="error", dimension="correctness",
                message=f"function '{func}' uses unbounded dynamic stack ({frame['bytes']} B, {frame['qualifier']})",
            ))
            continue
        if frame["bytes"] > max_bytes:
            # Hard frame-limit breaches are strict errors (not downgraded by generic overrides)
            result.issues.append(Issue(
                file=frame["file"], line=frame["line"], column=frame["column"],
                rule="stack-frame-limit", severity="error", dimension="correctness",
                message=f"function '{func}' stack frame {frame['bytes']} B exceeds limit {max_bytes} B ({frame['qualifier']})",
            ))
        elif frame["bytes"] > warn_bytes:
            append_issue(
                result,
                Issue(
                    file=frame["file"], line=frame["line"], column=frame["column"],
                    rule="stack-frame-warning", severity="warning", dimension="correctness",
                    message=f"function '{func}' stack frame {frame['bytes']} B exceeds advisory threshold {warn_bytes} B ({frame['qualifier']})",
                ),
                suppressions, root=root, line_cache=line_cache, severity_overrides=severity_overrides,
            )

    callgraph_cfg = config.get("callgraph")
    if isinstance(callgraph_cfg, dict):
        cg_path = Path(_expand_stack_path(callgraph_cfg["file"], root, output_dir))
        cg_path = cg_path if cg_path.is_absolute() else (root / cg_path)
        if not cg_path.is_file():
            result.status = ERROR
            result.reason = f"callgraph file not found: {cg_path}"
            return result
        try:
            edges, node_bytes, indirect, vcg_dynamic, known_nodes = _parse_callgraph(cg_path, callgraph_cfg.get("format", "vcg"))
        except (OSError, ValueError) as error:
            result.status = ERROR
            result.reason = f"cannot parse callgraph {cg_path}: {error}"
            return result
        merged_frames = {**node_bytes, **frame_by_func}
        all_dynamic = vcg_dynamic | {f["function"] for f in frames if f["dynamic_unbounded"]}
        require_complete = bool(callgraph_cfg.get("require_complete_graph", False))
        root_reports = []
        for entry in callgraph_cfg.get("roots") or []:
            entry_name = entry["name"]
            budget = int(entry["budget_bytes"])
            reserve = int(entry.get("reserve_bytes", 0))
            if reserve >= budget:
                result.status = ERROR
                result.reason = f"invalid callgraph budget for '{entry_name}': reserve_bytes ({reserve}) >= budget_bytes ({budget})"
                return result
            effective_budget = budget - reserve
            warn_pct = float(entry.get("warn_pct", 80.0))
            root_missing = entry_name not in known_nodes
            total, path, has_cycle, has_indirect, missing, reachable = _longest_stack_path(entry_name, edges, merged_frames, indirect)
            ambiguous_reachable = sorted(ambiguous_funcs & reachable)
            dynamic_reachable = sorted(all_dynamic & reachable)
            pct = round((total / effective_budget) * 100.0, 1)
            root_reports.append({
                "root": entry_name, "lower_bound_bytes": total, "budget_bytes": budget,
                "reserve_bytes": reserve, "usage_pct": pct, "path": path,
                "has_cycle": has_cycle, "has_indirect": has_indirect,
                "missing_frames": missing, "root_missing": root_missing,
                "dynamic_reachable": dynamic_reachable, "ambiguous_reachable": ambiguous_reachable,
            })
            if root_missing:
                result.gaps.append(f"callgraph root '{entry_name}' not found in callgraph")
            if has_cycle:
                result.gaps.append(f"callgraph root '{entry_name}' contains recursion; {total} B is only a lower bound")
            if has_indirect:
                result.gaps.append(f"callgraph root '{entry_name}' contains indirect calls; {total} B is only a lower bound")
            if missing:
                result.gaps.append(f"callgraph root '{entry_name}' missing frame data for: {', '.join(missing[:5])}")
            if ambiguous_reachable:
                result.gaps.append(f"callgraph root '{entry_name}' has duplicate function names across TUs: {', '.join(ambiguous_reachable[:5])}")
            if dynamic_reachable:
                result.gaps.append(f"callgraph root '{entry_name}' reaches unbounded dynamic stack: {', '.join(dynamic_reachable[:5])}")
                if disallow_dynamic:
                    result.issues.append(Issue(
                        rule="stack-dynamic-unbounded", severity="error", dimension="correctness",
                        message=f"entry '{entry_name}' reaches unbounded dynamic stack in: {', '.join(dynamic_reachable[:5])}",
                    ))
            if total > effective_budget:
                result.issues.append(Issue(
                    rule="stack-callchain-limit", severity="error", dimension="correctness",
                    message=f"entry '{entry_name}' stack lower bound {total} B exceeds budget {effective_budget} B (total {budget} B - reserve {reserve} B)",
                ))
            elif pct >= warn_pct:
                append_issue(
                    result,
                    Issue(
                        rule="stack-callchain-warning", severity="warning", dimension="correctness",
                        message=f"entry '{entry_name}' stack {total} B reaches {pct}% of budget {effective_budget} B",
                    ),
                    suppressions, root=root, line_cache=line_cache, severity_overrides=severity_overrides,
                )
            if require_complete and (root_missing or has_cycle or has_indirect or missing or ambiguous_reachable or dynamic_reachable) and total <= effective_budget:
                result.status = ERROR
                result.reason = f"incomplete callgraph proof for entry '{entry_name}'"
        result.metrics["callgraph_roots"] = root_reports

    if result.status == PASS and any(issue.severity == "error" for issue in result.issues):
        result.status = FAIL
    return result

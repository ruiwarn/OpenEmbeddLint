import copy
import difflib
import re
from collections import Counter
from pathlib import Path

from ..state_design import STATE_DESIGN_ENTITY_RULES, STATE_DESIGN_METRIC_RULES


METRIC_RULES = {"readability-function-cognitive-complexity", "readability-function-size", "cyclomatic-complexity", "function-nloc", "function-length"}
UNSTABLE_CROSS_DECLARATION_RULES = {"misra-c2012-5.8", "misra-c2012-5.9"}


_ANON_COORD_RE = re.compile(r"(<anon>@L|<anon_ns@L)(\d+)C(\d+)")


def _remap_entity_key(entity: str, old_name: str, new_name: str, old_line_fn=None) -> str | None:
    if not entity:
        return entity
    if old_name != new_name:
        parts = entity.split(":", 2)
        if len(parts) >= 2 and parts[1] == new_name:
            parts[1] = old_name
            entity = ":".join(parts)
    if "@L" not in entity or old_line_fn is None:
        return entity
    unmapped = False

    def _sub(match: re.Match) -> str:
        nonlocal unmapped
        old_ln = old_line_fn(int(match.group(2)))
        if old_ln is None:
            unmapped = True
            return match.group(0)
        return f"{match.group(1)}{old_ln}C{match.group(3)}"

    remapped = _ANON_COORD_RE.sub(_sub, entity)
    return None if unmapped else remapped


def _state_metric_change(before: dict, after: dict, renames: dict | None = None) -> str:
    old_m, new_m = before.get("metric"), after.get("metric")
    if not isinstance(old_m, dict) or not isinstance(new_m, dict):
        return "unattributed"
    old_val, old_thr = old_m.get("value"), old_m.get("threshold")
    new_val, new_thr = new_m.get("value"), new_m.get("threshold")
    if not all(type(v) is int for v in (old_val, old_thr, new_val, new_thr)):
        return "unattributed"
    if old_thr != new_thr:
        return "unattributed"
    if new_val > old_val:
        return "worsened"
    old_tus = old_m.get("tu_values")
    new_tus = new_m.get("tu_values")
    if isinstance(old_tus, dict) and isinstance(new_tus, dict):
        rename_map = renames or {}
        for tu_name, cur_v in new_tus.items():
            if type(cur_v) is not int:
                return "unattributed"
            old_tu = rename_map.get(tu_name, tu_name)
            prev_v = old_tus.get(old_tu)
            if prev_v is None or (type(prev_v) is int and cur_v > prev_v):
                return "worsened"
    return "existing"


def normalize_message(message, root_strings):
    for root_string in root_strings:
        if root_string in message:
            message = message.replace(root_string, "<project>")
    return message


def metric_values(issue):
    if issue["rule"] not in METRIC_RULES:
        return None
    if issue["rule"] == "readability-function-size":
        values = {}
        for note in issue.get("notes", []):
            if "threshold" not in note["message"]:
                continue
            match = re.match(r"(?:nesting level )?(\d+) (.+?) \(threshold (\d+)\)", note["message"])
            if not match:
                return None
            metric_name = "nesting level" if "nesting level" in note["message"] else match[2]
            values[metric_name] = (int(match[1]), int(match[3]))
        return values or None
    match = re.search(r"(?:complexity of|McCabe CCN|NLOC|total length) (\d+).*?\(threshold (\d+)\)", issue["message"])
    return {issue["rule"]: (int(match[1]), int(match[2]))} if match else None


def metric_change(before, after):
    old, new = metric_values(before), metric_values(after)
    if not old or not new:
        return "unattributed"
    if any(key in old and old[key][1] != value[1] for key, value in new.items()):
        return "unattributed"
    return "worsened" if any(key not in old or value[0] > old[key][0] for key, value in new.items()) else "existing"


def source_path(root, name):
    if not name:
        return None
    path = (root / name).resolve()
    return path if path.is_relative_to(root) and path.is_file() else None


def issue_key(check, issue, root):
    message = issue["message"].replace(str(root), "<project>").replace(root.as_posix(), "<project>")
    return check, issue["rule"], message


def report_issues(document, root):
    records, seen = [], set()
    for check in document["checks"]:
        for issue in check.get("issues", []):
            record = {"check": check["id"], "issue": issue}
            key = (issue_key(check["id"], issue, root), issue.get("file"), issue.get("line"), issue.get("column"), issue["severity"], repr(issue.get("notes", [])))
            if key not in seen:
                seen.add(key)
                records.append(record)
    return records


def unchanged_lines(before, after):
    old, new = before.read_bytes().splitlines(), after.read_bytes().splitlines()
    prefix = 0
    limit = min(len(old), len(new))
    while prefix < limit and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and old[-suffix - 1] == new[-suffix - 1]:
        suffix += 1
    mapping = {line + 1: line + 1 for line in range(prefix)}
    mapping.update({len(new) - offset: len(old) - offset for offset in range(suffix)})
    blocks = difflib.SequenceMatcher(None, old[prefix:len(old) - suffix], new[prefix:len(new) - suffix], autojunk=False).get_matching_blocks()
    mapping.update({prefix + b + offset + 1: prefix + a + offset + 1 for a, b, size in blocks for offset in range(size)})
    return mapping


def matching_metric(records, current, old_name, line_map, used):
    issue = current["issue"]
    function = re.search(r"function '(.+?)'", issue["message"])
    if not function:
        return []
    candidates = []
    for index, record in enumerate(records):
        other = record["issue"]
        name = re.search(r"function '(.+?)'", other["message"])
        if index not in used and record["check"] == current["check"] and other["rule"] == issue["rule"] and other.get("file") == old_name and name and name[1] == function[1]:
            candidates.append(index)
    mapped = [index for index in candidates if records[index]["issue"].get("line") == line_map.get(issue.get("line"))]
    return mapped or candidates


def same_trace(before, after, before_root, after_root, renames, maps, bytes_equal=None):
    if len(before) != len(after):
        return False
    for old, new in zip(before, after):
        if old.get("message") != new.get("message") or old.get("column") != new.get("column"):
            return False
        name = new.get("file")
        old_name = renames.get(name, name)
        if old.get("file") != old_name:
            return False
        before_source, after_source = source_path(before_root, old_name), source_path(after_root, name)
        if before_source and after_source:
            pair = (old_name, name)
            equal = bytes_equal.get(pair) if bytes_equal is not None else None
            if equal is None:
                equal = before_source.read_bytes() == after_source.read_bytes()
                if bytes_equal is not None:
                    bytes_equal[pair] = equal
            if equal:
                if new.get("line") != old.get("line"):
                    return False
                continue
            if name not in maps:
                maps[name] = unchanged_lines(before_source, after_source)
            if maps[name].get(new.get("line")) != old.get("line"):
                return False
        elif old != new:
            return False
    return True


def _baseline_coords(issue):
    return {"file": issue.get("file"), "line": issue.get("line"), "column": issue.get("column")}


def classify_issue(records, current, before_root, after_root, renames, used, maps, index=None):
    issue = current["issue"]
    name = issue.get("file")
    after = source_path(after_root, name)
    if not after or type(issue.get("line")) is not int or issue["line"] < 1:
        return "unattributed", [], "diagnostic has no versioned source location", None
    old_name = renames.get(name, name)
    before = source_path(before_root, old_name)
    if before is None:
        return "new", [], "source did not exist in the baseline", None
    bytes_equal = index["bytes_equal"] if index else {}
    pair = (old_name, name)
    same_bytes = bytes_equal.get(pair)
    if same_bytes is None:
        same_bytes = before.read_bytes() == after.read_bytes()
        bytes_equal[pair] = same_bytes
    if same_bytes:
        line_map = None
    else:
        if name not in maps:
            maps[name] = unchanged_lines(before, after)
        line_map = maps[name]

    def _old_line(line_no):
        return line_no if line_map is None else line_map.get(line_no)

    if issue["rule"] in STATE_DESIGN_METRIC_RULES or issue["rule"] in STATE_DESIGN_ENTITY_RULES:
        cur_metric = issue.get("metric")
        entity = cur_metric.get("entity") if isinstance(cur_metric, dict) else None
        if isinstance(entity, str) and entity:
            mapped_entity = _remap_entity_key(entity, old_name, name, _old_line)
            if mapped_entity is None:
                return "new", [], "no matching diagnostic under the same rule configuration", None
            if index is not None:
                candidates = [idx for idx in index["by_entity"].get((old_name, current["check"], issue["rule"], mapped_entity), ()) if idx not in used]
            else:
                candidates = [
                    idx for idx, record in enumerate(records)
                    if idx not in used
                    and record["check"] == current["check"]
                    and record["issue"]["rule"] == issue["rule"]
                    and record["issue"].get("file") == old_name
                    and isinstance(record["issue"].get("metric"), dict)
                    and record["issue"]["metric"].get("entity") == mapped_entity
                ]
            if len(candidates) == 1:
                other = records[candidates[0]]["issue"]
                if issue["rule"] in STATE_DESIGN_METRIC_RULES:
                    classification = _state_metric_change(other, issue, renames)
                    if classification == "existing" and other["severity"] != "error":
                        classification = "worsened"
                    return classification, candidates, "compared the same state entity's metric evidence", None
                other_m = other.get("metric")
                if not isinstance(other_m, dict) or other_m.get("threshold") != cur_metric.get("threshold"):
                    return "unattributed", candidates, "state entity threshold changed", _baseline_coords(other)
                classification = "existing" if other["severity"] == "error" else "worsened"
                return classification, candidates, "same state entity diagnostic under the same rule configuration", None
            if candidates:
                return "unattributed", candidates, "state entity identity is ambiguous", _baseline_coords(records[candidates[0]]["issue"])
            return "new", [], "no matching diagnostic under the same rule configuration", None

    if issue["rule"] in METRIC_RULES:
        if index is not None:
            function = re.search(r"function '(.+?)'", issue["message"])
            if function:
                pool = [idx for idx in index["by_metric"].get((old_name, current["check"], issue["rule"], function[1]), ()) if idx not in used]
                expected = _old_line(issue.get("line"))
                mapped = [idx for idx in pool if records[idx]["issue"].get("line") == expected]
                candidates = mapped or pool
            else:
                candidates = []
        else:
            candidates = matching_metric(records, current, old_name, line_map or {}, used)
        if len(candidates) == 1:
            other = records[candidates[0]]["issue"]
            classification = metric_change(other, issue)
            if other["severity"] != "error":
                classification = "worsened"
            return classification, candidates, "compared the same function's metric evidence", None
        if candidates:
            return "unattributed", candidates, "function identity is ambiguous", _baseline_coords(records[candidates[0]]["issue"])

    if index is not None:
        norm = normalize_message(issue["message"], index["after_strs"])
        candidates = [idx for idx in index["by_key"].get((old_name, current["check"], issue["rule"], norm), ()) if idx not in used]
    else:
        candidates = [idx for idx, record in enumerate(records) if idx not in used and record["issue"].get("file") == old_name and issue_key(record["check"], record["issue"], before_root) == issue_key(current["check"], issue, after_root)]
    expected_line = _old_line(issue["line"])
    same_line = [idx for idx in candidates if records[idx]["issue"].get("line") == expected_line]
    exact = [idx for idx in same_line if records[idx]["issue"].get("column") == issue.get("column")]
    if not exact and len(same_line) == 1 and same_bytes:
        exact = same_line
    if exact:
        trace_matched = [
            idx for idx in exact
            if same_trace(records[idx]["issue"].get("notes", []), issue.get("notes", []), before_root, after_root, renames, maps, bytes_equal)
        ]
        if len(trace_matched) == 1:
            other = records[trace_matched[0]]["issue"]
            return ("existing" if other["severity"] == "error" else "worsened"), trace_matched, "same diagnostic on an unchanged source line", None
        if len(exact) == 1 and not trace_matched:
            return "unattributed", exact, "diagnostic trace changed", _baseline_coords(records[exact[0]]["issue"])
    if candidates:
        target_line = issue["line"] if line_map is None else line_map.get(issue["line"], issue["line"])
        best = min(candidates, key=lambda idx: abs((records[idx]["issue"].get("line") or 0) - target_line))
        matched_issue = records[best]["issue"]
        if issue["rule"] in UNSTABLE_CROSS_DECLARATION_RULES and same_bytes and not issue.get("notes") and not matched_issue.get("notes"):
            classification = "existing" if matched_issue["severity"] == "error" else "worsened"
            return classification, [best], "same cross-declaration diagnostic in an unchanged file", None
        return "unattributed", [best], "similar old diagnostic moved or its source line changed", _baseline_coords(matched_issue)
    return "new", [], "no matching diagnostic under the same rule configuration", None


def execution_gaps(document, label):
    gaps = []
    if not document["summary"]["complete"]:
        gaps.append(label + " analysis did not complete")
    for check in document["checks"]:
        gaps.extend(label + ": " + check["id"] + ": " + gap for gap in check.get("gaps", []) if gap.startswith(("no compilation database entry:", "compilation database not found")))
        if check["status"] == "ERROR" or check["status"] == "SKIP" and check.get("required"):
            gaps.append(label + ": " + check["id"] + ": " + (check.get("reason") or check["status"]))
    return gaps


def _build_index(records, before_root, after_root):
    before_strs = (str(before_root), before_root.as_posix())
    after_strs = (str(after_root), after_root.as_posix())
    by_key = {}
    by_metric = {}
    by_entity = {}
    for idx, record in enumerate(records):
        other = record["issue"]
        file_name = other.get("file")
        norm = normalize_message(other["message"], before_strs)
        by_key.setdefault((file_name, record["check"], other["rule"], norm), []).append(idx)
        if other["rule"] in METRIC_RULES:
            func = re.search(r"function '(.+?)'", other["message"])
            if func:
                by_metric.setdefault((file_name, record["check"], other["rule"], func[1]), []).append(idx)
        metric = other.get("metric")
        if isinstance(metric, dict) and isinstance(metric.get("entity"), str) and metric["entity"]:
            by_entity.setdefault((file_name, record["check"], other["rule"], metric["entity"]), []).append(idx)
    return {"by_key": by_key, "by_metric": by_metric, "by_entity": by_entity, "after_strs": after_strs, "bytes_equal": {}}


def _try_exact_match(records, current, before_root, after_root, renames, used, maps, index):
    """Pass-1 deterministic exact/entity/metric matcher so shifted unchanged lines claim their baseline first."""
    issue = current["issue"]
    name = issue.get("file")
    after = source_path(after_root, name)
    if not after or type(issue.get("line")) is not int or issue["line"] < 1:
        return None
    old_name = renames.get(name, name)
    before = source_path(before_root, old_name)
    if before is None:
        return None
    bytes_equal = index["bytes_equal"]
    pair = (old_name, name)
    same_bytes = bytes_equal.get(pair)
    if same_bytes is None:
        same_bytes = before.read_bytes() == after.read_bytes()
        bytes_equal[pair] = same_bytes
    if same_bytes:
        line_map = None
    else:
        if name not in maps:
            maps[name] = unchanged_lines(before, after)
        line_map = maps[name]

    def _old_line(line_no):
        return line_no if line_map is None else line_map.get(line_no)

    if issue["rule"] in STATE_DESIGN_METRIC_RULES or issue["rule"] in STATE_DESIGN_ENTITY_RULES:
        cur_metric = issue.get("metric")
        entity = cur_metric.get("entity") if isinstance(cur_metric, dict) else None
        if isinstance(entity, str) and entity:
            mapped_entity = _remap_entity_key(entity, old_name, name, _old_line)
            if mapped_entity is None:
                return None
            candidates = [idx for idx in index["by_entity"].get((old_name, current["check"], issue["rule"], mapped_entity), ()) if idx not in used]
            if len(candidates) == 1:
                other = records[candidates[0]]["issue"]
                if issue["rule"] in STATE_DESIGN_METRIC_RULES:
                    classification = _state_metric_change(other, issue, renames)
                    if classification == "existing" and other["severity"] != "error":
                        classification = "worsened"
                    return classification, candidates, "compared the same state entity's metric evidence", None
                other_m = other.get("metric")
                if isinstance(other_m, dict) and other_m.get("threshold") == cur_metric.get("threshold"):
                    classification = "existing" if other["severity"] == "error" else "worsened"
                    return classification, candidates, "same state entity diagnostic under the same rule configuration", None
        return None

    if issue["rule"] in METRIC_RULES:
        function = re.search(r"function '(.+?)'", issue["message"])
        if function:
            pool = [idx for idx in index["by_metric"].get((old_name, current["check"], issue["rule"], function[1]), ()) if idx not in used]
            expected = _old_line(issue.get("line"))
            mapped = [idx for idx in pool if records[idx]["issue"].get("line") == expected]
            if len(mapped) == 1:
                other = records[mapped[0]]["issue"]
                classification = metric_change(other, issue)
                if other["severity"] != "error":
                    classification = "worsened"
                return classification, mapped, "compared the same function's metric evidence", None
        return None

    norm = normalize_message(issue["message"], index["after_strs"])
    candidates = [idx for idx in index["by_key"].get((old_name, current["check"], issue["rule"], norm), ()) if idx not in used]
    expected_line = _old_line(issue["line"])
    same_line = [idx for idx in candidates if records[idx]["issue"].get("line") == expected_line]
    exact = [idx for idx in same_line if records[idx]["issue"].get("column") == issue.get("column")]
    if exact:
        trace_matched = [
            idx for idx in exact
            if same_trace(records[idx]["issue"].get("notes", []), issue.get("notes", []), before_root, after_root, renames, maps, bytes_equal)
        ]
        if len(trace_matched) == 1:
            other = records[trace_matched[0]]["issue"]
            return ("existing" if other["severity"] == "error" else "worsened"), trace_matched, "same diagnostic on an unchanged source line", None
    return None


def compare_reports(before, after, before_root, after_root, renames=None, gaps=()):
    before_root, after_root = Path(before_root).resolve(), Path(after_root).resolve()
    old = report_issues(before, before_root)
    index = _build_index(old, before_root, after_root)
    used, maps = set(), {}
    missing = [*gaps, *execution_gaps(before, "baseline"), *execution_gaps(after, "current")]
    required_failures = []
    for check in after["checks"]:
        metrics = check.get("metrics") or {}
        if check["status"] == "FAIL" and (
            metrics.get("gate_mode") == "current"
            or metrics.get("kind") in {"build", "test", "fuzz", "project_rule", "coverage"}
            or check["id"] in {"clang-format", "llvm-cov", "policy-guard"}
        ):
            required_failures.append(check["id"])
        elif check["status"] == "FAIL" and not any(i["severity"] == "error" for i in check.get("issues", [])):
            missing.append(check["id"] + ": failed without a structured error diagnostic")
    required_with_errors = {
        check["id"] for check in after["checks"]
        if check["id"] in required_failures and any(i["severity"] == "error" for i in check.get("issues", []))
    }
    new = [
        record for record in report_issues(after, after_root)
        if record["issue"]["severity"] == "error" or (record["check"] in required_failures and record["check"] not in required_with_errors)
    ]
    rename_map = renames or {}
    decisions: list[tuple[str, list[int], str, dict | None] | None] = [None] * len(new)

    # Pass 1: reserve exact line/column/trace, entity, and metric matches first so modified lines above
    # cannot steal baseline records from shifted unchanged lines below.
    for pos, current in enumerate(new):
        if current["check"] in required_failures:
            decisions[pos] = ("required", [], "this check always applies to the current snapshot", None)
            continue
        exact_hit = _try_exact_match(old, current, before_root, after_root, rename_map, used, maps, index)
        if exact_hit is not None:
            decisions[pos] = exact_hit
            used.update(exact_hit[1])

    # Pass 2: classify remaining changed, moved, ambiguous, or newly introduced issues.
    classified = []
    for pos, current in enumerate(new):
        if decisions[pos] is not None:
            classification, matches, reason, matched_baseline = decisions[pos]
        else:
            classification, matches, reason, matched_baseline = classify_issue(old, current, before_root, after_root, rename_map, used, maps, index=index)
            used.update(matches)
        if current["check"] not in required_failures and missing and classification not in ("existing", "worsened"):
            classification, reason = "unattributed", "analysis evidence is incomplete"
        entry = {**copy.deepcopy(current), "classification": classification, "reason": reason}
        if matched_baseline is not None:
            entry["matched_baseline"] = matched_baseline
        classified.append(entry)
    counts = dict.fromkeys(("new", "worsened", "existing", "unattributed", "resolved", "required"), 0)
    counts.update(Counter(record["classification"] for record in classified))
    if not missing and not counts["unattributed"]:
        counts["resolved"] = sum(idx not in used and record["issue"]["severity"] == "error" for idx, record in enumerate(old))
    complete = not missing and not counts["unattributed"]
    status = "FAIL" if counts["new"] or counts["worsened"] or required_failures else "PASS" if complete else "INCOMPLETE"
    return {"status": status, "complete": complete, "counts": counts, "issues": classified, "gaps": missing, "required_failures": required_failures}

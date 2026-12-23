"""Built-in C/C++ checks and adapters for external tool output."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
import fnmatch
from fractions import Fraction
import glob
import json
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
from pathlib import Path
from typing import Sequence

from .compilation import (
    SOURCE_SUFFIXES,
    compdb_sources,
    compdb_system_includes,
    compilation_entries,
    expand_response_arguments,
    find_compdb_entry,
    private_driver_arguments,
    private_driver_compile_args,
    resolve_entry_driver_arguments,
    split_compiler_command,
)
from .installation import misra_rule_texts
from .execution import (
    ERROR,
    FAIL,
    PASS,
    SKIP,
    CheckResult,
    Issue,
    ProcessResult,
    Toolchain,
    ToolUnavailable,
    run_process,
)


DIAGNOSTIC = re.compile(
    r"^(?P<file>.*?):(?P<line>\d+):(?P<column>\d+):\s+"
    r"(?P<severity>warning|fatal error|error|note):\s+(?P<message>.*?)(?:\s+\[(?P<rule>[^\]]+)\])?$"
)
LOCATIONLESS_ERROR = re.compile(
    r"^(?:fatal\s+)?error:\s+(?P<message>.*?)(?:\s+\[(?P<rule>[^\]]+)\])?$"
)
SANITIZER_ERROR = re.compile(r"(?:ERROR:\s*(?:Address|Leak|Memory)Sanitizer|runtime error:)")


def relative(path: str | Path, root: Path) -> str:
    try:
        return Path(path).resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return str(path)


def unavailable(check_id: str, dimension: str, required: bool, reason: str) -> CheckResult:
    return CheckResult(check_id, dimension, ERROR if required else SKIP, required=required, reason=reason)


def is_context_error(issue: Issue) -> bool:
    """Compilation-context failures remain incomplete even when their text is suppressed."""
    if issue.severity != "error":
        return False
    if issue.rule in ("preprocessorErrorDirective", "clang-diagnostic-error", "clang-tidy-config", "internalError", "syntaxError"):
        return True
    message = issue.message.lower()
    patterns = (
        "file not found", "no such file or directory", "unable to open", "cannot open",
        "could not open", "failed to include", "compilation database", "unsupported target",
        "unknown argument", "invalid compilation", "cannot find",
    )
    return any(pattern in message for pattern in patterns)


def _source_line(root: Path | None, file_path: str | None, line_no: int | None, cache: dict[str, list[str] | None]) -> str | None:
    if root is None or not file_path or line_no is None or line_no < 1:
        return None
    if file_path not in cache:
        candidate = Path(file_path)
        resolved = candidate if candidate.is_absolute() else root / candidate
        try:
            cache[file_path] = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            cache[file_path] = None
    lines = cache[file_path]
    return lines[line_no - 1] if lines is not None and line_no <= len(lines) else None


def _entry_matches(
    entry: dict,
    issue: Issue,
    root: Path | None,
    cache: dict[str, list[str] | None],
    rule_aliases: Sequence[str] = (),
) -> bool:
    rule = entry.get("check", "")
    if not rule:
        return False
    names = (issue.rule, *rule_aliases) if rule_aliases else (issue.rule,)
    if not any(fnmatch.fnmatchcase(name, rule) for name in names):
        return False
    path = entry.get("path")
    if path and (not issue.file or not fnmatch.fnmatchcase(issue.file.replace("\\", "/"), path.replace("\\", "/"))):
        return False
    message = entry.get("message")
    if message and message not in issue.message:
        return False
    symbol = entry.get("symbol")
    line_pattern = entry.get("line_pattern")
    if line_pattern or symbol:
        src_line = _source_line(root, issue.file, issue.line, cache)
        if line_pattern and (src_line is None or re.search(line_pattern, src_line) is None):
            return False
        if symbol:
            sym_re = rf"(?<!\w){re.escape(symbol)}(?!\w)"
            if not ((src_line and re.search(sym_re, src_line)) or re.search(sym_re, issue.message)):
                return False
    return True


def append_issue(
    result: CheckResult,
    issue: Issue,
    suppressions: Sequence[dict],
    root: Path | None = None,
    line_cache: dict[str, list[str] | None] | None = None,
    *,
    severity_overrides: Sequence[dict] = (),
    rule_aliases: Sequence[str] = (),
) -> None:
    """Apply exact-scope suppressions and last-match-wins severity overrides."""
    cache = {} if line_cache is None else line_cache
    for suppression in suppressions:
        reason = suppression.get("reason", "")
        if not reason or not _entry_matches(suppression, issue, root, cache, rule_aliases):
            continue
        issue_dict = issue.__dict__.copy()
        if issue_dict.get("metric") is None:
            issue_dict.pop("metric", None)
        result.metrics.setdefault("suppressed", []).append({
            "issue": issue_dict,
            "reason": reason,
            "needs_manual_confirmation": suppression.get("needs_manual_confirmation", False),
        })
        return
    if severity_overrides and not is_context_error(issue):
        effective = issue.severity
        for override in severity_overrides:
            target_severity = override.get("severity")
            if target_severity in ("error", "warning", "info") and _entry_matches(override, issue, root, cache, rule_aliases):
                effective = target_severity
        issue.severity = effective
    result.issues.append(issue)


def effective_exclude_dirs(exclude_directories: Sequence[str], files: Sequence[Path], root: Path) -> list[str]:
    selected_rel = [relative(file, root).replace("\\", "/") for file in files]
    patterns: list[str] = []
    for raw in exclude_directories:
        pattern = raw.strip().replace("\\", "/").strip("/")
        if not pattern or pattern == ".git":
            continue
        if any(item == pattern or item.startswith(pattern + "/") for item in selected_rel):
            continue
        if pattern not in patterns:
            patterns.append(pattern)
    return patterns


def is_excluded_header_issue(issue: Issue, root: Path, exclude_dirs: Sequence[str], selected_rel: set[str]) -> bool:
    if is_context_error(issue) or not issue.file:
        return False
    rel = issue.file.replace("\\", "/")
    if rel in selected_rel:
        return False
    path = Path(rel)
    if path.is_absolute():
        try:
            resolved_root = root.resolve()
            resolved_path = path.resolve()
            if not resolved_path.is_relative_to(resolved_root):
                return True
            rel = resolved_path.relative_to(resolved_root).as_posix()
        except OSError:
            return True
        if rel in selected_rel:
            return False
    return any(rel == pattern or rel.startswith(pattern + "/") for pattern in exclude_dirs)


def _parse_clang_tidy_records(output: str, root: Path, dimension: str) -> tuple[list[tuple[Issue, list[str]]], list[str]]:
    records: list[tuple[Issue, list[str]]] = []
    unparsed: list[str] = []
    for line in output.splitlines():
        match = DIAGNOSTIC.match(line)
        if not match:
            if re.match(r"^(warning|error):.*\[clang-tidy-config\]$", line):
                records.append((Issue(rule="clang-tidy-config", message=line, severity="error", dimension="environment"), ["clang-tidy-config"]))
                continue
            locless = LOCATIONLESS_ERROR.match(line)
            if locless:
                raw_rules = [part.strip() for part in (locless.group("rule") or "").split(",") if part.strip() and part.strip() != "-warnings-as-errors"]
                rule = raw_rules[0] if raw_rules else "clang-diagnostic-error"
                aliases = raw_rules or [rule]
                records.append((Issue(rule=rule, message=locless.group("message"), severity="error", dimension="environment"), aliases))
                continue
            if "Error while processing" in line or "Found compiler error" in line or "error generated" in line:
                unparsed.append(line)
            continue
        data = match.groupdict()
        if data["severity"] == "note":
            if records:
                records[-1][0].notes.append({"file": relative(data["file"], root), "line": int(data["line"]), "column": int(data["column"]), "message": data["message"]})
            continue
        is_fatal = data["severity"] == "fatal error"
        if is_fatal:
            data["severity"] = "error"
        raw_parts = [part.strip() for part in (data["rule"] or "").split(",") if part.strip()]
        raw_rules: list[str] = []
        for part in raw_parts:
            if part in ("-warnings-as-errors", "-Werror"):
                continue
            if part.startswith("-Werror="):
                raw_rules.append("clang-diagnostic-" + part[len("-Werror="):])
            elif part.startswith("-W") and not part.startswith("-Wno-"):
                raw_rules.append("clang-diagnostic-" + part[2:])
            else:
                raw_rules.append(part)
        if raw_rules:
            rule = raw_rules[0]
        elif data["severity"] == "error":
            rule = "clang-diagnostic-error"
        else:
            rule = "clang-diagnostic"
        aliases = raw_rules or [rule]
        issue_dimension = dimension
        if rule == "clang-tidy-config" or is_fatal or rule == "clang-diagnostic-error":
            data["severity"] = "error"
            issue_dimension = "environment"
        elif rule.startswith("custom-"):
            issue_dimension = "project_rules"
        elif rule.startswith("readability-") or rule == "bugprone-branch-clone":
            issue_dimension = "readability"
        records.append((
            Issue(
                file=relative(data["file"], root),
                line=int(data["line"]),
                column=int(data["column"]),
                severity=data["severity"],
                message=data["message"],
                rule=rule,
                dimension=issue_dimension,
            ),
            aliases,
        ))
    return records, unparsed


def parse_clang_tidy(output: str, root: Path, dimension: str) -> tuple[list[Issue], list[str]]:
    records, unparsed = _parse_clang_tidy_records(output, root, dimension)
    return [issue for issue, _ in records], unparsed


def _run_logs(result: ProcessResult, root: Path) -> dict:
    return {
        "command": result.command,
        "exit_code": result.exit_code,
        "duration_s": round(result.duration_s, 3),
        "log": relative(result.log, root) if result.log else None,
        "timed_out": result.timed_out,
        "start_error": result.start_error,
    }


def misra_arguments(toolchain, logs):
    candidates = [toolchain.root / path / "misra.py" for path in ("Library/bin/addons", "bin/addons", "share/Cppcheck/addons")]
    addon = next((path.resolve() for path in candidates if path.is_file()), None)
    if addon is None or not addon.is_relative_to(toolchain.root):
        raise ValueError("bundled MISRA-C:2012 addon not found in the private toolchain")
    logs.mkdir(parents=True, exist_ok=True)
    texts = misra_rule_texts()
    arguments = ["--severity=error"]
    if texts.is_file():
        staged_texts = logs / "misra-rule-texts.txt"
        staged_texts.write_bytes(texts.read_bytes())
        arguments.append("--rule-texts=" + staged_texts.name)
    specification = logs / "misra-addon.json"
    specification.write_text(json.dumps({"script": str(addon), "args": arguments}), encoding="utf-8")
    return ["--addon=" + str(specification), "--addon-python=" + sys.executable]


def _write_cppcheck_suppressions(
    logs: Path, root: Path, exclude_dirs: Sequence[str], external_includes: Sequence[Path],
) -> Path | None:
    patterns: list[str] = []
    resolved_root = root.resolve()
    for excl in exclude_dirs:
        candidate = resolved_root / excl
        if candidate.exists():
            patterns.append(candidate.resolve().as_posix() + "/*")
        patterns.append(excl + "/*")
    for inc in sorted(external_includes, key=lambda p: p.as_posix()):
        if not inc.is_relative_to(resolved_root):
            patterns.append(inc.as_posix() + "/*")
    if not patterns:
        return None
    seen: list[str] = []
    for pattern in patterns:
        if pattern not in seen:
            seen.append(pattern)
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / "cppcheck-suppressions.xml"
    body = "".join(f"  <suppress><id>*</id><fileName>{xml_escape(pattern)}</fileName></suppress>\n" for pattern in seen)
    path.write_text(f'<?xml version="1.0" encoding="UTF-8"?>\n<suppressions>\n{body}</suppressions>\n', encoding="utf-8")
    return path


def record_cppcheck_output(
    result, process, root, file, suppressions,
    *, exclude_dirs: Sequence[str] = (), selected_rel: set[str] | None = None, line_cache: dict | None = None,
    warnings_as_errors: bool = True, severity_overrides: Sequence[dict] = (),
):
    raw_xml = (process.stderr or "").strip()
    if not raw_xml:
        result.status = ERROR
        result.reason = "cppcheck produced empty XML output"
        return
    try:
        document = ET.fromstring(raw_xml)
    except ET.ParseError as error:
        result.status = ERROR
        result.reason = f"cannot parse cppcheck XML: {error}"
        return
    if document.tag != "results":
        result.status = ERROR
        result.reason = f"unexpected cppcheck XML root element: <{document.tag}>"
        return
    excluded = 0
    selected = selected_rel or set()
    for item in document.iter("error"):
        rule = item.get("id", "cppcheck")
        severity = item.get("severity", "warning")
        locations = list(item.iter("location"))
        location = locations[0] if locations else None
        if severity == "information":
            mapped_severity = "info"
        elif severity == "error" or warnings_as_errors:
            mapped_severity = "error"
        else:
            mapped_severity = "warning"
        issue = Issue(
            file=relative(location.get("file", str(file)), root) if location is not None else relative(file, root),
            line=int(location.get("line", "0")) if location is not None else None,
            column=int(location.get("column", "0")) if location is not None else None,
            severity=mapped_severity,
            message=item.get("msg", ""),
            rule=rule,
        )
        if is_context_error(issue):
            result.status = ERROR
            result.reason = f"compilation context is incomplete: {issue.message}"
        elif is_excluded_header_issue(issue, root, exclude_dirs, selected):
            excluded += 1
            continue
        append_issue(result, issue, suppressions, root=root, line_cache=line_cache, severity_overrides=severity_overrides)
    if excluded:
        result.metrics["excluded_header_diagnostics"] = result.metrics.get("excluded_header_diagnostics", 0) + excluded
    if process.exit_code != 0:
        result.status = ERROR
        result.reason = f"cppcheck exited {process.exit_code}"


def configured_misra(result, cases, toolchain, config, root, logs):
    if not config.get("misra_c2012"):
        return []
    c_files = [relative(file, root) for file, _ in cases if file.suffix.lower() == ".c"]
    texts = misra_rule_texts()
    result.metrics["misra_c2012"] = {"coverage": "partial", "c_translation_units": c_files, "rule_texts": str(texts) if texts.is_file() else None}
    result.gaps.append("MISRA-C:2012 addon provides partial automatic checking; whole-program, manual and compliance acceptance remain separate")
    if not c_files:
        result.gaps.append("MISRA-C:2012 not executed: no C translation units selected")
        return []
    return misra_arguments(toolchain, logs)


def _explicit_macro_names(arguments: Sequence[str], config_defines: Sequence[str]) -> set[str]:
    names = {item.split("=", 1)[0].split("(", 1)[0] for item in config_defines if item}
    index = 0
    while index < len(arguments):
        arg = arguments[index]
        spec = None
        if arg == "-D" and index + 1 < len(arguments):
            spec = arguments[index + 1]
            index += 2
        else:
            if arg.startswith("-D") and len(arg) > 2:
                spec = arg[2:]
            index += 1
        if spec:
            names.add(spec.split("=", 1)[0].split("(", 1)[0])
    return names


def _cppcheck_extra_preprocessor_args(extra_args: Sequence[str], root: Path) -> list[str]:
    """Forward safe preprocessor flags (-D/-U/-I) from target/static extra_args to Cppcheck."""
    forwarded: list[str] = []
    idx = 0
    items = list(extra_args)
    while idx < len(items):
        arg = str(items[idx])
        if arg in ("-D", "-U", "-I") and idx + 1 < len(items):
            val = str(items[idx + 1])
            if arg == "-I" and not Path(val).is_absolute():
                val = str((root / val).resolve())
            forwarded.append(f"{arg}{val}")
            idx += 2
            continue
        if arg.startswith(("-D", "-U")) and len(arg) > 2:
            forwarded.append(arg)
        elif arg.startswith("-I") and len(arg) > 2:
            val = arg[2:]
            if not Path(val).is_absolute():
                val = str((root / val).resolve())
            forwarded.append(f"-I{val}")
        idx += 1
    return forwarded


def cppcheck_context(compdb, config, root, logs):
    arguments = [f"-D{value}" for value in config.get("cppcheck_defines", [])]
    arguments.extend(f"-I{(root / value).resolve()}" for value in config.get("cppcheck_includes", []))
    arguments.extend(_cppcheck_extra_preprocessor_args(config.get("extra_args", []), root))
    if compdb is None or not arguments:
        return compdb, arguments
    entries = compilation_entries(compdb)
    for entry in entries:
        command = entry.get("arguments") or split_compiler_command(entry["command"])
        entry["arguments"] = [*expand_response_arguments(command, Path(entry["directory"])), *arguments]
        entry.pop("command", None)
    logs.mkdir(parents=True, exist_ok=True)
    database = logs / "cppcheck-compile_commands.json"
    database.write_text(json.dumps(entries), encoding="utf-8")
    return database, []


def run_cppcheck(
    files: Sequence[Path], root: Path, toolchain: Toolchain, config: dict, timeout_s: float, logs: Path, required: bool,
    compdb: Path | None = None, suppressions: Sequence[dict] = (),
    exclude_directories: Sequence[str] = (), jobs: int = 1, driver_cache: dict | None = None,
    severity_overrides: Sequence[dict] = (),
) -> CheckResult:
    original_compdb = compdb
    try:
        executable = toolchain.require("cppcheck")
        compdb, extra_arguments = cppcheck_context(compdb, config, root, logs)
    except (ToolUnavailable, OSError, ValueError) as error:
        return unavailable("cppcheck", "correctness", required, str(error))
    result = CheckResult("cppcheck", "correctness", PASS, required=required, tool=str(executable))
    if compdb:
        try:
            sources = compdb_sources(compdb)
        except ValueError as error:
            return unavailable("cppcheck", "correctness", required, str(error))
        selected_sources = [file for file in files if file.suffix.lower() in SOURCE_SUFFIXES]
        cases = [(file, alias) for file in selected_sources if file.resolve() in sources for alias in sorted(sources[file.resolve()])]
        missing = [f"no compilation database entry: {file}" for file in selected_sources if file.resolve() not in sources]
        result.gaps.extend(missing)
        if missing:
            result.status = ERROR
            result.reason = "; ".join(missing)
        result.gaps.extend(f"header is checked through an including translation unit: {file}" for file in files if file.suffix.lower() not in SOURCE_SUFFIXES)
        if not cases:
            result.status = ERROR if required else SKIP
            result.reason = "no C/C++ translation units selected with compilation context"
            return result
    else:
        cases = [(file, None) for file in files]
    try:
        misra = configured_misra(result, cases, toolchain, config, root, logs)
    except (OSError, ValueError) as error:
        result.status, result.reason = ERROR, str(error)
        return result

    exclude_dirs = effective_exclude_dirs(exclude_directories, files, root)
    selected_rel = {relative(file, root).replace("\\", "/") for file in files}
    probed_driver_args: list[str] = []
    case_defines: list[list[str]] = []
    if original_compdb is not None:
        cache = {} if driver_cache is None else driver_cache
        config_defines = config.get("cppcheck_defines", [])
        try:
            for file, _ in cases:
                entry = find_compdb_entry(original_compdb, file)
                defines: list[str] = []
                if entry is not None:
                    d_args, query = resolve_entry_driver_arguments(entry, toolchain, file.suffix.lower() != ".c", Path(entry["directory"]), cache=cache)
                    probed_driver_args.extend(d_args)
                    if query and query.get("defines"):
                        entry_args = expand_response_arguments(entry.get("arguments") or split_compiler_command(entry["command"]), Path(entry["directory"]))
                        explicit = _explicit_macro_names(entry_args, config_defines)
                        defines = [item for item in query["defines"] if item.split("=", 1)[0] not in explicit]
                case_defines.append(defines)
        except (ToolUnavailable, ValueError) as error:
            result.status = ERROR
            result.reason = str(error)
            return result
    external_includes = compdb_system_includes(original_compdb, probed_driver_args) if (original_compdb or probed_driver_args) else set()
    suppress_xml = _write_cppcheck_suppressions(logs, root, exclude_dirs, sorted(external_includes)) if (exclude_dirs or external_includes) else None
    environment = toolchain.environment()

    tasks = []
    for index, (file, project_file) in enumerate(cases):
        argv = [
            executable,
            f"--enable={config.get('cppcheck_enable', 'warning,performance,portability,style')}",
            "--inline-suppr",
            "--suppress=missingIncludeSystem",
            "--xml",
            "--xml-version=2",
        ]
        if suppress_xml is not None:
            argv.append(f"--suppress-xml={suppress_xml}")
        argv.extend(extra_arguments)
        if case_defines:
            argv.extend(f"-D{item}" for item in case_defines[index])
        case_build = None
        if misra and file.suffix.lower() == ".c":
            case_build = logs / f"cppcheck-build-{index}"
            case_build.mkdir(parents=True, exist_ok=True)
            argv.extend(misra)
            argv.append("--cppcheck-build-dir=" + str(case_build))
        if project_file is not None:
            # Cppcheck filters its original compdb spelling (e.g. /var, not /private/var).
            argv.extend([f"--project={compdb}", f"--file-filter={project_file}"])
        else:
            argv.append(file)
        tasks.append((index, file, argv, case_build))

    def _run_case(item):
        index, file, argv, case_build = item
        try:
            process = run_process(
                argv,
                cwd=logs if misra else root,
                timeout_s=timeout_s,
                log_path=logs / f"cppcheck-{index}.log",
                extra_env=environment,
            )
            return index, file, process
        finally:
            if case_build is not None:
                shutil.rmtree(case_build, ignore_errors=True)

    if jobs > 1 and len(tasks) > 1:
        with ThreadPoolExecutor(max_workers=min(jobs, len(tasks))) as pool:
            completed = list(pool.map(_run_case, tasks))
    else:
        completed = [_run_case(item) for item in tasks]

    warnings_as_errors = bool(config.get("cppcheck_warnings_as_errors", True))
    line_cache: dict[str, list[str] | None] = {}
    for _, file, process in completed:
        result.metrics.setdefault("runs", []).append(_run_logs(process, root))
        result.duration_s += process.duration_s
        result.files.append(relative(file, root))
        if process.timed_out or process.start_error:
            result.status = ERROR
            result.reason = process.start_error or f"timeout after {timeout_s}s"
            continue
        record_cppcheck_output(
            result, process, root, file, suppressions,
            exclude_dirs=exclude_dirs, selected_rel=selected_rel, line_cache=line_cache,
            warnings_as_errors=warnings_as_errors, severity_overrides=severity_overrides,
        )
    if result.status == PASS and any(issue.severity == "error" for issue in result.issues):
        result.status = FAIL
    result.command = [str(executable), "<selected files>"]
    return result


def _tidy_files(files: Sequence[Path], compdb: Path | None, allow_without_compdb: bool) -> tuple[list[Path], list[str]]:
    if compdb is None:
        if allow_without_compdb:
            return [file for file in files if file.suffix.lower() in SOURCE_SUFFIXES], []
        return [], ["compilation database not found"]
    sources = compdb_sources(compdb)
    selected = [file for file in files if file.suffix.lower() in SOURCE_SUFFIXES]
    present = [file for file in selected if file.resolve() in sources]
    gaps = [f"no compilation database entry: {file}" for file in selected if file.resolve() not in sources]
    gaps.extend(f"header requires an including translation unit: {file}" for file in files if file.suffix.lower() not in SOURCE_SUFFIXES)
    return present, gaps


def clang_tidy_config(file: Path, root: Path, skill_dir: Path) -> Path:
    for directory in file.parents:
        candidate = directory / ".clang-tidy"
        if candidate.is_file():
            return candidate
        if directory == root:
            break
    return skill_dir / "defaults" / ".clang-tidy"


def record_tidy_output(
    result: CheckResult, process: ProcessResult, root: Path, suppressions: Sequence[dict], timeout_s: float,
    *, exclude_dirs: Sequence[str] = (), selected_rel: set[str] | None = None, line_cache: dict | None = None,
    severity_overrides: Sequence[dict] = (),
) -> None:
    output = process.stdout + "\n" + process.stderr
    records, unparsed = _parse_clang_tidy_records(output, root, "correctness")
    raw_error = any(issue.severity == "error" for issue, _ in records)
    context_errors = [issue for issue, _ in records if is_context_error(issue)]
    if context_errors:
        result.status = ERROR
        result.reason = "compilation context is incomplete: " + context_errors[0].message
    excluded = 0
    selected = selected_rel or set()
    for issue, aliases in records:
        if not is_context_error(issue) and is_excluded_header_issue(issue, root, exclude_dirs, selected):
            excluded += 1
            continue
        append_issue(
            result, issue, suppressions, root=root, line_cache=line_cache,
            severity_overrides=severity_overrides, rule_aliases=aliases,
        )
    if excluded:
        result.metrics["excluded_header_diagnostics"] = result.metrics.get("excluded_header_diagnostics", 0) + excluded
    fatal_unparsed = [line for line in unparsed if "Error while processing" in line or "Found compiler error" in line]
    if process.timed_out or process.start_error or fatal_unparsed or (unparsed and not raw_error) or (process.exit_code != 0 and not raw_error):
        result.status = ERROR
        result.reason = process.start_error or "; ".join(fatal_unparsed or unparsed) or (f"timeout after {timeout_s}s" if process.timed_out else f"clang-tidy exited {process.exit_code}")


def run_clang_tidy(
    files: Sequence[Path],
    root: Path,
    toolchain: Toolchain,
    config: dict,
    timeout_s: float,
    logs: Path,
    required: bool,
    compdb: Path | None,
    suppressions: Sequence[dict] = (),
    checks_override: str | None = None,
    header_filter: str | None = None,
    exclude_directories: Sequence[str] = (),
    jobs: int = 1,
    driver_cache: dict | None = None,
    severity_overrides: Sequence[dict] = (),
    extra_args_before: Sequence[str] = (),
    extra_args_after: Sequence[str] = (),
) -> CheckResult:
    check_id = "clang-tidy"
    try:
        executable = toolchain.require("clang-tidy")
    except ToolUnavailable as error:
        return unavailable(check_id, "correctness", required, str(error))
    result = CheckResult(check_id, "correctness", PASS, required=required, tool=str(executable))
    if compdb is None:
        result.gaps.append("compilation database not found")
    try:
        selected, gaps = _tidy_files(files, compdb, config.get("allow_without_compdb", False))
    except ValueError as error:
        return unavailable(check_id, "correctness", required, str(error))
    result.gaps.extend(gaps)
    missing_context = [gap for gap in gaps if gap.startswith("no compilation database entry:")]
    if missing_context:
        result.status = ERROR
        result.reason = "; ".join(missing_context)
    if not selected:
        result.status = ERROR if required else SKIP
        result.reason = "; ".join(gaps) or "no C/C++ translation units selected"
        return result

    cache = {} if driver_cache is None else driver_cache
    seen_queries: set[tuple[str, ...]] = set()
    prepared = []
    for file in selected:
        driver_args: list[str] = []
        is_cpp = file.suffix.lower() != ".c"
        query = None
        try:
            if compdb is None:
                key = ("private", is_cpp, ())
                if key not in cache:
                    cache[key] = private_driver_arguments(toolchain, is_cpp, root, [])
                driver_args, query = cache[key]
            else:
                entry = find_compdb_entry(compdb, file)
                if entry is not None:
                    driver_args, query = resolve_entry_driver_arguments(entry, toolchain, is_cpp, Path(entry["directory"]), cache=cache)
        except (ToolUnavailable, ValueError) as error:
            result.status = ERROR
            result.reason = str(error)
            continue
        if query is not None:
            q_key = tuple(str(x) for x in query.get("command", ()))
            if q_key not in seen_queries:
                seen_queries.add(q_key)
                result.metrics.setdefault("driver_queries", []).append(query)
        native_config = clang_tidy_config(file, root, toolchain.skill_dir)
        result.metrics.setdefault("config_files", {})[relative(file, root)] = str(native_config)
        argv = [
            executable,
            "--experimental-custom-checks",
            f"--config-file={native_config}",
            *[f"--extra-arg-before={arg}" for arg in extra_args_before],
            *[f"--extra-arg={arg}" for arg in [*driver_args, *config.get("extra_args", []), *extra_args_after]],
            file,
        ]
        if checks_override:
            argv.insert(1, f"--checks={checks_override}")
        if compdb:
            argv[1:1] = ["-p", str(compdb.parent)]
        else:
            argv.extend(["--", "-std=c++17" if is_cpp else "-std=c11", f"-I{root}", *driver_args])
        if header_filter is not None:
            argv.insert(1, f"--header-filter={header_filter}")
        prepared.append((len(prepared), file, argv))

    environment = toolchain.environment()

    def _run_tidy(item):
        index, file, argv = item
        process = run_process(
            argv,
            cwd=root,
            timeout_s=timeout_s,
            log_path=logs / f"clang-tidy-{index}.log",
            extra_env=environment,
        )
        return index, file, process

    if jobs > 1 and len(prepared) > 1:
        with ThreadPoolExecutor(max_workers=min(jobs, len(prepared))) as pool:
            completed = list(pool.map(_run_tidy, prepared))
    else:
        completed = [_run_tidy(item) for item in prepared]

    exclude_dirs = effective_exclude_dirs(exclude_directories, files, root)
    selected_rel = {relative(file, root).replace("\\", "/") for file in files}
    line_cache: dict[str, list[str] | None] = {}
    for _, file, process in completed:
        result.metrics.setdefault("runs", []).append(_run_logs(process, root))
        result.duration_s += process.duration_s
        result.files.append(relative(file, root))
        record_tidy_output(
            result, process, root, suppressions, timeout_s,
            exclude_dirs=exclude_dirs, selected_rel=selected_rel, line_cache=line_cache,
            severity_overrides=severity_overrides,
        )
    if result.status != ERROR and any(issue.severity == "error" for issue in result.issues):
        result.status = FAIL
    result.command = [str(executable), "<selected translation units>"]
    return result


def run_cyclomatic(
    files: Sequence[Path], root: Path, toolchain: Toolchain, config: dict, timeout_s: float, logs: Path,
    suppressions: Sequence[dict] = (), severity_overrides: Sequence[dict] = (),
) -> CheckResult:
    """Report McCabe CCN separately from clang-tidy's cognitive complexity."""
    required = config.get("required", False)
    private_root = toolchain.skill_dir / "tools" / "python" / "lizard-1.25.0"
    module = private_root / "lizard.py"
    if not module.is_file():
        return unavailable("cyclomatic-complexity", "readability", required, f"private Lizard module missing: {module}")
    bootstrap = (
        "import sys;"
        f"sys.path=[{json.dumps(str(private_root))}]+sys.path[1:];"
        "sys.argv[0]='lizard';"
        "import runpy;"
        "runpy.run_module('lizard',run_name='__main__')"
    )
    argv = [Path(sys.executable), "-c", bootstrap, "--csv", *files]
    process = run_process(argv, cwd=root, timeout_s=timeout_s, log_path=logs / "cyclomatic-complexity.log", extra_env=toolchain.environment())
    policy = config.get("policy", "blocking")
    metric_policies = config.get("metric_policies", {})
    result = CheckResult(
        "cyclomatic-complexity", "readability", PASS, required=required,
        tool=str(module), command=process.command, exit_code=process.exit_code,
        duration_s=process.duration_s, log=process.log, policy=policy,
        files=[relative(file, root) for file in files], metrics={"functions": []},
    )
    if process.timed_out or process.start_error or process.exit_code != 0:
        result.status = ERROR
        result.reason = process.start_error or (f"timeout after {timeout_s}s" if process.timed_out else process.stderr[-1000:] or f"lizard exited {process.exit_code}")
        return result
    raw_issues: list[Issue] = []
    try:
        threshold = int(config.get("ccn_threshold", 30))
        nloc_threshold = int(config.get("nloc_threshold", 100))
        length_threshold = int(config.get("length_threshold", 1000))
        for row in csv.reader(process.stdout.splitlines()):
            if not row:
                continue
            if len(row) != 11:
                raise ValueError(f"unexpected Lizard CSV row: {row}")
            function = {
                "file": relative(row[6], root), "function": row[7], "line": int(row[9]),
                "ccn": int(row[1]), "nloc": int(row[0]), "parameters": int(row[3]), "length": int(row[4]),
            }
            result.metrics["functions"].append(function)
            if function["ccn"] > threshold:
                raw_issues.append(Issue(
                    file=function["file"], line=function["line"], rule="cyclomatic-complexity",
                    message=f"function '{function['function']}' has McCabe CCN {function['ccn']} (threshold {threshold})",
                    severity="warning", dimension="readability",
                ))
            if function["nloc"] > nloc_threshold:
                raw_issues.append(Issue(
                    file=function["file"], line=function["line"], rule="function-nloc",
                    message=f"function '{function['function']}' has NLOC {function['nloc']} (threshold {nloc_threshold})",
                    severity="warning", dimension="readability",
                ))
            if function["length"] > length_threshold:
                raw_issues.append(Issue(
                    file=function["file"], line=function["line"], rule="function-length",
                    message=f"function '{function['function']}' has total length {function['length']} lines (threshold {length_threshold})",
                    severity="warning", dimension="readability",
                ))
    except (ValueError, IndexError) as error:
        result.status = ERROR
        result.reason = f"cannot parse Lizard CSV: {error}"
        return result
    metric_for_rule = {"cyclomatic-complexity": "ccn", "function-nloc": "nloc", "function-length": "length"}
    line_cache: dict[str, list[str] | None] = {}
    for issue in raw_issues:
        if metric_policies.get(metric_for_rule[issue.rule], policy) == "blocking":
            issue.severity = "error"
        append_issue(result, issue, suppressions, root=root, line_cache=line_cache, severity_overrides=severity_overrides)
    if any(issue.severity == "error" for issue in result.issues):
        result.status = FAIL
    result.metrics["metric_policies"] = {metric: metric_policies.get(metric, policy) for metric in ("ccn", "nloc", "length")}
    return result


def _format_config(file: Path, root: Path, explicit: str | None) -> Path | None:
    if explicit:
        path = Path(explicit)
        return (path if path.is_absolute() else root / path).resolve()
    current = file.resolve().parent
    root = root.resolve()
    while current.is_relative_to(root):
        for name in (".clang-format", "_clang-format"):
            candidate = current / name
            if candidate.is_file():
                return candidate
        if current == root:
            break
        current = current.parent
    return None


def run_clang_format(
    files: Sequence[Path], root: Path, toolchain: Toolchain, config: dict, timeout_s: float, logs: Path, jobs: int = 1,
    suppressions: Sequence[dict] = (), severity_overrides: Sequence[dict] = (),
) -> CheckResult:
    required = config.get("required", False)
    try:
        executable = toolchain.require("clang-format")
    except ToolUnavailable as error:
        return unavailable("clang-format", "style", required, str(error))
    result = CheckResult("clang-format", "style", PASS, required=required, tool=str(executable))
    missing = []
    tasks = []
    for file in files:
        format_config = _format_config(file, root, config.get("config"))
        if format_config is None or not format_config.is_file():
            missing.append(relative(file, root))
            continue
        style = f"file:{format_config}"
        tasks.append((len(tasks), file, style))

    environment = toolchain.environment()

    def _run_fmt(item):
        index, file, style = item
        process = run_process(
            [executable, "--dry-run", "--Werror", f"--style={style}", file],
            cwd=root, timeout_s=timeout_s,
            log_path=logs / f"clang-format-{index}.log",
            extra_env=environment,
        )
        return index, file, process

    if jobs > 1 and len(tasks) > 1:
        with ThreadPoolExecutor(max_workers=min(jobs, len(tasks))) as pool:
            completed = list(pool.map(_run_fmt, tasks))
    else:
        completed = [_run_fmt(item) for item in tasks]

    line_cache: dict[str, list[str] | None] = {}
    for _, file, process in completed:
        result.metrics.setdefault("runs", []).append(_run_logs(process, root))
        result.duration_s += process.duration_s
        result.files.append(relative(file, root))
        if process.timed_out or process.start_error:
            result.status = ERROR
            result.reason = process.start_error or f"timeout after {timeout_s}s"
        elif process.exit_code == 1 and "-Wclang-format-violations" in (process.stderr or ""):
            append_issue(
                result,
                Issue(file=relative(file, root), rule="clang-format", severity="error", message=process.stderr.strip() or "formatting differs", dimension="style"),
                suppressions,
                root=root,
                line_cache=line_cache,
                severity_overrides=severity_overrides,
            )
        elif process.exit_code != 0:
            result.status = ERROR
            result.reason = process.stderr.strip() or f"clang-format exited {process.exit_code}"
    if result.status == PASS and any(issue.severity == "error" for issue in result.issues):
        result.status = FAIL
    if missing:
        if len(missing) > 2:
            gap_text = f"no .clang-format for {len(missing)} files (e.g. {', '.join(missing[:2])})"
        else:
            gap_text = "no .clang-format for: " + ", ".join(missing)
        result.gaps.append(gap_text)
        if not result.files:
            result.status = ERROR if required else SKIP
            result.reason = result.gaps[-1]
    result.command = [str(executable), "--dry-run", "--Werror"]
    return result


def _expand(value: str, root: Path, output_dir: Path, toolchain: Toolchain) -> str:
    replacements = {"project_root": str(root), "output_dir": str(output_dir), "platform": toolchain.platform, "python": sys.executable, "skill_dir": str(toolchain.skill_dir), "exe_suffix": ".exe" if toolchain.is_windows else ""}
    for key, replacement in replacements.items():
        value = value.replace("{" + key + "}", replacement)
    for name in re.findall(r"\{tool:([A-Za-z0-9_+.-]+)\}", value):
        value = value.replace("{tool:" + name + "}", str(toolchain.require(name)))
    return value


def parse_project_diagnostics(output: str, root: Path) -> list[Issue]:
    document = json.loads(output)
    if not isinstance(document, dict) or set(document) != {"issues"} or not isinstance(document["issues"], list):
        raise ValueError("project rule output must be an object containing an issues array")
    issues = []
    for item in document["issues"]:
        if not isinstance(item, dict) or set(item) - {"rule", "message", "severity", "file", "line", "column"}:
            raise ValueError("invalid project rule diagnostic fields")
        if any(not isinstance(item.get(key), str) or not item[key].strip() for key in ("rule", "message")):
            raise ValueError("project rule diagnostic requires non-empty rule and message")
        if item.get("severity", "error") not in ("error", "warning", "info"):
            raise ValueError("invalid project rule diagnostic severity")
        if item.get("file") is not None and not isinstance(item["file"], str):
            raise ValueError("project rule diagnostic file must be a string")
        if any(item.get(key) is not None and (type(item[key]) is not int or item[key] < 1) for key in ("line", "column")):
            raise ValueError("project rule diagnostic line/column must be positive integers")
        issue = Issue(**{"severity": "error", **item}, dimension="project_rules")
        if issue.file:
            issue.file = relative(root / issue.file, root)
        issues.append(issue)
    return issues


def record_project_rule_output(
    result: CheckResult, process: ProcessResult, root: Path, suppressions: Sequence[dict],
    severity_overrides: Sequence[dict] = (),
) -> None:
    if process.exit_code not in (0, 1) or SANITIZER_ERROR.search(process.stdout + "\n" + process.stderr):
        result.status = ERROR
        result.reason = f"project rule checker failed (exit {process.exit_code}); see log"
        return
    try:
        issues = parse_project_diagnostics(process.stdout, root)
        if process.exit_code == 1 and not any(issue.severity == "error" for issue in issues):
            raise ValueError("project rule exit 1 requires an error diagnostic")
        line_cache: dict[str, list[str] | None] = {}
        for issue in issues:
            append_issue(result, issue, suppressions, root=root, line_cache=line_cache, severity_overrides=severity_overrides)
        if any(issue.severity == "error" for issue in result.issues):
            result.status = FAIL
    except (TypeError, ValueError) as error:
        result.status = ERROR
        result.reason = f"invalid project rule output: {error}"


def run_project_command(
    spec: dict, root: Path, output_dir: Path, toolchain: Toolchain, default_timeout: float,
    files: Sequence[Path] = (), suppressions: Sequence[dict] = (),
    severity_overrides: Sequence[dict] = (),
) -> CheckResult:
    check_id = spec.get("id", "command")
    kind = spec.get("kind", "test")
    dimension = "project_rules" if kind == "project_rule" else "correctness"
    required = spec.get("required", True)
    try:
        raw_argv = spec["argv"]
        if not isinstance(raw_argv, list) or not raw_argv:
            raise ValueError("argv must be a non-empty array")
        argv = []
        for part in raw_argv:
            if part == "{files}":
                argv.extend(str(file) for file in files)
            else:
                argv.append(_expand(str(part), root, output_dir, toolchain))
        if not argv or not Path(argv[0]).is_absolute():
            raise ValueError(f"command executable must be absolute or use {{tool:name}}/{{python}}: {argv[:1]}")
        cwd = (_expand(str(spec.get("cwd", ".")), root, output_dir, toolchain))
        cwd_path = (root / cwd).resolve() if not Path(cwd).is_absolute() else Path(cwd).resolve()
        if not cwd_path.is_relative_to(root.resolve()) and not cwd_path.is_relative_to(output_dir.resolve()):
            raise ValueError("command cwd must stay inside project root or its dedicated output directory")
        environment = toolchain.environment()
        for key, value in spec.get("env", {}).items():
            environment[key] = _expand(str(value), root, output_dir, toolchain)
    except (KeyError, ValueError, ToolUnavailable) as error:
        return unavailable(check_id, dimension, required, str(error))
    timeout_s = float(spec.get("timeout_s", default_timeout))
    process = run_process(argv, cwd=cwd_path, timeout_s=timeout_s, log_path=output_dir / "logs" / f"{check_id}.log", extra_env=environment)
    result = CheckResult(
        check_id, dimension, PASS, required=required, command=process.command,
        exit_code=process.exit_code, duration_s=process.duration_s, log=process.log,
        metrics={"kind": kind, "evidence": spec.get("evidence", []), "requirements": spec.get("requirements", [])},
    )
    output = process.stdout + "\n" + process.stderr
    if process.timed_out or process.start_error:
        result.status = ERROR
        result.reason = process.start_error or f"timeout after {timeout_s}s"
    elif kind == "project_rule":
        record_project_rule_output(result, process, root, suppressions, severity_overrides)
    elif process.exit_code != 0 or SANITIZER_ERROR.search(output):
        result.status = FAIL
        result.reason = f"command exited {process.exit_code}" if process.exit_code else "sanitizer diagnostic with zero exit code"
        result.issues.append(Issue(rule=kind, severity="error", message=output[-2000:].strip() or result.reason))
    return result


DEFAULT_COVERAGE_THRESHOLDS = {
    "all": {"lines": 75.0, "branches": 60.0},
    "changed_files": {"lines": 80.0, "branches": 70.0},
}


def _aggregate_coverage(items: Sequence[dict]) -> dict[str, dict[str, float | int]]:
    line_covered = sum(int(item["lines"].get("covered", 0)) for item in items)
    line_count = sum(int(item["lines"].get("count", 0)) for item in items)
    branch_covered = sum(int(item["branches"].get("covered", 0)) for item in items)
    branch_count = sum(int(item["branches"].get("count", 0)) for item in items)
    return {
        "lines": {
            "covered": line_covered,
            "count": line_count,
            "percent": round((line_covered / line_count) * 100.0, 2) if line_count else 0.0,
        },
        "branches": {
            "covered": branch_covered,
            "count": branch_count,
            "percent": round((branch_covered / branch_count) * 100.0, 2) if branch_count else 0.0,
        },
    }


def _merge_coverage_thresholds(raw: object) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return DEFAULT_COVERAGE_THRESHOLDS
    merged: dict = {}
    for scope in ("all", "changed_files"):
        if scope not in raw:
            merged[scope] = dict(DEFAULT_COVERAGE_THRESHOLDS[scope])
        elif raw[scope] is None:
            merged[scope] = None
        else:
            base = dict(DEFAULT_COVERAGE_THRESHOLDS[scope])
            base.update(raw[scope])
            merged[scope] = base
    return merged


def _check_coverage_threshold(
    result: CheckResult,
    scope_label: str,
    agg: dict[str, dict[str, float | int]],
    limits: dict | None,
) -> None:
    if not isinstance(limits, dict):
        return
    min_lines = limits.get("lines")
    min_branches = limits.get("branches")
    line_covered = int(agg["lines"]["covered"])
    line_count = int(agg["lines"]["count"])
    branch_covered = int(agg["branches"]["covered"])
    branch_count = int(agg["branches"]["count"])
    if min_lines is not None:
        if line_count == 0:
            result.gaps.append(f"{scope_label} coverage has 0 executable lines; line threshold {min_lines}% not verified")
            result.status = ERROR
            result.reason = result.reason or f"{scope_label} coverage has 0 executable lines"
        elif Fraction(line_covered * 100, line_count) < Fraction(str(min_lines)):
            result.issues.append(Issue(
                rule=f"coverage-{scope_label}-lines",
                severity="error",
                dimension="sufficiency",
                message=(
                    f"{scope_label} line coverage {agg['lines']['percent']:.2f}% "
                    f"({line_covered}/{line_count}) is below threshold {float(min_lines):.1f}%"
                ),
            ))
    if min_branches is not None:
        if branch_count == 0:
            if line_count > 0:
                result.metrics.setdefault("na_scopes", []).append(f"{scope_label}:branches")
        elif Fraction(branch_covered * 100, branch_count) < Fraction(str(min_branches)):
            result.issues.append(Issue(
                rule=f"coverage-{scope_label}-branches",
                severity="error",
                dimension="sufficiency",
                message=(
                    f"{scope_label} branch coverage {agg['branches']['percent']:.2f}% "
                    f"({branch_covered}/{branch_count}) is below threshold {float(min_branches):.1f}%"
                ),
            ))


def run_coverage(
    config: dict,
    root: Path,
    output_dir: Path,
    toolchain: Toolchain,
    timeout_s: float,
    *,
    changed_files: Sequence[str] = (),
    exclude_directories: Sequence[str] = (),
) -> CheckResult:
    required = config.get("required", True)
    check_id = config.get("id", "llvm-cov")
    try:
        profdata_tool = toolchain.require("llvm-profdata")
        cov_tool = toolchain.require("llvm-cov")
        binary = Path(_expand(config["binary"], root, output_dir, toolchain))
        binary = binary if binary.is_absolute() else root / binary
        patterns = config.get("profraw", [])
        inputs = []
        for pattern in patterns:
            expanded = _expand(pattern, root, output_dir, toolchain)
            path = Path(expanded)
            inputs.extend(glob.glob(expanded, recursive=True) if path.is_absolute() else root.glob(expanded))
        inputs = sorted(set(Path(item).resolve() for item in inputs if Path(item).is_file()))
        if not inputs:
            raise ValueError("no .profraw files matched")
        if not binary.is_file():
            raise ValueError(f"coverage executable not found: {binary}")
        profdata = Path(_expand(config.get("profdata", str(output_dir / "default.profdata")), root, output_dir, toolchain))
        profdata = profdata if profdata.is_absolute() else root / profdata
    except (KeyError, ValueError, ToolUnavailable) as error:
        return unavailable(check_id, "sufficiency", required, str(error))
    merge = run_process([profdata_tool, "merge", "-sparse", "-o", profdata, *inputs], cwd=root, timeout_s=timeout_s, log_path=output_dir / "logs" / "llvm-profdata.log", extra_env=toolchain.environment())
    if merge.exit_code != 0 or merge.start_error or merge.timed_out:
        result = unavailable(check_id, "sufficiency", required, merge.start_error or merge.stderr.strip() or "profile merge failed")
        result.command = merge.command
        result.log = merge.log
        return result
    sources = [_expand(source, root, output_dir, toolchain) for source in config.get("sources", [])]
    export_path = output_dir / "coverage-export.json"
    export = run_process([cov_tool, "export", "--summary-only", "-instr-profile", str(profdata), str(binary), *sources], cwd=root, timeout_s=timeout_s, log_path=output_dir / "logs" / "llvm-cov-export.log", extra_env=toolchain.environment())
    if export.exit_code != 0 or export.start_error or export.timed_out:
        result = unavailable(check_id, "sufficiency", required, export.start_error or export.stderr.strip() or "coverage export failed")
        result.command = export.command
        result.log = export.log
        return result
    export_path.write_text(export.stdout, encoding="utf-8")
    show = run_process([cov_tool, "show", "--show-branches=count", "--show-line-counts-or-regions", "-instr-profile", str(profdata), str(binary)], cwd=root, timeout_s=timeout_s, log_path=output_dir / "logs" / "llvm-cov-show.log", extra_env=toolchain.environment())
    show_path = output_dir / "coverage-show.txt"
    show_path.write_text(show.stdout + show.stderr, encoding="utf-8")
    show_diagnostic = re.search(r"(?i)(?:\berror\b|file not found|no such file or directory)", show.stderr)
    if show.timed_out or show.start_error or show.exit_code != 0 or not show.stdout.strip() or show_diagnostic:
        reason = show.start_error or (f"timeout after {timeout_s}s" if show.timed_out else show.stderr.strip() or "llvm-cov show produced no detailed report")
        return CheckResult(
            check_id, "sufficiency", ERROR, required=required, tool=str(cov_tool),
            command=show.command, exit_code=show.exit_code, duration_s=show.duration_s,
            log=show.log, reason=reason,
            gaps=[f"detailed llvm-cov show report unavailable: {reason}"],
        )
    result = CheckResult(
        check_id, "sufficiency", PASS, required=required, tool=str(cov_tool), command=export.command, log=str(show_path),
        metrics={"kind": "coverage", "gate_mode": "current", "profile": str(profdata), "export": str(export_path), "requested_sources": sources, "files": []},
    )
    exclude_patterns = [p.strip().replace("\\", "/").strip("/") for p in exclude_directories if p.strip() and p.strip("/") != ".git"]
    try:
        document = json.loads(export.stdout)
        data = document.get("data", [])
        raw_files = data[0].get("files", []) if data else []
        if not raw_files and data:
            raw_files = [{"filename": "totals", "summary": data[0].get("totals", {})}]
        seen_files: set[str] = set()
        for file_entry in raw_files:
            summary = file_entry.get("summary", {})
            lines = summary.get("lines", {})
            branches = summary.get("branches", {})
            rel_name = relative(file_entry.get("filename", "totals"), root).replace("\\", "/")
            if rel_name in seen_files:
                continue
            if any(rel_name == pat or rel_name.startswith(pat + "/") for pat in exclude_patterns):
                continue
            seen_files.add(rel_name)
            item = {"file": rel_name, "lines": lines, "branches": branches}
            for name, values in (("line", lines), ("branch", branches)):
                count = int(values.get("count", 0))
                covered = int(values.get("covered", 0))
                if count < 0 or covered < 0 or covered > count:
                    raise ValueError(f"invalid {name} coverage counts ({covered}/{count}) for {rel_name}")
            result.metrics["files"].append(item)
            for name, values in (("line", lines), ("branch", branches)):
                count = values.get("count", 0)
                covered = values.get("covered", 0)
                if count and covered < count:
                    result.gaps.append(f"{item['file']}: {covered}/{count} {name}s covered; see {show_path}")
    except (ValueError, KeyError, IndexError, TypeError) as error:
        return unavailable(check_id, "sufficiency", required, f"cannot parse coverage JSON: {error}")

    thresholds = _merge_coverage_thresholds(config["thresholds"]) if "thresholds" in config else DEFAULT_COVERAGE_THRESHOLDS
    if thresholds is not None:
        all_agg = _aggregate_coverage(result.metrics["files"])
        result.metrics["totals"] = all_agg
        _check_coverage_threshold(result, "all", all_agg, thresholds.get("all"))
        if changed_files and thresholds.get("changed_files"):
            expected_changed = sorted({
                f.replace("\\", "/") for f in changed_files
                if Path(f).suffix.lower() in SOURCE_SUFFIXES
                and (root / f).is_file()
                and not any(f.replace("\\", "/") == pat or f.replace("\\", "/").startswith(pat + "/") for pat in exclude_patterns)
            })
            if expected_changed:
                exported_by_name = {item["file"]: item for item in result.metrics["files"]}
                missing_changed = [f for f in expected_changed if f not in exported_by_name]
                if missing_changed:
                    msg = "changed source(s) missing from coverage report: " + ", ".join(missing_changed)
                    result.gaps.append(msg)
                    result.status = ERROR
                    result.reason = result.reason or msg
                changed_items = [exported_by_name[f] for f in expected_changed if f in exported_by_name]
                if changed_items:
                    changed_agg = _aggregate_coverage(changed_items)
                    result.metrics["changed_totals"] = changed_agg
                    _check_coverage_threshold(result, "changed_files", changed_agg, thresholds.get("changed_files"))
        if result.status == PASS and result.issues:
            result.status = FAIL
    return result

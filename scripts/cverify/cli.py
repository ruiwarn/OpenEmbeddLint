"""Command-line orchestration for project-independent C/C++ verification."""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import __version__

from .checks import (
    clang_tidy_config,
    run_clang_format,
    run_clang_tidy,
    run_cppcheck,
    run_coverage,
    run_cyclomatic,
    run_project_command,
)
from .compilation import HEADER_SUFFIXES, SOURCE_SUFFIXES, locate_compdb
from .compiler import (
    default_compiler_severity_overrides,
    run_libclang_ast_checks,
    run_strict_clang_syntax,
    strict_clang_extra_args,
    strict_clang_tidy_check_globs,
)
from .execution import ERROR, FAIL, PASS, SKIP, CheckResult, ToolUnavailable, Toolchain, run_process
from .policy import evaluate_policy_guard, parse_json_strict
from .report import SCHEMA_VERSION, dump_report_json, exit_code, full_document, render
from .stack import run_stack_usage
from .targets import TargetSpec, discover_project, files_for_target, resolve_targets
from .incremental.runner import run_incremental
from .incremental.snapshots import checkout_tree, git


SKILL_DIR = Path(__file__).resolve().parents[2]
SUFFIXES = SOURCE_SUFFIXES | HEADER_SUFFIXES
TOOL_NAMES = ("cppcheck", "clang-tidy", "clang-format", "clang", "clang++", "llvm-cov", "llvm-profdata", "llvm-symbolizer", "cmake", "ninja")


class CLIError(RuntimeError):
    pass


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="OpenEmbeddLint: deterministic C/C++ verification with a private toolchain")
    result.add_argument("--version", action="version", version="OpenEmbeddLint " + __version__)
    result.add_argument("--project-root", help="project root; required unless --self-test is used")
    result.add_argument("-f", "--file", action="extend", nargs="+", default=[], help="source/header file; accepts multiple values or repeated -f")
    result.add_argument("-d", "--directory", help="recursively check a directory")
    git_selection = result.add_mutually_exclusive_group()
    git_selection.add_argument("--git-staged", action="store_true", help="verify the index against the baseline (default HEAD)")
    git_selection.add_argument("--git-modified", action="store_true", help="verify tracked worktree changes against the baseline")
    git_selection.add_argument("--git-all", action="store_true", help="also select untracked C/C++ changes")
    result.add_argument("--baseline", help="compare full analysis against this Git commit; Git selectors default to HEAD")
    result.add_argument("--allow-empty", action="store_true", help="allow a valid empty pre-commit selection")
    result.add_argument("--config", help="project configuration; defaults to <root>/.c-verify.json")
    result.add_argument("-p", "--compdb", help="compile_commands.json or its directory; overrides project configuration")
    result.add_argument("--target", action="append", default=[], help="select declared target id(s); repeatable")
    result.add_argument("--discover", action="store_true", help="inspect project compile databases and emit a portable .c-verify.json draft")
    result.add_argument("--strict-clang", action="store_true", help="require strict Clang frontend diagnostics and libclang packed-member escape checks")
    policy_group = result.add_mutually_exclusive_group()
    policy_group.add_argument("--fail-on-policy-change", action="store_true", help="fail when protected policy files or inline suppressions change")
    policy_group.add_argument("--allow-policy-change", action="store_true", help="explicitly allow policy file changes for this run")
    result.add_argument("--policy-base", help="compare protected policy files against this Git ref outside incremental mode")
    result.add_argument("--profile", choices=("quick", "full", "fuzz"), default="quick")
    result.add_argument("--format", choices=("json", "text", "markdown"), default="json")
    result.add_argument("--detail", action="store_true", help="include every diagnostic, command, version and artifact")
    result.add_argument("--actionable", action="store_true", help="include all actionable findings in compact output")
    result.add_argument("--limit", type=int, default=5, help="max findings in compact output (0 for unlimited)")
    result.add_argument("--output-dir", help="artifact parent; a unique run directory is always created")
    result.add_argument("--timeout", type=float, default=180.0, help="default timeout per process in seconds")
    result.add_argument("--jobs", type=int, default=None, help="parallel worker threads for static checks")
    result.add_argument("--no-cache", action="store_true", help="disable incremental baseline scan cache")
    result.add_argument("--checks", help="append native clang-tidy check globs; use -* to replace selection")
    result.add_argument("--header-filter")
    result.add_argument("--severity", choices=("error", "warning", "all"), default="all")
    result.add_argument("--skip-cppcheck", action="store_true")
    misra_group = result.add_mutually_exclusive_group()
    misra_group.add_argument("--misra-c2012", action="store_true", help="force-enable partial MISRA-C:2012 checking through the bundled Cppcheck addon (enabled by default)")
    misra_group.add_argument("--no-misra-c2012", action="store_true", help="disable MISRA-C:2012 checking for this run")
    result.add_argument("--skip-clang-tidy", action="store_true")
    result.add_argument("--skip-format", action="store_true")
    result.add_argument("--skip-cyclomatic", action="store_true")
    result.add_argument("--doctor", action="store_true", help="verify private tools without checking source")
    result.add_argument("--self-test", action="store_true", help="run the skill's own regression tests")
    result.add_argument("--prune-temp", action="store_true", help="remove stale temporary OpenEmbeddLint run directories")
    result.add_argument("--summary", action="store_true", help="legacy alias for the default compact output")
    result.add_argument("-q", "--quiet", action="store_true")
    return result


def merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _schema_type(value, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "null":
        return value is None
    raise CLIError(f"unsupported schema type: {expected}")


def validate_schema(value, schema: dict, path: str, root: dict) -> None:
    """Validate the JSON-Schema features used by config.schema.json without dependencies."""
    if "$ref" in schema:
        reference = schema["$ref"]
        if not reference.startswith("#/"):
            raise CLIError(f"unsupported schema reference: {reference}")
        target = root
        for part in reference[2:].split("/"):
            target = target[part]
        return validate_schema(value, target, path, root)
    if "const" in schema and value != schema["const"]:
        raise CLIError(f"config error at {path}: expected {schema['const']!r}, got {value!r}")
    if "enum" in schema and value not in schema["enum"]:
        raise CLIError(f"config error at {path}: expected one of {schema['enum']!r}, got {value!r}")
    if "type" in schema:
        expected_types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_schema_type(value, expected) for expected in expected_types):
            raise CLIError(f"config error at {path}: expected {expected_types}, got {type(value).__name__}")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                raise CLIError(f"config error at {path}: missing required key {key}")
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key in properties:
                validate_schema(item, properties[key], f"{path}.{key}", root)
            elif additional is False:
                raise CLIError(f"config error at {path}: unknown key {key}")
            elif isinstance(additional, dict):
                validate_schema(item, additional, f"{path}.{key}", root)
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise CLIError(f"config error at {path}: expected at least {schema['minItems']} items")
        if isinstance(schema.get("items"), dict):
            for index, item in enumerate(value):
                validate_schema(item, schema["items"], f"{path}[{index}]", root)
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            raise CLIError(f"config error at {path}: string is too short")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            raise CLIError(f"config error at {path}: {value!r} does not match {schema['pattern']}")
    if _schema_type(value, "number"):
        if not math.isfinite(value):
            raise CLIError(f"config error at {path}: non-finite number {value!r}")
        if "minimum" in schema and value < schema["minimum"]:
            raise CLIError(f"config error at {path}: expected >= {schema['minimum']}, got {value}")
        if "maximum" in schema and value > schema["maximum"]:
            raise CLIError(f"config error at {path}: expected <= {schema['maximum']}, got {value}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            raise CLIError(f"config error at {path}: expected > {schema['exclusiveMinimum']}, got {value}")


def load_config(root: Path, explicit: str | None) -> tuple[dict, list[str]]:
    default_path = SKILL_DIR / "defaults" / "config.json"
    try:
        config = parse_json_strict(default_path.read_text(encoding="utf-8"), str(default_path))
    except (OSError, ValueError) as error:
        raise CLIError(f"cannot load generic defaults: {error}") from error
    sources = [str(default_path)]
    config_paths = []
    project_path = root / ".c-verify.json"
    if project_path.is_file():
        config_paths.append(project_path)
    if explicit:
        explicit_path = Path(explicit).resolve()
        if not explicit_path.is_file():
            raise CLIError(f"project config not found: {explicit_path}")
        config_paths.append(explicit_path)
    unset = object()
    cyclomatic_global = unset
    explicit_metric_policies = {}
    combined_severity_overrides = list(config.get("severity_overrides", []))
    for path in config_paths:
        try:
            override = parse_json_strict(path.read_text(encoding="utf-8"), str(path))
        except (OSError, ValueError) as error:
            raise CLIError(f"cannot load project config {path}: {error}") from error
        if not isinstance(override, dict) or override.get("schema_version") != 2:
            raise CLIError("project config must be an object with schema_version 2")
        if isinstance(override.get("cyclomatic"), dict):
            section = override["cyclomatic"]
            if "policy" in section:
                cyclomatic_global = section["policy"]
            metric_overrides = section.get("metric_policies", {})
            if not isinstance(metric_overrides, dict):
                raise CLIError(f"config error at {path}.cyclomatic.metric_policies: expected object")
            explicit_metric_policies.update(metric_overrides)
        if "severity_overrides" in override:
            if not isinstance(override["severity_overrides"], list):
                raise CLIError(f"config error at {path}.severity_overrides: expected array")
            combined_severity_overrides.extend(copy.deepcopy(override["severity_overrides"]))
        config = merge(config, override)
        sources.append(str(path))
    config["severity_overrides"] = combined_severity_overrides
    if cyclomatic_global is not unset:
        config["cyclomatic"]["metric_policies"] = explicit_metric_policies
    schema = json.loads((SKILL_DIR / "config.schema.json").read_text(encoding="utf-8"))
    validate_schema(config, schema, "config", schema)
    for field_name in ("suppressions", "severity_overrides"):
        for index, entry in enumerate(config.get(field_name, [])):
            pattern = entry.get("line_pattern")
            if pattern is not None:
                try:
                    re.compile(pattern)
                except re.error as error:
                    raise CLIError(f"config error at {field_name}[{index}].line_pattern: {error}") from error
    return config, sources


def inside_root(path: Path, root: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise CLIError(f"selected path escapes project root: {path}")
    return resolved


def excluded(path: Path, root: Path, patterns: list[str]) -> bool:
    relative = path.relative_to(root).as_posix()
    return any(relative == pattern.rstrip("/") or relative.startswith(pattern.rstrip("/") + "/") for pattern in patterns)


def select_files(args: argparse.Namespace, root: Path, config: dict) -> list[Path]:
    files: set[Path] = set()
    for value in args.file:
        path = inside_root(Path(value) if Path(value).is_absolute() else root / value, root)
        if not path.is_file():
            raise CLIError(f"selected file not found: {path}")
        if path.suffix.lower() in SUFFIXES:
            files.add(path)
    if args.directory:
        directory = inside_root(Path(args.directory) if Path(args.directory).is_absolute() else root / args.directory, root)
        if not directory.is_dir():
            raise CLIError(f"selected directory not found: {directory}")
        files.update(path for path in directory.rglob("*") if path.is_file() and path.suffix.lower() in SUFFIXES and not excluded(path, root, config["exclude_directories"]))
    selected = sorted(
        (inside_root(path, root) for path in files if path.is_file() and path.suffix.lower() in SUFFIXES),
        key=lambda path: path.as_posix(),
    )
    if not selected and not args.allow_empty:
        raise CLIError("no C/C++ files selected; use --allow-empty only for a legitimate empty pre-commit scope")
    return selected


def _dir_bytes(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total


_TEMP_MARKER = ".oel-run.json"


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _write_temp_marker(run_dir: Path, *, active: bool) -> None:
    try:
        (run_dir / _TEMP_MARKER).write_text(
            json.dumps({"owner": "openembeddlint", "pid": os.getpid(), "active": active}),
            encoding="utf-8",
        )
    except OSError:
        pass


def _is_owned_finished_temp_run(entry: Path) -> bool:
    marker = entry / _TEMP_MARKER
    if marker.is_file():
        try:
            meta = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(meta, dict):
            return False
        if meta.get("owner") != "openembeddlint" or type(meta.get("pid")) is not int or type(meta.get("active")) is not bool:
            return False
        if meta["active"] and _pid_is_alive(meta["pid"]):
            return False
        return True
    # Legacy OpenEmbeddLint temp dirs created before v3.5.0 must parse as an OpenEmbeddLint report.json
    # whose embedded report_path points back to this exact file.
    report = entry / "report.json"
    if not report.is_file():
        return False
    try:
        if report.stat().st_size > 64 * 1024 * 1024:
            return False
        data = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    host = data.get("host")
    raw_report_path = data.get("report_path")
    if (
        data.get("schema_version") != SCHEMA_VERSION
        or not isinstance(host, dict)
        or not {"system", "machine", "python"}.issubset(host)
        or not isinstance(data.get("tool_platform"), str)
        or not isinstance(data.get("checks"), list)
        or not isinstance(data.get("summary"), dict)
        or not isinstance(raw_report_path, str)
    ):
        return False
    try:
        return Path(raw_report_path).resolve() == report.resolve()
    except OSError:
        return False


def _temp_budget_from_env() -> tuple[int, int]:
    keep_env = os.environ.get("OPENEMBEDDLINT_TEMP_KEEP")
    max_mb_env = os.environ.get("OPENEMBEDDLINT_TEMP_MAX_MB")
    keep_last = int(keep_env) if (keep_env and keep_env.isdigit()) else 5
    max_bytes = int(max_mb_env) * 1024 * 1024 if (max_mb_env and max_mb_env.isdigit()) else 100 * 1024 * 1024
    return keep_last, max_bytes


def prune_temp_runs(
    parent: Path,
    *,
    keep_last: int = 5,
    max_age_days: float = 1.0,
    max_total_bytes: int | None = 100 * 1024 * 1024,
    exclude: set[Path] = frozenset(),
) -> tuple[int, int]:
    """Best-effort removal of stale owned OpenEmbeddLint c-verify-* temp dirs with count, age, and total-byte caps."""
    if not parent.is_dir():
        return 0, 0
    cutoff = time.time() - (max_age_days * 86400.0)
    candidates = []
    for entry in parent.iterdir():
        if not entry.name.startswith("c-verify-") or not entry.is_dir() or entry in exclude:
            continue
        if not _is_owned_finished_temp_run(entry):
            continue
        try:
            candidates.append((entry.stat().st_mtime, entry))
        except OSError:
            continue
    candidates.sort(key=lambda item: item[0], reverse=True)
    pruned, freed, kept_bytes = 0, 0, 0
    for idx, (mtime, entry) in enumerate(candidates):
        size = _dir_bytes(entry)
        within_budget = (
            idx < keep_last
            and mtime >= cutoff
            and (max_total_bytes is None or (kept_bytes + size) <= max_total_bytes)
        )
        if within_budget:
            kept_bytes += size
            continue
        try:
            shutil.rmtree(entry)
            pruned += 1
            freed += size
        except OSError:
            continue
    return pruned, freed


def _slim_default_temp_run(output_dir: Path, document: dict) -> None:
    """Drop redundant sub-reports and parsed intermediate logs inside auto-created temp dirs and clear removed refs."""
    summary = document.get("summary") or {}
    gate = document.get("gate") or {}
    if (
        summary.get("status") == ERROR
        or gate.get("status") in (ERROR, "INCOMPLETE")
        or not summary.get("complete", True)
        or (gate and not gate.get("complete", True))
    ):
        return
    for sub in ("logs", "targets", "baseline", "current"):
        target = output_dir / sub
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
    if isinstance(document.get("compdb"), str) and not Path(document["compdb"]).is_file():
        document["compdb"] = None
    if isinstance(document.get("gate"), dict):
        for ref_key in ("baseline_report", "current_report"):
            raw = document["gate"].get(ref_key)
            if isinstance(raw, str) and not Path(raw).is_file():
                document["gate"].pop(ref_key, None)
    for chk in document.get("checks", ()):
        if not isinstance(chk, dict):
            continue
        if isinstance(chk.get("log"), str) and not Path(chk["log"]).is_file():
            chk["log"] = None
        runs = (chk.get("metrics") or {}).get("runs")
        if isinstance(runs, list):
            for entry in runs:
                if isinstance(entry, dict) and isinstance(entry.get("log"), str) and not Path(entry["log"]).is_file():
                    entry.pop("log", None)


def make_output_dir(value: str | None, root: Path | None = None) -> Path:
    parent = Path(value or tempfile.gettempdir()).resolve()
    if root is not None:
        repository = next((path for path in (root, *root.parents) if (path / ".git").exists()), root)
        if parent.is_relative_to(repository):
            raise CLIError("verification artifacts must be outside the source repository; omit --output-dir or choose an external directory")
    parent.mkdir(parents=True, exist_ok=True)
    created = Path(tempfile.mkdtemp(prefix="run-" if value else "c-verify-", dir=parent))
    if value is None:
        _write_temp_marker(created, active=True)
        keep_last, max_bytes = _temp_budget_from_env()
        prune_temp_runs(parent, keep_last=max(0, keep_last - 1), max_age_days=1.0, max_total_bytes=max_bytes, exclude={created})
    return created


def doctor(toolchain: Toolchain, output_dir: Path) -> list[CheckResult]:
    results = []
    for name in TOOL_NAMES:
        try:
            executable = toolchain.require(name)
        except ToolUnavailable as error:
            results.append(CheckResult(f"tool:{name}", "environment", ERROR, reason=str(error)))
            continue
        process = run_process([executable, "--version"], cwd=output_dir, timeout_s=20, log_path=output_dir / "logs" / f"doctor-{name}.log", extra_env=toolchain.environment())
        status = PASS if process.exit_code == 0 and not process.start_error and not process.timed_out else ERROR
        results.append(CheckResult(
            f"tool:{name}", "environment", status, tool=str(executable), command=process.command,
            exit_code=process.exit_code, duration_s=process.duration_s, log=process.log,
            reason=process.start_error or (process.stderr.strip() if status == ERROR else None),
            metrics={"version": (process.stdout + process.stderr).splitlines()[0] if (process.stdout + process.stderr).splitlines() else ""},
        ))
    try:
        libclang = toolchain.find_libclang()
        if libclang is None:
            results.append(CheckResult("tool:libclang", "environment", ERROR, reason=f"private libclang library missing under {toolchain.root}"))
        else:
            probe = run_process(
                [Path(sys.executable), "-I", "-c", (
                    "import ctypes, sys\n"
                    "lib = ctypes.CDLL(sys.argv[1])\n"
                    "class S(ctypes.Structure):\n"
                    "    _fields_ = [('d', ctypes.c_void_p), ('f', ctypes.c_uint)]\n"
                    "lib.clang_getClangVersion.restype = S\n"
                    "lib.clang_getCString.argtypes = [S]\n"
                    "lib.clang_getCString.restype = ctypes.c_char_p\n"
                    "lib.clang_disposeString.argtypes = [S]\n"
                    "s = lib.clang_getClangVersion()\n"
                    "print(lib.clang_getCString(s).decode('utf-8', 'replace'))\n"
                    "lib.clang_disposeString(s)\n"
                ), str(libclang)],
                cwd=output_dir, timeout_s=20, log_path=output_dir / "logs" / "doctor-libclang.log", extra_env=toolchain.environment(),
            )
            ok = probe.exit_code == 0 and not probe.start_error and not probe.timed_out and bool(probe.stdout.strip())
            results.append(CheckResult(
                "tool:libclang", "environment", PASS if ok else ERROR, tool=str(libclang),
                exit_code=probe.exit_code, duration_s=probe.duration_s, log=probe.log,
                reason=None if ok else (probe.start_error or probe.stderr.strip() or "libclang C API probe failed"),
                metrics={"library": str(libclang), "version": probe.stdout.strip()},
            ))
    except ToolUnavailable as error:
        results.append(CheckResult("tool:libclang", "environment", ERROR, reason=str(error)))
    return results


def requirement_evidence(config: dict, checks: list[CheckResult]) -> tuple[CheckResult | None, list[dict]]:
    if not config["requirements"]:
        return None, []
    by_id = {check.id: check for check in checks}
    evidence = []
    gaps = []
    for requirement in config["requirements"]:
        identifier = requirement.get("id", "requirement")
        command_ids = requirement.get("tests", [])
        statuses = {test: by_id[test].status if test in by_id else "MISSING" for test in command_ids}
        if not command_ids:
            gaps.append(f"{identifier}: no test or manual evidence declared")
        gaps.extend(f"{identifier}: {test}={status}" for test, status in statuses.items() if status != PASS)
        if requirement.get("manual"):
            gaps.append(f"{identifier}: manual/target verification remains: {requirement['manual']}")
        evidence.append({**requirement, "evidence_status": statuses})
    return CheckResult("requirements", "sufficiency", PASS, required=False, gaps=gaps), evidence


def _tag_check_for_target(check: CheckResult, target_id: str) -> CheckResult:
    check.id = f"{check.id}@{target_id}"
    check.metrics["target"] = target_id
    return check


def _run_target_static_checks(
    args: argparse.Namespace,
    root: Path,
    toolchain: Toolchain,
    config: dict,
    files: list[Path],
    compdb: Path | None,
    logs: Path,
    jobs: int,
    driver_cache: dict,
    *,
    target: TargetSpec | None = None,
) -> list[CheckResult]:
    checks: list[CheckResult] = []
    exclude_dirs = config.get("exclude_directories", [])
    severity_overrides = config.get("severity_overrides", [])
    strict_clang = bool(getattr(args, "strict_clang", False))
    comp_diag_cfg = config.get("compiler_diagnostics") or {}
    strict_required = strict_clang or comp_diag_cfg.get("mode") == "required"
    static_cfg = copy.deepcopy(config["static"])
    if target and target.extra_args:
        static_cfg["extra_args"] = [*static_cfg.get("extra_args", []), *target.extra_args]
    tidy_warn_flags = strict_clang_extra_args(config, force=strict_required)
    tidy_extra_before = [] if strict_required else tidy_warn_flags
    tidy_extra_after = tidy_warn_flags if strict_required else []
    tidy_overrides = [*default_compiler_severity_overrides(config, force=strict_required), *severity_overrides]
    diag_checks = strict_clang_tidy_check_globs(config, force=strict_required)
    effective_checks = args.checks
    if diag_checks and not (args.checks and args.checks.strip().startswith("-*")):
        diag_clause = ",".join(diag_checks)
        effective_checks = f"{args.checks},{diag_clause}" if args.checks else diag_clause

    if args.skip_cppcheck:
        checks.append(CheckResult("cppcheck", "correctness", SKIP, required=False, reason="skipped by command line"))
    else:
        checks.append(run_cppcheck(
            files, root, toolchain, static_cfg, args.timeout, logs, True, compdb, config["suppressions"],
            exclude_directories=exclude_dirs, jobs=jobs, driver_cache=driver_cache,
            severity_overrides=severity_overrides,
        ))
    tidy_required = args.profile == "full" or compdb is not None or any(clang_tidy_config(file, root, SKILL_DIR).is_relative_to(root) for file in files)
    if args.skip_clang_tidy:
        checks.append(CheckResult("clang-tidy", "correctness", SKIP, required=False, reason="skipped by command line"))
        if strict_required:
            checks.append(run_strict_clang_syntax(
                files, root, toolchain, {**config, "static": static_cfg}, args.timeout, logs, compdb,
                config["suppressions"], severity_overrides, exclude_directories=exclude_dirs,
                jobs=jobs, driver_cache=driver_cache,
            ))
    else:
        checks.append(run_clang_tidy(
            files, root, toolchain, static_cfg, args.timeout, logs, tidy_required, compdb, config["suppressions"], effective_checks, args.header_filter,
            exclude_directories=exclude_dirs, jobs=jobs, driver_cache=driver_cache,
            severity_overrides=tidy_overrides, extra_args_before=tidy_extra_before, extra_args_after=tidy_extra_after,
        ))
    state_cfg = config.get("state_design") or {}
    run_packed = (not args.skip_clang_tidy) or strict_required
    run_state = bool(state_cfg.get("enabled", True))
    if run_packed or run_state:
        packed_res, state_res = run_libclang_ast_checks(
            files, root, toolchain, {**config, "static": static_cfg}, args.timeout, logs, compdb,
            config["suppressions"], severity_overrides, exclude_directories=exclude_dirs,
            jobs=jobs, driver_cache=driver_cache, force_required=strict_required,
            run_packed=run_packed, run_state=run_state,
        )
        if run_packed and (packed_res.status != SKIP or strict_required):
            checks.append(packed_res)
        if run_state and (state_res.status != SKIP or bool(state_cfg.get("required", False))):
            checks.append(state_res)
    if target is not None:
        return [_tag_check_for_target(c, target.id) for c in checks]
    return checks


def execute_checks(
    args: argparse.Namespace,
    root: Path,
    toolchain: Toolchain,
    config: dict,
    files: list[Path],
    compdb: Path | None,
    output_dir: Path,
    *,
    targets: Sequence[TargetSpec] | None = None,
    changed_files: Sequence[str] = (),
) -> list[CheckResult]:
    logs = output_dir / "logs"
    checks: list[CheckResult] = []
    jobs = getattr(args, "jobs", None)
    if jobs is None:
        jobs = min(4, os.cpu_count() or 1)
    driver_cache = getattr(args, "_driver_cache", None)
    if driver_cache is None:
        driver_cache = {}
    exclude_dirs = config.get("exclude_directories", [])
    severity_overrides = config.get("severity_overrides", [])
    if args.profile != "fuzz" and not files:
        checks.append(CheckResult("source-scope", "environment", SKIP, required=False, reason="no selected files exist in this snapshot"))
    if args.profile != "fuzz" and files:
        active_targets = list(targets) if targets else []
        if len(active_targets) > 1 or (len(active_targets) == 1 and not active_targets[0].is_implicit_default):
            covered_sources: set[Path] = set()
            for target in active_targets:
                t_files = files_for_target(files, root, target)
                if not t_files:
                    continue
                covered_sources.update(f.resolve() for f in t_files if f.suffix.lower() in SOURCE_SUFFIXES)
                checks.extend(_run_target_static_checks(
                    args, root, toolchain, config, t_files, target.compdb,
                    logs / f"target-{target.id}", jobs, driver_cache, target=target,
                ))
            uncovered = [
                f.resolve().relative_to(root.resolve()).as_posix()
                for f in files
                if f.suffix.lower() in SOURCE_SUFFIXES and f.resolve() not in covered_sources
            ]
            if uncovered:
                checks.append(CheckResult(
                    "target-scope", "environment", ERROR, required=True,
                    reason="selected source(s) not covered by any target compilation database: " + ", ".join(uncovered),
                ))
        else:
            single_db = active_targets[0].compdb if active_targets else compdb
            checks.extend(_run_target_static_checks(
                args, root, toolchain, config, files, single_db, logs, jobs, driver_cache,
            ))
        if config["format"]["enabled"] and not args.skip_format:
            checks.append(run_clang_format(
                files, root, toolchain, config["format"], args.timeout, logs, jobs=jobs,
                suppressions=config["suppressions"], severity_overrides=severity_overrides,
            ))
        if config["cyclomatic"]["enabled"] and not args.skip_cyclomatic:
            checks.append(run_cyclomatic(
                files, root, toolchain, config["cyclomatic"], args.timeout, logs,
                suppressions=config["suppressions"], severity_overrides=severity_overrides,
            ))
    if args.profile != "fuzz":
        checks.extend(
            run_project_command(spec, root, output_dir, toolchain, args.timeout, files, config["suppressions"], severity_overrides)
            for spec in config["commands"] if spec["kind"] == "project_rule"
        )
    if args.profile == "full":
        commands = [spec for spec in config["commands"] if spec["kind"] != "project_rule"]
        checks.extend(run_project_command(spec, root, output_dir, toolchain, args.timeout) for spec in commands)
        if not any(spec["kind"] == "test" for spec in commands):
            checks.append(CheckResult("project-tests", "correctness", SKIP, required=True, reason="no test commands configured"))
        if config["coverage"]:
            checks.append(run_coverage(
                config["coverage"], root, output_dir, toolchain, args.timeout,
                changed_files=changed_files, exclude_directories=exclude_dirs,
            ))
        else:
            checks.append(CheckResult("llvm-cov", "sufficiency", SKIP, required=True, reason="coverage not configured"))
    if args.profile != "fuzz":
        active_targets = list(targets) if targets else []
        for target in active_targets:
            if isinstance(target.stack_usage, dict) and target.stack_usage.get("enabled"):
                checks.append(run_stack_usage(
                    target.stack_usage, root, output_dir=output_dir, suppressions=config["suppressions"],
                    severity_overrides=severity_overrides,
                    check_id=f"stack-usage@{target.id}", target_id=target.id,
                ))
        if isinstance(config.get("stack_usage"), dict) and config["stack_usage"].get("enabled"):
            checks.append(run_stack_usage(
                config["stack_usage"], root, output_dir=output_dir, suppressions=config["suppressions"],
                severity_overrides=severity_overrides,
            ))
    if args.profile == "fuzz":
        if config["fuzz"]:
            checks.extend(run_project_command(spec, root, output_dir, toolchain, args.timeout) for spec in config["fuzz"])
        else:
            checks.append(CheckResult("libFuzzer", "correctness", SKIP, required=True, reason="no fuzz targets configured"))
    return checks


def project_report(
    args, root, toolchain, config, files, compdb, output_dir, sources,
    *, targets: Sequence[TargetSpec] | None = None, changed_files: Sequence[str] = (),
):
    if args.misra_c2012 and args.profile == "fuzz":
        raise CLIError("MISRA-C:2012 is a quick/full check; run fuzz verification separately")
    if args.misra_c2012 and args.skip_cppcheck:
        raise CLIError("MISRA-C:2012 requires Cppcheck; remove --skip-cppcheck")
    if args.misra_c2012:
        config = merge(config, {"static": {"misra_c2012": True}})
    elif getattr(args, "no_misra_c2012", False):
        config = merge(config, {"static": {"misra_c2012": False}})
    policy_base = getattr(args, "policy_base", None)
    is_incremental = bool(args.baseline or args.git_staged or args.git_modified or args.git_all)
    if policy_base and is_incremental:
        raise CLIError("--policy-base cannot be combined with incremental Git selectors; use --baseline <ref>")
    if getattr(args, "fail_on_policy_change", False) and not is_incremental and not policy_base:
        raise CLIError("--fail-on-policy-change outside incremental mode requires --policy-base <ref>")
    policy_check = None
    if policy_base and not is_incremental:
        with tempfile.TemporaryDirectory(prefix="policy-base-", dir=output_dir) as tmpdir:
            base_tree = Path(tmpdir) / "before"
            base_sha = git(root, "rev-parse", "--verify", "--end-of-options", policy_base + "^{commit}", timeout=args.timeout).decode().strip()
            checkout_tree(root, base_tree, Path(tmpdir) / "base.index", ref=base_sha, timeout=args.timeout)
            rel_files = [path.relative_to(root).as_posix() for path in files]
            policy_check = evaluate_policy_guard(
                base_tree, root, rel_files, {}, config,
                cli_fail=bool(getattr(args, "fail_on_policy_change", False)),
                cli_allow=bool(getattr(args, "allow_policy_change", False)),
                explicit_config=args.config,
            )
    if policy_check is not None and policy_check.status in (FAIL, ERROR):
        # Short-circuit before running candidate project commands, coverage, stack, or fuzz
        checks = [policy_check]
    else:
        checks = execute_checks(args, root, toolchain, config, files, compdb, output_dir, targets=targets, changed_files=changed_files)
        if policy_check is not None:
            checks.insert(0, policy_check)
    requirement_check, requirements = requirement_evidence(config, checks)
    if requirement_check:
        checks.append(requirement_check)
    if args.profile == "full" and not requirements:
        checks.append(CheckResult("acceptance", "sufficiency", PASS, required=False, gaps=["no acceptance requirements declared; business correctness is not established"]))
    if not args.profile == "fuzz":
        checks.append(CheckResult("maintainability-review", "maintainability", SKIP, required=False, reason="agent must inspect implementations, public contracts and callers; see references/quality-review.md"))
    if args.severity != "all":
        for check in checks:
            check.issues = [issue for issue in check.issues if issue.severity == "error" or (args.severity == "warning" and issue.severity in ("error", "warning"))]
    context = {
        "profile": args.profile,
        "project_root": str(root),
        "tool_platform": toolchain.platform,
        "tool_root": str(toolchain.root),
        "config_sources": sources,
        "compdb": str(compdb) if compdb else None,
        "selected_files": [path.relative_to(root).as_posix() for path in files],
        "report_path": str(output_dir / "report.json"),
    }
    if targets and (len(targets) > 1 or not targets[0].is_implicit_default):
        context["targets"] = [t.id for t in targets]
    document = full_document(context, checks, requirements)
    output_dir.mkdir(parents=True, exist_ok=True)
    Path(document["report_path"]).write_text(dump_report_json(document), encoding="utf-8")
    return document


def run(args: argparse.Namespace) -> tuple[dict, int]:
    if getattr(args, "jobs", None) is not None and args.jobs < 1:
        raise CLIError("--jobs must be >= 1")
    if getattr(args, "limit", 5) < 0:
        raise CLIError("--limit must be >= 0")
    if getattr(args, "prune_temp", False):
        pruned, freed = prune_temp_runs(Path(tempfile.gettempdir()).resolve(), keep_last=0, max_age_days=0.0)
        return {"schema_version": SCHEMA_VERSION, "status": PASS, "complete": True, "pruned_dirs": pruned, "freed_bytes": freed}, 0
    root = Path(args.project_root).resolve() if args.project_root else None
    if not (args.doctor or args.self_test):
        if root is None:
            raise CLIError("--project-root is required")
        if not root.is_dir():
            raise CLIError(f"project root is not a directory: {root}")
    if getattr(args, "discover", False):
        if root is None:
            raise CLIError("--project-root is required")
        if not root.is_dir():
            raise CLIError(f"project root is not a directory: {root}")
        return discover_project(root), 0
    output_dir = make_output_dir(args.output_dir, root)
    toolchain = Toolchain(SKILL_DIR)
    try:
        if args.doctor:
            checks = doctor(toolchain, output_dir)
            context = {"profile": "doctor", "tool_platform": toolchain.platform, "tool_root": str(toolchain.root), "report_path": str(output_dir / "report.json")}
            document = full_document(context, checks, [])
        elif args.self_test:
            process = run_process([Path(sys.executable), "-m", "unittest", "discover", "-s", SKILL_DIR / "tests", "-v"], cwd=SKILL_DIR, timeout_s=max(args.timeout, 600), log_path=output_dir / "logs" / "self-test.log", extra_env=toolchain.environment())
            output = process.stdout + process.stderr
            ran_match = re.search(r"Ran (\d+) tests?", output)
            tests_run = int(ran_match.group(1)) if ran_match else 0
            skipped_match = re.search(r"skipped=(\d+)", output)
            tests_skipped = int(skipped_match.group(1)) if skipped_match else 0
            if process.exit_code != 0:
                status = "FAIL"
            elif tests_skipped:
                status = SKIP
            elif tests_run == 0 or process.start_error or process.timed_out:
                status = ERROR
            else:
                status = PASS
            check = CheckResult("self-test", "correctness", status, command=process.command, exit_code=process.exit_code, duration_s=process.duration_s, log=process.log, metrics={"tests_run": tests_run, "tests_skipped": tests_skipped, "output_tail": output[-1000:]})
            if process.exit_code != 0:
                check.reason = output[-2000:]
            elif tests_skipped:
                check.reason = f"{tests_skipped} required runtime/self checks were skipped"
            elif status == ERROR:
                check.reason = process.start_error or "no self-tests ran or the process timed out"
            document = full_document({"profile": "self-test", "tool_platform": toolchain.platform, "report_path": str(output_dir / "report.json")}, [check], [])
        else:
            if args.baseline or args.git_staged or args.git_modified or args.git_all:
                document = run_incremental(args, root, toolchain, output_dir, load_config, project_report)
            else:
                config, sources = load_config(root, args.config)
                files = select_files(args, root, config)
                targets = resolve_targets(root, config, args.compdb, getattr(args, "target", ()), output_dir)
                primary_db = targets[0].compdb if len(targets) == 1 else None
                document = project_report(args, root, toolchain, config, files, primary_db, output_dir, sources, targets=targets)
        report_path = Path(document["report_path"])
        if args.output_dir is None and not args.detail:
            _slim_default_temp_run(output_dir, document)
        report_path.write_text(dump_report_json(document), encoding="utf-8")
    finally:
        if args.output_dir is None:
            _write_temp_marker(output_dir, active=False)
            keep_last, max_bytes = _temp_budget_from_env()
            current_bytes = _dir_bytes(output_dir)
            # Preserve the active run's report.json so the returned report_path remains readable;
            # if the current run alone exceeds max_bytes, negative remaining budget prunes every prior owned dir.
            prune_temp_runs(
                output_dir.parent,
                keep_last=max(0, keep_last - 1),
                max_age_days=1.0,
                max_total_bytes=max_bytes - current_bytes,
                exclude={output_dir},
            )
    return document, exit_code(document.get("gate", document["summary"]))


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    try:
        document, status = run(args)
    except (CLIError, ToolUnavailable, ValueError, OSError, subprocess.TimeoutExpired) as error:
        document = {"schema_version": SCHEMA_VERSION, "status": ERROR, "complete": False, "reason": str(error)}
        status = 2
        output = json.dumps(document, ensure_ascii=False, indent=2 if args.detail else None, separators=None if args.detail else (",", ":"))
        if not args.quiet:
            print(output)
        return status
    if not args.quiet:
        if "checks" not in document:
            if getattr(args, "discover", False) and args.format == "text":
                lines = [f"Discover | root={document['project_root']}"]
                if document.get("existing_policies"):
                    lines.append("policies: " + ", ".join(document["existing_policies"][:5]))
                dbs = document.get("compile_databases", [])
                shown_dbs = dbs if args.detail else dbs[:3]
                for db in shown_dbs:
                    if db.get("valid"):
                        grps = ", ".join(f"{g['id']}({g['entries']})" for g in db.get("detected_groups", []))
                        lines.append(f"compdb: {db['path']} ({db['entries']} entries, mixed={db['mixed_targets']}) -> {grps}")
                    else:
                        lines.append(f"compdb: {db['path']} (invalid: {db.get('error')})")
                if not args.detail and len(dbs) > 3:
                    lines.append(f"compdb_omitted: {len(dbs) - 3} (pass --detail to list all)")
                if document.get("stack_usage_files"):
                    lines.append("stack_usage (.su): " + ", ".join(f"{k}:{v}" for k, v in document["stack_usage_files"].items()))
                lines.append("suggested .c-verify.json:")
                lines.append(json.dumps(document["suggested_config"], ensure_ascii=False, indent=2))
                print("\n".join(lines))
            else:
                print(json.dumps(document, ensure_ascii=False, indent=2 if args.detail else None, separators=None if args.detail else (",", ":")))
        else:
            limit = 0 if getattr(args, "actionable", False) else getattr(args, "limit", 5)
            print(render(document, args.format, args.detail, limit=limit))
    return status

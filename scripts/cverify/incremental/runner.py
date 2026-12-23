import copy
import glob
import hashlib
import json
import os
import re
import tempfile
import types
from pathlib import Path

from .. import __version__
from ..checks import run_clang_format, run_coverage, run_cyclomatic, run_project_command
from ..compilation import HEADER_SUFFIXES, SOURCE_SUFFIXES, compilation_entries, locate_compdb
from ..execution import ERROR, FAIL, PASS, SKIP, CheckResult
from ..installation import cache_directory, misra_rule_texts
from ..policy import evaluate_policy_guard
from ..report import dump_report_json, full_document, summarize
from ..stack import run_stack_usage
from ..targets import TargetSpec, files_for_target, resolve_targets
from .attribution import compare_reports
from .context import including_units, input_digest, remap_config, remap_database, validate_compilation_scope
from .snapshots import POLICY_FILES, capture, file_digest, git, safe_path, synchronize_policy

BUILD_INPUT_NAMES = {
    "compile_commands.json", "CMakeLists.txt", "CMakeCache.txt", "CMakePresets.json", "CMakeUserPresets.json",
    "Makefile", "GNUmakefile", "makefile", "Makefile.am", "Makefile.in",
    "meson.build", "meson_options.txt", "build.ninja", "rules.ninja",
    "Kconfig", "SConstruct", "SConscript", "conanfile.txt", "conanfile.py",
    "configure", "configure.ac", "configure.in",
}
BUILD_INPUT_SUFFIXES = {
    ".cmake", ".mk", ".mak", ".ninja", ".config", ".kconfig", ".defconfig",
    ".ld", ".lds", ".sct", ".icf", ".rsp", ".props", ".targets", ".vcxproj",
    ".sln", ".cbp",
}


def selected_names(args, origin, current, changed, config):
    names = set(changed) if args.git_staged or args.git_modified or args.git_all or not (args.file or args.directory) else set()
    for value in args.file:
        path = Path(value)
        relative = path.resolve().relative_to(origin) if path.is_absolute() else path
        if not safe_path(current, relative.as_posix()).is_file():
            raise ValueError("selected snapshot file not found: " + str(relative))
        names.add(relative.as_posix())
    if args.directory:
        path = Path(args.directory)
        relative = path.resolve().relative_to(origin) if path.is_absolute() else path
        directory = safe_path(current, relative.as_posix())
        if not directory.is_dir():
            raise ValueError("selected snapshot directory not found: " + str(relative))
        names.update(path.relative_to(current).as_posix() for path in directory.rglob("*") if path.is_file())
    patterns = [pattern.rstrip("/") for pattern in config["exclude_directories"]]
    return {name for name in names if Path(name).suffix.lower() in SOURCE_SUFFIXES | HEADER_SUFFIXES and not any(name == pattern or name.startswith(pattern + "/") for pattern in patterns)}


def _is_build_input(path: Path) -> bool:
    return path.name in BUILD_INPUT_NAMES or path.suffix.lower() in BUILD_INPUT_SUFFIXES


def context_gaps(changed, before, after):
    gaps, advisory = [], []
    for name in sorted(changed):
        path = Path(name)
        if path.suffix.lower() in SOURCE_SUFFIXES | HEADER_SUFFIXES | {".md", ".rst"} or path.name in POLICY_FILES:
            continue
        if path.name == "compile_commands.json":
            gaps.append("tracked compilation database changed; verify each revision with its own build context")
        elif file_digest(before / name) != file_digest(after / name):
            if _is_build_input(path):
                gaps.append("changed non-source input requires separate verification: " + name)
            else:
                advisory.append(name)
    return gaps, advisory


def prepare_context(args, root, before, after, config, output, renames):
    database = locate_compdb(root, args.compdb, config["static"])
    if database is None:
        raise ValueError("incremental analysis requires a current compilation database")
    digest = input_digest([database])
    databases, configs = [], []
    for label, tree in (("baseline", before), ("current", after)):
        directory = output / label
        directory.mkdir(parents=True)
        databases.append(remap_database(database, root, tree, directory / "compile_commands.json", after, renames if label == "baseline" else None, digest))
        configs.append(remap_config(config, root, tree, after))
    if input_digest(digest) != digest:
        raise ValueError("compilation database changed while preparing analysis")
    return databases, configs, digest


def expand_headers(names, origin, before, after, databases, configs, toolchain, output, timeout, inputs, jobs=1, driver_cache=None, *, in_tree_deps: set[str] | None = None):
    gaps, external = [], set()
    for index, tree in enumerate((before, after)):
        headers = {(tree / name).resolve() for name in names if Path(name).suffix.lower() in HEADER_SUFFIXES and (tree / name).is_file()}
        units, missing, dependencies = including_units(
            tree, headers, databases[index], configs[index], toolchain,
            output / ("baseline" if index == 0 else "current"), timeout,
            None if headers else names, jobs=jobs, driver_cache=driver_cache,
            in_tree_deps=in_tree_deps if index == 1 else None,
        )
        names.update(units)
        gaps.extend(missing)
        external.update(dependencies)
    gaps.extend("dependency bypassed the source snapshot: " + str(path) for path in external if path.is_relative_to(origin) and (after / path.relative_to(origin)).is_file())
    inputs.update(input_digest(external))
    return gaps


def snapshot_manifest(tree):
    return {path.relative_to(tree).as_posix(): file_digest(path) for path in tree.rglob("*") if path.is_file() or path.is_symlink()}


def snapshot_scope(args, root, destination, load_config):
    extras = [Path(value).resolve().relative_to(root).as_posix() if Path(value).is_absolute() else value for value in args.file]
    before, after, changed, renames, identity = capture(root, args.baseline or "HEAD", args.git_staged, destination, extras, args.timeout)
    if args.git_all or args.baseline and not (args.file or args.directory or args.git_staged or args.git_modified):
        changed.update(path.relative_to(after).as_posix() for path in after.rglob("*") if path.is_file() and path.suffix.lower() in SOURCE_SUFFIXES | HEADER_SUFFIXES and not (before / path.relative_to(after)).exists())
    explicit = args.config
    if explicit and Path(explicit).resolve().is_relative_to(root):
        explicit = str(after / Path(explicit).resolve().relative_to(root))
    config, sources = load_config(after, explicit)
    gaps, advisory = context_gaps(changed, before, after)
    if args.git_staged:
        staged_gaps, staged_advisory = context_gaps(snapshot_manifest(after), after, root)
        gaps.extend(staged_gaps)
        advisory.extend(staged_advisory)
    inheritance = r'(?i)["\x27]?InheritParentConfig["\x27]?\s*:\s*(true|yes|1)\b'
    if any(re.search(inheritance, path.read_text(encoding="utf-8")) for path in after.rglob(".clang-tidy")):
        if any((parent / ".clang-tidy").is_file() for tree in (root, after) for parent in tree.parents):
            gaps.append("clang-tidy inheritance outside the repository is not frozen; use self-contained project policies")
    names = selected_names(args, root, after, changed, config)
    policy_check = evaluate_policy_guard(
        before, after, sorted(changed | names), renames, config,
        cli_fail=bool(getattr(args, "fail_on_policy_change", False)),
        cli_allow=bool(getattr(args, "allow_policy_change", False)),
        explicit_config=explicit,
    )
    if policy_check.status in (FAIL, ERROR):
        return before, after, names, renames, identity, config, sources, gaps, sorted(set(advisory)), policy_check, set(changed)
    if not names and not args.allow_empty:
        raise ValueError("no C/C++ files selected; use --allow-empty only for a legitimate empty scope")
    synchronize_policy(before, after)
    return before, after, names, renames, identity, config, sources, gaps, sorted(set(advisory)), policy_check, set(changed)


def _coverage_changed_sources(changed_set: set[str], names: set[str], renames: dict[str, str], before: Path, after: Path) -> list[str]:
    """Compute actual changed or newly added production sources (excluding unchanged -f selections and deletions)."""
    newly_added = {n for n in names if not (before / renames.get(n, n)).exists()}
    return sorted(
        n for n in (changed_set | newly_added)
        if Path(n).suffix.lower() in SOURCE_SUFFIXES and (after / n).is_file()
    )


def _short_circuit_policy_document(
    args, root, toolchain, output, before, after, names, renames, identity, sources, gaps, advisory, policy_check,
) -> dict:
    """Return an immediate blocking incremental document without probing compilers or running candidate commands/scans."""
    manifests = {"baseline": snapshot_manifest(before), "current": snapshot_manifest(after)}
    check_dict = policy_check.to_dict()
    status = FAIL if check_dict["status"] == FAIL else ERROR
    complete = check_dict["status"] != ERROR
    summary = {
        "status": status, "complete": complete,
        "files": len(check_dict.get("files", [])), "checks": 1,
        "issues": len(check_dict.get("issues", [])),
        "errors": sum(i["severity"] == "error" for i in check_dict.get("issues", [])),
        "warnings": sum(i["severity"] == "warning" for i in check_dict.get("issues", [])),
        "gaps": len(check_dict.get("gaps", [])), "skipped": 0, "suppressed": 0,
    }
    base_report = output / "baseline" / "report.json"
    curr_report = output / "current" / "report.json"
    base_doc = {
        "schema_version": 1, "profile": args.profile, "project_root": str(before),
        "tool_platform": toolchain.platform, "tool_root": str(toolchain.root),
        "config_sources": sources, "selected_files": [], "report_path": str(base_report),
        "checks": [], "requirements": [],
        "summary": {"status": PASS, "complete": True, "files": 0, "checks": 0, "issues": 0, "errors": 0, "warnings": 0, "gaps": 0, "skipped": 0, "suppressed": 0},
    }
    curr_doc = {
        "schema_version": 1, "profile": args.profile, "project_root": str(after),
        "tool_platform": toolchain.platform, "tool_root": str(toolchain.root),
        "config_sources": sources, "selected_files": sorted(names), "report_path": str(curr_report),
        "checks": [check_dict], "requirements": [], "summary": summary,
    }
    base_report.parent.mkdir(parents=True, exist_ok=True)
    curr_report.parent.mkdir(parents=True, exist_ok=True)
    base_report.write_text(dump_report_json(base_doc), encoding="utf-8")
    curr_report.write_text(dump_report_json(curr_doc), encoding="utf-8")
    gate = compare_reports(base_doc, curr_doc, before, after, renames, gaps)
    if advisory:
        gate["advisory_non_source_changes"] = advisory
    manifest_path = output / "snapshots.json"
    manifest_path.write_text(json.dumps(manifests, ensure_ascii=False, indent=2), encoding="utf-8")
    identity["source_manifest"] = str(manifest_path)
    identity["source_digest"] = hashlib.sha256(json.dumps(manifests, sort_keys=True).encode()).hexdigest()
    return {
        **curr_doc,
        "project_root": str(root),
        "report_path": str(output / "report.json"),
        "gate": {**gate, **identity, "scope": sorted(names), "baseline_report": str(base_report), "current_report": str(curr_report)},
    }


def _collect_watched_inputs(
    root: Path,
    after: Path,
    scope: set[str],
    config: dict,
    digest: dict,
    sources: list[str],
    args,
    targets=(),
    in_tree_deps: set[str] = frozenset(),
) -> set[str] | None:
    """Return repo-relative inputs that affect verification, or None to monitor the full manifest conservatively."""
    if args.profile == "full":
        return None
    if any(spec.get("kind") == "project_rule" for spec in config.get("commands", ())):
        return None
    root_resolved = root.resolve()
    after_resolved = after.resolve()
    watched: set[str] = set(scope) | set(in_tree_deps)

    def _add_path(raw: str | Path | None) -> None:
        if not raw:
            return
        try:
            text = str(raw).strip()
            if not text:
                return
            candidates = (
                [text.replace("{project_root}", str(base)) for base in (root_resolved, after_resolved)]
                if "{project_root}" in text
                else [text]
            )
            root_prefix = root_resolved.as_posix().rstrip("/") + "/"
            for item in list(candidates):
                item_posix = item.replace("\\", "/")
                if Path(item).is_absolute() and any(ch in item for ch in ("*", "?", "[")) and item_posix.lower().startswith(root_prefix.lower()):
                    mirrored = str(after_resolved / item_posix[len(root_prefix):])
                    if mirrored not in candidates:
                        candidates.append(mirrored)
            for item in candidates:
                p = Path(item)
                has_glob = any(ch in item for ch in ("*", "?", "["))
                if not p.is_absolute():
                    norm = re.sub(r"^(?:\./)+", "", p.as_posix())
                    if has_glob:
                        for base in (root_resolved, after_resolved):
                            for hit in base.glob(norm):
                                resolved = hit.resolve()
                                if hit.is_file() and resolved.is_relative_to(base):
                                    watched.add(resolved.relative_to(base).as_posix())
                    else:
                        watched.add(norm)
                    continue
                if has_glob:
                    for hit_str in glob.glob(item, recursive=True):
                        hit = Path(hit_str)
                        resolved = hit.resolve()
                        if hit.is_file():
                            for base in (root_resolved, after_resolved):
                                if resolved.is_relative_to(base):
                                    watched.add(resolved.relative_to(base).as_posix())
                                    break
                    continue
                resolved = p.resolve()
                for base in (root_resolved, after_resolved):
                    if resolved.is_relative_to(base):
                        watched.add(resolved.relative_to(base).as_posix())
                        break
        except OSError:
            pass

    for dep in digest:
        _add_path(dep)
    for src in sources:
        _add_path(src)
    _add_path(getattr(args, "config", None))
    fmt_cfg = (config.get("format") or {}).get("config")
    _add_path(fmt_cfg)
    for pfile in (config.get("policy_guard") or {}).get("protected_files") or ():
        _add_path(pfile)

    stack_cfgs = [config.get("stack_usage")] + [getattr(t, "stack_usage", None) for t in targets]
    for scfg in stack_cfgs:
        if not isinstance(scfg, dict) or not scfg.get("enabled"):
            continue
        for f in scfg.get("files") or ():
            _add_path(f)
        for pattern in scfg.get("su_globs") or ():
            _add_path(pattern)
        cg = scfg.get("callgraph")
        if isinstance(cg, dict):
            _add_path(cg.get("file"))
    return watched


def _is_verified_worktree_input(name: str, watched_files: set[str] | None) -> bool:
    if watched_files is None:
        return True
    if name in watched_files:
        return True
    path = Path(name)
    return path.name in POLICY_FILES or _is_build_input(path) or path.suffix.lower() in (SOURCE_SUFFIXES | HEADER_SUFFIXES)


def verify_origin(root, identity, manifest, staged, timeout, *, watched_files: set[str] | None = None):
    gaps = []
    current_index = hashlib.sha256(git(root, "ls-files", "--stage", "-z", timeout=timeout)).hexdigest()
    if current_index != identity["index_digest"] or git(root, "rev-parse", "HEAD", timeout=timeout).decode().strip() != identity["current_commit"]:
        gaps.append("repository index or HEAD changed during verification")
    if not staged:
        mutated = [
            name for name, digest in sorted(manifest.items())
            if _is_verified_worktree_input(name, watched_files) and file_digest(root / name) != digest
        ]
        if mutated:
            preview = ", ".join(mutated[:3]) + (f" (+{len(mutated) - 3} more)" if len(mutated) > 3 else "")
            gaps.append(f"worktree inputs changed after the verification snapshot was captured: {preview}")
    return gaps


def _normalize_text(value: str, before: Path, after: Path) -> str:
    for prefix, token in ((str(before), "<before>"), (before.as_posix(), "<before>"), (str(after), "<after>"), (after.as_posix(), "<after>")):
        value = value.replace(prefix, token)
    return value


def _baseline_cache_key(args, toolchain, identity, side_names, before, after, database, config, digest, compdb_source, target_id="default"):
    resolved_compdb = str(compdb_source.resolve()) if compdb_source else None
    before_resolved = before.resolve()
    entries = []
    for entry in compilation_entries(database):
        source = Path(entry["file"])
        source = source if source.is_absolute() else Path(entry["directory"]) / source
        try:
            rel = source.resolve().relative_to(before_resolved).as_posix()
        except ValueError:
            continue
        if rel not in side_names:
            continue
        entries.append({
            "directory": _normalize_text(entry["directory"], before, after),
            "file": rel,
            "arguments": [_normalize_text(arg, before, after) for arg in entry["arguments"]],
        })
    policies = sorted(
        (path.relative_to(before).as_posix(), file_digest(path))
        for pattern in (".clang-tidy", ".clang-format", "_clang-format")
        for path in before.rglob(pattern) if path.is_file()
    )
    ext_digests = sorted(
        (_normalize_text(k, before, after), v)
        for k, v in digest.items()
        if resolved_compdb is None or str(Path(k).resolve()) != resolved_compdb
    )
    misra_active = not args.skip_cppcheck and not getattr(args, "no_misra_c2012", False) and (args.misra_c2012 or config["static"].get("misra_c2012"))
    payload = {
        "version": __version__,
        "target": target_id,
        "platform": toolchain.platform,
        "tool_root": str(toolchain.root),
        "commit": identity["baseline_commit"],
        "files": [(rel, file_digest(before / rel)) for rel in sorted(side_names)],
        "policies": policies,
        "compdb": entries,
        "config": _normalize_text(json.dumps(config, sort_keys=True), before, after),
        "external": ext_digests,
        "misra_texts": file_digest(misra_rule_texts()) if misra_active else None,
        "flags": {
            "checks": args.checks, "header_filter": args.header_filter, "severity": args.severity,
            "skip_cppcheck": args.skip_cppcheck, "skip_clang_tidy": args.skip_clang_tidy,
            "skip_format": args.skip_format, "skip_cyclomatic": args.skip_cyclomatic,
            "misra_c2012": bool(args.misra_c2012),
            "no_misra_c2012": bool(getattr(args, "no_misra_c2012", False)),
            "strict_clang": bool(getattr(args, "strict_clang", False)),
        },
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _prune_cache(directory: Path, max_entries: int = 24, max_total_bytes: int = 100 * 1024 * 1024) -> None:
    try:
        items = sorted((p for p in directory.glob("*.json") if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
        total = 0
        for idx, entry in enumerate(items):
            try:
                size = entry.stat().st_size
            except OSError:
                size = 0
            if idx < max_entries and (total + size) <= max_total_bytes:
                total += size
                continue
            entry.unlink(missing_ok=True)
    except OSError:
        pass


def _attach_policy_check(document: dict, policy_check: CheckResult) -> None:
    if (
        policy_check.status == PASS
        and not policy_check.issues
        and policy_check.metrics.get("mode") != "fail"
        and not policy_check.metrics.get("explicitly_allowed")
    ):
        return
    document["checks"].insert(0, policy_check.to_dict())
    # Recompute summary directly from check dicts
    checks = document["checks"]
    if any(c["status"] == FAIL for c in checks):
        status = FAIL
    elif any(c["status"] == ERROR for c in checks):
        status = ERROR
    elif any(c["status"] == SKIP and c.get("required") for c in checks):
        status = "INCOMPLETE"
    else:
        status = PASS
    complete = not any(c["status"] == ERROR or (c.get("required") and c["status"] == SKIP) for c in checks)
    document["summary"] = {
        "status": status,
        "complete": complete,
        "files": len({f for c in checks for f in c.get("files", [])}),
        "checks": len(checks),
        "issues": sum(len(c.get("issues", [])) for c in checks),
        "errors": sum(i["severity"] == "error" for c in checks for i in c.get("issues", [])),
        "warnings": sum(i["severity"] == "warning" for c in checks for i in c.get("issues", [])),
        "gaps": sum(len(c.get("gaps", [])) for c in checks),
        "skipped": sum(c["status"] == SKIP for c in checks),
        "suppressed": sum(len((c.get("metrics") or {}).get("suppressed", [])) for c in checks),
    }


def _run_multi_target_incremental(
    args, root, toolchain, output, before, after, names, renames, identity, config, sources, gaps, advisory, policy_check, changed_set, targets, scan, jobs, driver_cache,
):
    digest = input_digest(Path(source) for source in sources)
    if not args.skip_cppcheck and not getattr(args, "no_misra_c2012", False) and (args.misra_c2012 or config["static"].get("misra_c2012")):
        digest.update(input_digest([misra_rule_texts()]))

    manifests = {"baseline": snapshot_manifest(before), "current": snapshot_manifest(after)}
    changed_list = _coverage_changed_sources(changed_set, names, renames, before, after)
    policy_blocked = policy_check.status in (FAIL, ERROR)
    all_before_checks: list[dict] = []
    all_after_checks: list[dict] = []
    all_scope: set[str] = set(names)
    in_tree_deps: set[str] = set()
    covered_sources: set[str] = set()
    selected_headers_before = {renames.get(n, n) for n in names if Path(n).suffix.lower() in HEADER_SUFFIXES and (before / renames.get(n, n)).is_file()}
    selected_headers_after = {n for n in names if Path(n).suffix.lower() in HEADER_SUFFIXES and (after / n).is_file()}
    covered_headers_before: set[str] = set()
    covered_headers_after: set[str] = set()
    any_cached = False
    target_ids = [t.id for t in targets]
    ran_targets: list[str] = []

    for target in targets:
        if target.compdb is None:
            gaps.append(f"target '{target.id}': compilation database not found")
            continue
        t_dir = output / "targets" / target.id
        t_base_dir = t_dir / "baseline"
        t_curr_dir = t_dir / "current"
        t_base_dir.mkdir(parents=True, exist_ok=True)
        t_curr_dir.mkdir(parents=True, exist_ok=True)
        t_config = copy.deepcopy(config)
        if target.extra_args:
            t_config["static"]["extra_args"] = [*t_config["static"].get("extra_args", []), *target.extra_args]
        t_config["commands"] = []
        t_config["coverage"] = None
        t_config["stack_usage"] = {"enabled": False}
        t_config["targets"] = []

        t_digest = input_digest([p for p in (target.compdb, target.source_compdb) if p is not None and p.is_file()])
        db_before = remap_database(target.compdb, root, before, t_base_dir / "compile_commands.json", after, renames, t_digest)
        db_after = remap_database(target.compdb, root, after, t_curr_dir / "compile_commands.json", after, None, t_digest)
        cfg_before = remap_config(t_config, root, before, after)
        cfg_after = remap_config(t_config, root, after, after)

        curr_entries = {Path(e["file"]).resolve().relative_to(after.resolve()).as_posix() for e in compilation_entries(db_after) if Path(e["file"]).resolve().is_relative_to(after.resolve())}
        base_entries = {Path(e["file"]).resolve().relative_to(before.resolve()).as_posix() for e in compilation_entries(db_before) if Path(e["file"]).resolve().is_relative_to(before.resolve())}
        t_names = {n for n in names if Path(n).suffix.lower() in HEADER_SUFFIXES or n in curr_entries}
        if not t_names:
            continue
        # Expand header dependencies independently on baseline and current so we track exact per-side coverage
        for side_label, tree, db_side, cfg_side, sel_hdrs, cov_hdrs in (
            ("baseline", before, db_before, cfg_before, selected_headers_before, covered_headers_before),
            ("current", after, db_after, cfg_after, selected_headers_after, covered_headers_after),
        ):
            hdr_paths = {(tree / h).resolve() for h in sel_hdrs if (tree / h).is_file()}
            units, missing, dependencies = including_units(
                tree, hdr_paths, db_side, cfg_side, toolchain, t_dir / side_label, args.timeout,
                None if hdr_paths else t_names, jobs=jobs, driver_cache=driver_cache,
                in_tree_deps=in_tree_deps if side_label == "current" else None,
            )
            t_names.update(units)
            missing_rel: set[str] = set()
            for g in missing:
                if g.startswith("no including translation unit found: "):
                    missing_rel.add(g[len("no including translation unit found: "):].strip())
                else:
                    gaps.append(g)
            cov_hdrs.update(sel_hdrs - missing_rel)
            gaps.extend("dependency bypassed the source snapshot: " + str(p) for p in dependencies if p.is_relative_to(root) and (after / p.relative_to(root)).is_file())
            t_digest.update(input_digest(dependencies))

        t_names = {n for n in t_names if Path(n).suffix.lower() in HEADER_SUFFIXES or n in curr_entries}
        t_sources_after = {n for n in t_names if Path(n).suffix.lower() in SOURCE_SUFFIXES and n in curr_entries and (after / n).is_file()}
        if not t_sources_after:
            continue
        ran_targets.append(target.id)
        covered_sources.update(t_sources_after)
        all_scope.update(t_names)
        t_base_names = {renames.get(n, n) for n in t_names if renames.get(n, n) in base_entries or Path(n).suffix.lower() in HEADER_SUFFIXES}
        validate_compilation_scope(db_before, before, {n for n in t_base_names if Path(n).suffix.lower() in SOURCE_SUFFIXES and (before / n).is_file()})
        validate_compilation_scope(db_after, after, t_sources_after)
        digest.update(t_digest)

        t_curr_args = copy.copy(args)
        t_curr_args.header_filter = args.header_filter if args.header_filter is not None else ".*"
        t_curr_args.jobs = jobs
        t_curr_args._driver_cache = driver_cache
        t_curr_args.skip_format = True
        t_curr_args.skip_cyclomatic = True
        t_curr_args.profile = "quick"
        t_base_args = copy.copy(t_curr_args)

        base_files = sorted(before / n for n in t_base_names if (before / n).is_file())
        curr_files = sorted(after / n for n in t_names if (after / n).is_file())
        t_baseline = scan(t_base_args, before, toolchain, cfg_before, base_files, db_before, t_base_dir, sources)
        t_current = scan(t_curr_args, after, toolchain, cfg_after, curr_files, db_after, t_curr_dir, sources)
        for doc_checks, dest_list in ((t_baseline["checks"], all_before_checks), (t_current["checks"], all_after_checks)):
            for chk in doc_checks:
                if chk["id"] in ("maintainability-review", "source-scope", "requirements", "acceptance"):
                    continue
                chk_copy = copy.deepcopy(chk)
                chk_copy["id"] = f"{chk['id']}@{target.id}"
                chk_copy.setdefault("metrics", {})["target"] = target.id
                dest_list.append(chk_copy)

    for hdr in sorted(selected_headers_before - covered_headers_before):
        gaps.append(f"no including translation unit found (baseline): {hdr}")
    for hdr in sorted(selected_headers_after - covered_headers_after):
        gaps.append(f"no including translation unit found (current): {hdr}")
    uncovered = sorted(n for n in names if Path(n).suffix.lower() in SOURCE_SUFFIXES and (after / n).is_file() and n not in covered_sources)
    if uncovered:
        gaps.append("no compilation database entry across targets: " + ", ".join(uncovered))

    # Run shared target-independent checks ONCE on the current snapshot
    shared_files = sorted(after / n for n in sorted(all_scope) if (after / n).is_file())
    shared_logs = output / "current" / "logs"
    shared_checks: list[CheckResult] = []
    if policy_check.status != PASS or policy_check.issues or policy_check.metrics.get("mode") == "fail" or policy_check.metrics.get("explicitly_allowed"):
        shared_checks.append(policy_check)
    if config["format"]["enabled"] and not args.skip_format and shared_files:
        shared_checks.append(run_clang_format(
            shared_files, after, toolchain, config["format"], args.timeout, shared_logs, jobs=jobs,
            suppressions=config["suppressions"], severity_overrides=config.get("severity_overrides", []),
        ))
    if config["cyclomatic"]["enabled"] and not args.skip_cyclomatic and shared_files:
        base_shared = sorted(before / renames.get(n, n) for n in sorted(all_scope) if (before / renames.get(n, n)).is_file())
        if base_shared:
            all_before_checks.append(run_cyclomatic(
                base_shared, before, toolchain, config["cyclomatic"], args.timeout, output / "baseline" / "logs",
                suppressions=config["suppressions"], severity_overrides=config.get("severity_overrides", []),
            ).to_dict())
        shared_checks.append(run_cyclomatic(
            shared_files, after, toolchain, config["cyclomatic"], args.timeout, shared_logs,
            suppressions=config["suppressions"], severity_overrides=config.get("severity_overrides", []),
        ))
    if not policy_blocked:
        for spec in config["commands"]:
            if spec["kind"] == "project_rule":
                shared_checks.append(run_project_command(spec, after, output / "current", toolchain, args.timeout, shared_files, config["suppressions"], config.get("severity_overrides", [])))
        if args.profile == "full":
            full_cmds = [spec for spec in config["commands"] if spec["kind"] != "project_rule"]
            for spec in full_cmds:
                shared_checks.append(run_project_command(spec, after, output / "current", toolchain, args.timeout))
            if not any(spec["kind"] == "test" for spec in full_cmds):
                shared_checks.append(CheckResult("project-tests", "correctness", SKIP, required=True, reason="no test commands configured"))
            if config["coverage"]:
                shared_checks.append(run_coverage(
                    config["coverage"], after, output / "current", toolchain, args.timeout,
                    changed_files=changed_list, exclude_directories=config.get("exclude_directories", []),
                ))
            else:
                shared_checks.append(CheckResult("llvm-cov", "sufficiency", SKIP, required=True, reason="coverage not configured"))
        if isinstance(config.get("stack_usage"), dict) and config["stack_usage"].get("enabled"):
            shared_checks.append(run_stack_usage(
                config["stack_usage"], after, output_dir=output / "current", suppressions=config["suppressions"],
                severity_overrides=config.get("severity_overrides", []),
            ))
        for target in targets:
            if isinstance(target.stack_usage, dict) and target.stack_usage.get("enabled"):
                shared_checks.append(run_stack_usage(
                    target.stack_usage, after, output_dir=output / "current", suppressions=config["suppressions"],
                    severity_overrides=config.get("severity_overrides", []),
                    check_id=f"stack-usage@{target.id}", target_id=target.id,
                ))

    # Requirements & acceptance parity with single-target full mode
    requirements_out = []
    if config.get("requirements"):
        by_id = {c["id"]: c["status"] for c in all_after_checks}
        by_id.update({c.id: c.status for c in shared_checks})
        req_gaps = []
        for req in config["requirements"]:
            ident = req.get("id", "requirement")
            cmd_ids = req.get("tests", [])
            statuses = {t: by_id.get(t, "MISSING") for t in cmd_ids}
            if not cmd_ids:
                req_gaps.append(f"{ident}: no test or manual evidence declared")
            req_gaps.extend(f"{ident}: {t}={st}" for t, st in statuses.items() if st != PASS)
            if req.get("manual"):
                req_gaps.append(f"{ident}: manual/target verification remains: {req['manual']}")
            requirements_out.append({**req, "evidence_status": statuses})
        shared_checks.append(CheckResult("requirements", "sufficiency", PASS, required=False, gaps=req_gaps))
    if args.profile == "full" and not requirements_out:
        shared_checks.append(CheckResult("acceptance", "sufficiency", PASS, required=False, gaps=["no acceptance requirements declared; business correctness is not established"]))

    all_after_checks.extend(chk.to_dict() for chk in shared_checks)
    if input_digest(digest) != digest:
        gaps.append("compilation database, response file or external dependency changed during verification")
    if any(file_digest(tree / name) != file_hash for label, tree in (("baseline", before), ("current", after)) for name, file_hash in manifests[label].items()):
        gaps.append("a verification command modified snapshot inputs")
    watched = _collect_watched_inputs(root, after, set(all_scope), config, digest, sources, args, targets=targets, in_tree_deps=in_tree_deps)
    gaps.extend(verify_origin(root, identity, manifests["current"], args.git_staged, args.timeout, watched_files=watched))

    def _build_doc(tree_root, report_file, check_dicts, req_items=()):
        doc = {
            "schema_version": 1,
            "profile": args.profile,
            "project_root": str(tree_root),
            "tool_platform": toolchain.platform,
            "tool_root": str(toolchain.root),
            "config_sources": sources,
            "targets": ran_targets or target_ids,
            "selected_files": sorted(all_scope),
            "report_path": str(report_file),
            "checks": check_dicts,
            "requirements": list(req_items),
        }
        if any(c["status"] == FAIL for c in check_dicts):
            st = FAIL
        elif any(c["status"] == ERROR for c in check_dicts):
            st = ERROR
        elif any(c["status"] == SKIP and c.get("required") for c in check_dicts):
            st = "INCOMPLETE"
        else:
            st = PASS
        comp = not any(c["status"] == ERROR or (c.get("required") and c["status"] == SKIP) for c in check_dicts)
        doc["summary"] = {
            "status": st, "complete": comp,
            "files": len({f for c in check_dicts for f in c.get("files", [])}),
            "checks": len(check_dicts),
            "issues": sum(len(c.get("issues", [])) for c in check_dicts),
            "errors": sum(i["severity"] == "error" for c in check_dicts for i in c.get("issues", [])),
            "warnings": sum(i["severity"] == "warning" for c in check_dicts for i in c.get("issues", [])),
            "gaps": sum(len(c.get("gaps", [])) for c in check_dicts),
            "skipped": sum(c["status"] == SKIP for c in check_dicts),
            "suppressed": sum(len((c.get("metrics") or {}).get("suppressed", [])) for c in check_dicts),
        }
        report_file.parent.mkdir(parents=True, exist_ok=True)
        report_file.write_text(dump_report_json(doc), encoding="utf-8")
        return doc

    baseline = _build_doc(before, output / "baseline" / "report.json", all_before_checks)
    current = _build_doc(after, output / "current" / "report.json", all_after_checks, req_items=requirements_out)
    gate = compare_reports(baseline, current, before, after, renames, gaps)
    gate["targets"] = ran_targets or target_ids
    if advisory:
        gate["advisory_non_source_changes"] = advisory
    if any_cached:
        gate["baseline_cached"] = True
    manifest_path = output / "snapshots.json"
    manifest_path.write_text(json.dumps(manifests, ensure_ascii=False, indent=2), encoding="utf-8")
    identity["source_manifest"] = str(manifest_path)
    identity["source_digest"] = hashlib.sha256(json.dumps(manifests, sort_keys=True).encode()).hexdigest()
    identity["compilation_digest"] = digest
    return {
        **current,
        "project_root": str(root),
        "report_path": str(output / "report.json"),
        "gate": {**gate, **identity, "scope": sorted(all_scope), "baseline_report": baseline["report_path"], "current_report": current["report_path"]},
    }


def run_incremental(args, root, toolchain, output, load_config, scan):
    if getattr(args, "policy_base", None):
        raise ValueError("--policy-base cannot be combined with incremental Git selectors; use --baseline <ref>")
    if args.profile == "fuzz":
        raise ValueError("incremental gates apply to static analysis; run fuzz verification separately")
    if output.is_relative_to(root):
        raise ValueError("incremental artifacts must be outside the source repository")
    jobs = getattr(args, "jobs", None)
    if jobs is None:
        jobs = min(4, os.cpu_count() or 1)
    driver_cache = {}
    with tempfile.TemporaryDirectory(prefix="snapshots-", dir=output) as temporary:
        before, after, names, renames, identity, config, sources, gaps, advisory, policy_check, changed_set = snapshot_scope(args, root, Path(temporary), load_config)
        if policy_check.status in (FAIL, ERROR):
            return _short_circuit_policy_document(
                args, root, toolchain, output, before, after, names, renames, identity, sources, gaps, advisory, policy_check,
            )
        targets = resolve_targets(root, config, args.compdb, getattr(args, "target", ()), output)
        if len(targets) > 1 or (len(targets) == 1 and not targets[0].is_implicit_default):
            return _run_multi_target_incremental(
                args, root, toolchain, output, before, after, names, renames, identity, config, sources, gaps, advisory, policy_check, changed_set, targets, scan, jobs, driver_cache,
            )

        databases, configs, digest = prepare_context(args, root, before, after, config, output, renames)
        if not args.skip_cppcheck and not getattr(args, "no_misra_c2012", False) and (args.misra_c2012 or config["static"].get("misra_c2012")):
            digest.update(input_digest([misra_rule_texts()]))
        digest.update(input_digest(Path(source) for source in sources))
        in_tree_deps: set[str] = set()
        gaps.extend(expand_headers(names, root, before, after, databases, configs, toolchain, output, args.timeout, digest, jobs=jobs, driver_cache=driver_cache, in_tree_deps=in_tree_deps))
        manifests = {"baseline": snapshot_manifest(before), "current": snapshot_manifest(after)}
        changed_list = _coverage_changed_sources(changed_set, names, renames, before, after)
        current_args = copy.copy(args)
        current_args.header_filter = args.header_filter if args.header_filter is not None else ".*"
        current_args.jobs = jobs
        current_args._driver_cache = driver_cache
        baseline_args = copy.copy(current_args)
        baseline_args.profile = "quick"
        configs[0]["commands"] = []
        configs[0]["stack_usage"] = {"enabled": False}
        if policy_check.status in (FAIL, ERROR):
            configs[1]["commands"] = []
            configs[1]["coverage"] = None
            configs[1]["stack_usage"] = {"enabled": False}

        cache_allowed = (
            not getattr(args, "no_cache", False)
            and isinstance(scan, types.FunctionType)
            and scan.__module__.endswith("cverify.cli")
            and scan.__name__ == "project_report"
        )
        baseline_cached = False
        cache_path = None
        baseline = None

        baseline_names = {renames.get(name, name) for name in names}
        validate_compilation_scope(databases[0], before, baseline_names)
        validate_compilation_scope(databases[1], after, names)
        if cache_allowed:
            try:
                compdb_src = locate_compdb(root, args.compdb, config["static"])
                key = _baseline_cache_key(baseline_args, toolchain, identity, baseline_names, before, after, databases[0], configs[0], digest, compdb_src)
                cache_dir = cache_directory() / "baseline-v2"
                cache_path = cache_dir / f"{key}.json"
                if cache_path.is_file():
                    baseline = json.loads(cache_path.read_text(encoding="utf-8"))
                    base_out = output / "baseline"
                    base_out.mkdir(parents=True, exist_ok=True)
                    base_report = base_out / "report.json"
                    baseline["project_root"] = str(before)
                    baseline["report_path"] = str(base_report)
                    base_report.write_text(dump_report_json(baseline), encoding="utf-8")
                    baseline_cached = True
            except (OSError, ValueError, TypeError, KeyError):
                baseline = None
                cache_path = None

        if baseline is None:
            files = sorted(before / name for name in baseline_names if (before / name).is_file())
            baseline = scan(baseline_args, before, toolchain, configs[0], files, databases[0], output / "baseline", sources)

        current_files = sorted(after / name for name in names if (after / name).is_file())
        if isinstance(scan, types.FunctionType) and scan.__module__.endswith("cverify.cli") and scan.__name__ == "project_report":
            current = scan(current_args, after, toolchain, configs[1], current_files, databases[1], output / "current", sources, changed_files=changed_list)
        else:
            current = scan(current_args, after, toolchain, configs[1], current_files, databases[1], output / "current", sources)
        _attach_policy_check(current, policy_check)

        if input_digest(digest) != digest:
            gaps.append("compilation database, response file or external dependency changed during verification")
        if any(file_digest(tree / name) != file_hash for label, tree in (("baseline", before), ("current", after)) for name, file_hash in manifests[label].items()):
            gaps.append("a verification command modified snapshot inputs")
        watched = _collect_watched_inputs(root, after, set(names), config, digest, sources, args, in_tree_deps=in_tree_deps)
        gaps.extend(verify_origin(root, identity, manifests["current"], args.git_staged, args.timeout, watched_files=watched))

        if cache_path is not None and not baseline_cached and not gaps and baseline["summary"]["complete"]:
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache_path.with_suffix(f".tmp.{os.getpid()}")
                tmp.write_text(json.dumps(baseline, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                os.replace(tmp, cache_path)
                _prune_cache(cache_path.parent)
            except OSError:
                pass

        gate = compare_reports(baseline, current, before, after, renames, gaps)
        if advisory:
            gate["advisory_non_source_changes"] = advisory
        if baseline_cached:
            gate["baseline_cached"] = True
        manifest_path = output / "snapshots.json"
        manifest_path.write_text(json.dumps(manifests, ensure_ascii=False, indent=2), encoding="utf-8")
        identity["source_manifest"] = str(manifest_path)
        identity["source_digest"] = hashlib.sha256(json.dumps(manifests, sort_keys=True).encode()).hexdigest()
        identity["compilation_digest"] = digest
        current.update(project_root=str(root), report_path=str(output / "report.json"), gate={**gate, **identity, "baseline_report": baseline["report_path"], "scope": sorted(names), "policy": "current rules on both snapshots"})
        return current

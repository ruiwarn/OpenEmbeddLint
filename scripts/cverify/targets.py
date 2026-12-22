"""Multi-target compilation database routing, zero-config auto-splitting, and project discovery."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import fnmatch
import hashlib
import json
import re
from pathlib import Path
from typing import Sequence

from .compilation import (
    HEADER_SUFFIXES,
    SOURCE_SUFFIXES,
    compilation_entries,
    expand_response_arguments,
    locate_compdb,
    sanitize_dependency_arguments,
    split_compiler_command,
)


_CMAKE_TARGET_RE = re.compile(r"(?:^|/)CMakeFiles/([^/]+)\.dir/")
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_SKIP_DISCOVER_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".test"}
_HISTORY_DIR_RE = re.compile(r"(?i)(?:snapshot|backup|old[-_]|artifacts?)")


@dataclass
class TargetSpec:
    id: str
    compdb: Path | None
    source_compdb: Path | None = None
    output_glob: str | None = None
    include: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    extra_args: list[str] = field(default_factory=list)
    stack_usage: dict | None = None
    auto_discovered: bool = False
    is_implicit_default: bool = False


def sanitize_target_id(raw: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", raw.strip()).strip("._-")
    return cleaned or "target"


def _validate_target_id(raw: str) -> str:
    if raw in (".", "..") or "/" in raw or "\\" in raw or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", raw):
        raise ValueError(f"invalid target id {raw!r}; must start with alphanumeric and contain only A-Za-z0-9_.-")
    return raw


def entry_output_path(entry: dict, root: Path) -> str | None:
    """Return normalized POSIX output path for a compdb entry relative to root when possible."""
    directory = Path(entry["directory"])
    raw_out = entry.get("output")
    if not raw_out:
        arguments = entry.get("arguments") or split_compiler_command(entry["command"])
        for idx, arg in enumerate(arguments):
            if arg == "-o" and idx + 1 < len(arguments):
                raw_out = arguments[idx + 1]
                break
            if arg.startswith("-o") and len(arg) > 2:
                raw_out = arg[2:]
                break
    if not raw_out:
        return None
    out_path = Path(raw_out)
    resolved = (directory / out_path).resolve() if not out_path.is_absolute() else out_path.resolve()
    try:
        return resolved.relative_to(root.resolve()).as_posix()
    except ValueError:
        return resolved.as_posix()


def entry_source_rel(entry: dict, root: Path) -> str | None:
    directory = Path(entry["directory"])
    raw_file = Path(entry["file"])
    resolved = (directory / raw_file).resolve() if not raw_file.is_absolute() else raw_file.resolve()
    try:
        return resolved.relative_to(root.resolve()).as_posix()
    except ValueError:
        return None


def _entry_semantic_fingerprint(entry: dict) -> str:
    """Fingerprint compiler, working dir, and full semantic flags (including -I/-include/-D/-U/target)."""
    directory = Path(entry["directory"])
    arguments = entry.get("arguments") or split_compiler_command(entry["command"])
    try:
        arguments = expand_response_arguments(arguments, directory)
    except ValueError:
        pass
    semantic = sanitize_dependency_arguments(arguments[1:])
    payload = json.dumps([Path(arguments[0]).name.lower(), directory.resolve().as_posix(), semantic], sort_keys=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _entry_auto_group(entry: dict, root: Path) -> tuple[str, str | None]:
    out_rel = entry_output_path(entry, root)
    if out_rel:
        match = _CMAKE_TARGET_RE.search(out_rel)
        if match:
            name = match.group(1)
            return sanitize_target_id(name), f"**/CMakeFiles/{name}.dir/**"
    return f"cfg-{_entry_semantic_fingerprint(entry)[:8]}", None


def _matches_output_glob(out_rel: str | None, pattern: str) -> bool:
    if not out_rel:
        return False
    norm = out_rel.replace("\\", "/")
    pat = pattern.replace("\\", "/")
    if fnmatch.fnmatchcase(norm, pat):
        return True
    if pat.startswith("**/") and fnmatch.fnmatchcase(norm, pat[3:]):
        return True
    if "/**/" in pat:
        parts = pat.split("/**/")
        if len(parts) == 2 and fnmatch.fnmatchcase(norm, parts[0] + "/" + parts[1]):
            return True
    return False


def _path_matches_prefixes(rel: str, prefixes: Sequence[str]) -> bool:
    norm = rel.replace("\\", "/").lstrip("./")
    for raw in prefixes:
        pat = raw.replace("\\", "/").strip("/")
        if not pat:
            continue
        if "*" in pat or "?" in pat:
            if fnmatch.fnmatchcase(norm, pat):
                return True
        elif norm == pat or norm.startswith(pat + "/"):
            return True
    return False


def filter_compdb_entries(
    entries: Sequence[dict],
    root: Path,
    *,
    output_glob: str | None = None,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
) -> list[dict]:
    selected: list[dict] = []
    for entry in entries:
        if output_glob and not _matches_output_glob(entry_output_path(entry, root), output_glob):
            continue
        rel = entry_source_rel(entry, root)
        if include and (rel is None or not _path_matches_prefixes(rel, include)):
            continue
        if exclude and rel is not None and _path_matches_prefixes(rel, exclude):
            continue
        selected.append(entry)
    return selected


def _write_derived_compdb(output_dir: Path, target_id: str, entries: Sequence[dict]) -> Path:
    """Write derived database as <output_dir>/targets/<id>/compile_commands.json so clang-tidy -p works."""
    target_dir = output_dir / "targets" / target_id
    target_dir.mkdir(parents=True, exist_ok=True)
    derived = target_dir / "compile_commands.json"
    derived.write_text(json.dumps(list(entries)), encoding="utf-8")
    return derived


def _resolve_config_compdb(root: Path, raw_db: str | None, static_cfg: dict) -> Path | None:
    """Resolve a compile_commands path declared in .c-verify.json relative to project root."""
    if raw_db:
        cand = Path(raw_db)
        cand = cand.resolve() if cand.is_absolute() else (root / cand).resolve()
        if cand.is_dir():
            cand = cand / "compile_commands.json"
        return cand if cand.is_file() else None
    return locate_compdb(root, None, static_cfg)


def split_mixed_compdb_auto(compdb: Path, root: Path, output_dir: Path) -> list[TargetSpec] | None:
    """Auto-split a mixed compdb when colliding entries have unambiguous named build outputs (e.g. CMakeFiles/<target>.dir/)."""
    entries = compilation_entries(compdb)
    by_source: dict[str, set[str]] = {}
    for entry in entries:
        rel = entry_source_rel(entry, root)
        if rel is None:
            continue
        by_source.setdefault(rel, set()).add(_entry_semantic_fingerprint(entry))
    colliding = {src for src, fps in by_source.items() if len(fps) > 1}
    if not colliding:
        return None

    grouped: dict[str, list[dict]] = {}
    globs: dict[str, str | None] = {}
    for entry in entries:
        out_rel = entry_output_path(entry, root)
        match = _CMAKE_TARGET_RE.search(out_rel) if out_rel else None
        if not match:
            return None
        group_id = sanitize_target_id(match.group(1))
        grouped.setdefault(group_id, []).append(entry)
        globs.setdefault(group_id, f"**/CMakeFiles/{match.group(1)}.dir/**")
    if len(grouped) <= 1:
        return None
    for group_entries in grouped.values():
        per_src: dict[str, set[str]] = {}
        for entry in group_entries:
            rel = entry_source_rel(entry, root)
            if rel is not None:
                per_src.setdefault(rel, set()).add(_entry_semantic_fingerprint(entry))
        if any(len(fps) > 1 for fps in per_src.values()):
            return None

    specs: list[TargetSpec] = []
    used_dirs: set[str] = set()
    for group_id in sorted(grouped):
        dir_name = group_id
        suffix = 2
        while dir_name.lower() in used_dirs:
            dir_name = f"{group_id}-{suffix}"
            suffix += 1
        used_dirs.add(dir_name.lower())
        derived = _write_derived_compdb(output_dir, dir_name, grouped[group_id])
        specs.append(TargetSpec(
            id=dir_name,
            compdb=derived,
            source_compdb=compdb,
            output_glob=globs.get(group_id),
            auto_discovered=True,
        ))
    return specs


def resolve_targets(
    root: Path,
    config: dict,
    explicit_compdb: str | None,
    requested_targets: Sequence[str],
    output_dir: Path,
) -> list[TargetSpec]:
    """Resolve declared targets or auto-split a mixed compile_commands.json without config."""
    declared = config.get("targets") or []
    if declared:
        seen_raw: set[str] = set()
        seen_norm: set[str] = set()
        for item in declared:
            tid = _validate_target_id(item["id"])
            norm = sanitize_target_id(tid).lower()
            if tid in seen_raw or norm in seen_norm:
                raise ValueError(f"duplicate or colliding target id: {tid!r}")
            seen_raw.add(tid)
            seen_norm.add(norm)
        unknown = [tid for tid in requested_targets if tid not in seen_raw]
        if unknown:
            raise ValueError(f"unknown --target id(s): {', '.join(unknown)}; declared: {', '.join(sorted(seen_raw))}")
        if explicit_compdb and (not requested_targets or len(requested_targets) > 1) and len(declared) > 1:
            raise ValueError("--compdb can only override a single target; select one with --target or use --config")
        selected_items = [item for item in declared if not requested_targets or item["id"] in requested_targets]
        specs: list[TargetSpec] = []
        for item in selected_items:
            if explicit_compdb:
                db_path = locate_compdb(root, explicit_compdb, config["static"])
            else:
                db_path = _resolve_config_compdb(root, item.get("compile_commands"), config["static"])
            if db_path is None:
                raw_label = explicit_compdb or item.get("compile_commands") or config["static"].get("compile_commands")
                raise ValueError(f"target '{item['id']}' compilation database not found: {raw_label}")
            output_glob = item.get("output_glob")
            include = list(item.get("include") or [])
            exclude = list(item.get("exclude") or [])
            effective_db = db_path
            if output_glob or include or exclude:
                filtered = filter_compdb_entries(
                    compilation_entries(db_path), root,
                    output_glob=output_glob, include=include, exclude=exclude,
                )
                effective_db = _write_derived_compdb(output_dir, sanitize_target_id(item["id"]), filtered)
            specs.append(TargetSpec(
                id=item["id"],
                compdb=effective_db,
                source_compdb=db_path,
                output_glob=output_glob,
                include=include,
                exclude=exclude,
                extra_args=list(item.get("extra_args") or []),
                stack_usage=item.get("stack_usage"),
                auto_discovered=False,
                is_implicit_default=False,
            ))
        return specs

    if requested_targets:
        raise ValueError(f"--target specified ({', '.join(requested_targets)}) but no targets are declared in .c-verify.json")

    compdb = locate_compdb(root, explicit_compdb, config["static"])
    if compdb is not None:
        auto = split_mixed_compdb_auto(compdb, root, output_dir)
        if auto is not None:
            return auto
    return [TargetSpec(id="default", compdb=compdb, source_compdb=compdb, is_implicit_default=True)]


def files_for_target(files: Sequence[Path], root: Path, target: TargetSpec) -> list[Path]:
    """Select source/header files relevant to a target without falsely blaming unrelated targets."""
    if target.compdb is None:
        return list(files)
    entries = compilation_entries(target.compdb)
    covered_sources = {rel for entry in entries if (rel := entry_source_rel(entry, root)) is not None}
    selected: list[Path] = []
    for file in files:
        rel = file.resolve().relative_to(root.resolve()).as_posix()
        if target.include and not _path_matches_prefixes(rel, target.include):
            continue
        if target.exclude and _path_matches_prefixes(rel, target.exclude):
            continue
        if file.suffix.lower() in SOURCE_SUFFIXES and rel not in covered_sources:
            continue
        selected.append(file)
    return selected


def discover_project(root: Path) -> dict:
    """Read-only project discovery emitting portable relative paths and a verified .c-verify.json draft."""
    resolved = root.resolve()
    compdbs: list[dict] = []
    su_dirs: Counter[str] = Counter()
    existing_policies: list[str] = []
    configured_compdb: str | None = None

    cfg_path = resolved / ".c-verify.json"
    if cfg_path.is_file():
        try:
            cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(cfg_data, dict) and isinstance(cfg_data.get("static"), dict):
                raw_cc = cfg_data["static"].get("compile_commands")
                if isinstance(raw_cc, str) and raw_cc.strip():
                    configured_compdb = raw_cc.replace("\\", "/").lstrip("./")
        except (OSError, ValueError):
            pass

    for path in sorted(resolved.rglob("*")):
        parts = path.relative_to(resolved).parts
        if any(part in _SKIP_DISCOVER_DIRS or _HISTORY_DIR_RE.search(part) for part in parts[:-1]):
            continue
        if not path.is_file():
            continue
        rel = path.relative_to(resolved).as_posix()
        if path.name in (".c-verify.json", ".clang-tidy", ".clang-format", "_clang-format"):
            existing_policies.append(rel)
        elif path.suffix.lower() == ".su":
            top = parts[0] if len(parts) > 1 else "."
            su_dirs[top] += 1
        elif path.name == "compile_commands.json":
            try:
                entries = compilation_entries(path)
            except ValueError as error:
                compdbs.append({"path": rel, "valid": False, "error": str(error)})
                continue
            groups: Counter[tuple[str, str | None]] = Counter()
            by_src: dict[str, set[str]] = {}
            for entry in entries:
                src_rel = entry_source_rel(entry, resolved)
                if src_rel:
                    by_src.setdefault(src_rel, set()).add(_entry_semantic_fingerprint(entry))
                groups[_entry_auto_group(entry, resolved)] += 1
            mixed = any(len(fps) > 1 for fps in by_src.values())
            compdbs.append({
                "path": rel,
                "valid": True,
                "entries": len(entries),
                "unique_sources": len(by_src),
                "mixed_targets": mixed,
                "detected_groups": [
                    {"id": gid, "entries": cnt, **({"output_glob": glob} if glob else {})}
                    for (gid, glob), cnt in sorted(groups.items())
                ],
            })

    valid_dbs = [db for db in compdbs if db.get("valid")]
    # Pick primary compdb: explicit configured > build/compile_commands.json > root compile_commands.json > distinct subproject dbs
    primary_db = None
    if configured_compdb:
        primary_db = next((db for db in valid_dbs if db["path"] == configured_compdb), None)
    if primary_db is None:
        primary_db = next((db for db in valid_dbs if db["path"] == "build/compile_commands.json"), None)
    if primary_db is None and len(valid_dbs) == 1:
        primary_db = valid_dbs[0]

    suggested: dict = {"schema_version": 2, "exclude_directories": [".git/"]}
    if primary_db is not None:
        groups_with_glob = [g for g in primary_db["detected_groups"] if g.get("output_glob")]
        if primary_db["mixed_targets"] and len(groups_with_glob) == len(primary_db["detected_groups"]) and len(groups_with_glob) > 1:
            used_ids_low: set[str] = set()
            suggested_targets = []
            for grp in groups_with_glob:
                tid = grp["id"]
                suffix = 2
                while tid.lower() in used_ids_low:
                    tid = f"{grp['id']}-{suffix}"
                    suffix += 1
                used_ids_low.add(tid.lower())
                suggested_targets.append({"id": tid, "compile_commands": primary_db["path"], "output_glob": grp["output_glob"]})
            suggested["targets"] = suggested_targets
        else:
            suggested["static"] = {"compile_commands": primary_db["path"]}
    elif len(valid_dbs) > 1:
        # Distinct non-mixed subproject databases (e.g. build/boot/compile_commands.json + build/app/compile_commands.json)
        used_ids: set[str] = set()
        targets_list = []
        for idx, db in enumerate(valid_dbs, start=1):
            base_id = sanitize_target_id(Path(db["path"]).parent.name or f"target{idx}")
            tid = base_id if base_id not in used_ids else f"{base_id}_{idx}"
            used_ids.add(tid)
            if db["mixed_targets"]:
                groups_with_glob = [g for g in db["detected_groups"] if g.get("output_glob")]
                for grp in groups_with_glob:
                    gtid = grp["id"] if grp["id"] not in used_ids else f"{tid}_{grp['id']}"
                    used_ids.add(gtid)
                    targets_list.append({"id": gtid, "compile_commands": db["path"], "output_glob": grp["output_glob"]})
            else:
                targets_list.append({"id": tid, "compile_commands": db["path"]})
        if targets_list:
            suggested["targets"] = targets_list

    if su_dirs:
        top_dir = su_dirs.most_common(1)[0][0]
        suggested["stack_usage"] = {
            "enabled": True,
            "files": [f"{top_dir}/**/*.su" if top_dir != "." else "**/*.su"],
            "warn_frame_bytes": 512,
            "max_frame_bytes": 1024,
        }

    return {
        "schema_version": 1,
        "status": "PASS",
        "complete": True,
        "project_root": str(resolved),
        "existing_policies": existing_policies,
        "compile_databases": compdbs,
        "stack_usage_files": dict(su_dirs),
        "suggested_config": suggested,
    }

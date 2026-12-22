# Authoring Portable Project Configs

Load this short guide when onboarding a project, configuring multi-target builds / stack usage / coverage thresholds / policy guard, downgrading errors to warnings, or muting reviewed false positives. Always edit `<project-root>/.c-verify.json` (never modify the global skill's `defaults/`).

## 0. Fast onboarding with `--discover`

For a new or dual-firmware repository (e.g. Bootloader + App), run read-only discovery first:

```bash
openembeddlint --project-root . --discover --format text
```

It finds all relative `compile_commands.json` files, detects mixed CMake targets (`output_glob`), locates `.su` stack-usage files, and outputs a ready-to-use portable `.c-verify.json` skeleton.

## 1. Multi-target builds (`targets`)

Mixed CMake `compile_commands.json` files (e.g. `CMakeFiles/boot.dir/` + `CMakeFiles/app.dir/`) auto-split with zero config. To make targets explicit or bind separate `compile_commands.json` / `stack_usage` per firmware image:

```json
{
  "schema_version": 2,
  "targets": [
    {"id": "boot", "compile_commands": "build/compile_commands.json", "output_glob": "**/CMakeFiles/boot.dir/**"},
    {"id": "app", "compile_commands": "build/compile_commands.json", "output_glob": "**/CMakeFiles/app.dir/**"}
  ]
}
```

## 2. Embedded quality & safety gates (v3.4.0 defaults)

- **`compiler_diagnostics`** (default `mode: "auto"`, `packed_escape: true`): injects curated Clang 23 frontend warnings (`-Waddress-of-packed-member`, `-Wcast-align`, `-Wvla`, `-Walloca`, `-Wimplicit-fallthrough`, `-Wconditional-uninitialized`, `-Wformat=2` as `error`; `-Wdouble-promotion`, `-Wshadow`, `-Wundef` as `warning`) and runs private `libclang` AST alignment checks (`packed-alignment` check, rule `packed-member-alignment`) for `#pragma pack(1)` / nested packed address-of and array decay escapes. Pass `--strict-clang` to make execution mandatory.
- **`policy_guard`** (default `mode: "report"`, `check_inline_suppressions: true`): detects modified policy files (`.c-verify.json`, `.clang-tidy`, `.clang-format`) and newly added `NOLINT`/`cppcheck-suppress`/`#pragma`/`_Pragma` diagnostics in diffs (requires Git incremental mode or explicit `--policy-base <ref>` in non-incremental mode). Set `"mode": "fail"` or pass `--fail-on-policy-change` in CI / unattended AI workflows (human-only override: `--allow-policy-change`).
- **`stack_usage`** (opt-in once built with `-fstack-usage`): balanced defaults `warn_frame_bytes: 512`, `max_frame_bytes: 1024`, `disallow_dynamic_stack: true`, plus optional `callgraph` (`vcg` from `-fcallgraph-info=su` or `json` edges with entry `budget_bytes` / `reserve_bytes`). Git incremental snapshots do not copy gitignored `build/` folders, so run `stack_usage` in a non-incremental run after building or in `--profile full` with a build command that generates `.su` files into `{output_dir}` / snapshot.
  ```json
  "stack_usage": {"enabled": true, "files": ["build/**/*.su"], "warn_frame_bytes": 512, "max_frame_bytes": 1024}
  ```
- **`coverage.thresholds`** (applies in `--profile full` when `coverage` is configured): `all` (`lines: 75`, `branches: 60`) and incremental `changed_files` (`lines: 80`, `branches: 70`). Set `"thresholds": null` to report gaps without numeric gating.

## 3. Downgrade/promote rules (`severity_overrides`) & suppressions

`severity_overrides` applies across clang-tidy (including aliases), Cppcheck, MISRA-C:2012, Lizard, clang-format, `packed-alignment` (rule `packed-member-alignment`), and `project_rule`. Entries **append** across defaults -> `.c-verify.json` -> `--config` (**last match wins**). Built-in defaults keep 10 noisy/single-TU MISRA Advisory rules (`2.3`, `2.4`, `2.5`, `8.7`, `11.4`, `11.5`, `15.4`, `15.5`, `19.2`, `20.10`) as `"warning"` and `8.9` + all Mandatory/Required rules as `"error"`.

```json
{
  "schema_version": 2,
  "severity_overrides": [
    {"check": "readability-magic-numbers", "severity": "warning", "path": "code/APP/*"},
    {"check": "misra-c2012-15.5", "severity": "error"}
  ],
  "suppressions": [
    {"check": "nullPointer", "path": "drivers/cmsis/core_cm0.h", "message": "vectors", "reason": "Vector table at 0x0"}
  ]
}
```

Compilation-context errors, `policy-guard`, hard `stack-usage` limits, and `coverage` thresholds can never be downgraded via `severity_overrides`.

## 4. Strict portability rules (required for Git-tracked configs)

- **Never commit machine-local absolute paths** (`C:\Users\...`, `/Users/...`, `/home/...`, personal GCC/SDK roots, local temp dirs, or `misra-c2012-rule-texts.txt` paths) into `.c-verify.json` or `.clang-tidy`.
- **Always use project-relative POSIX forward-slash paths** (`build/compile_commands.json`, `drivers/`, `code/APP/*.c`) and built-in placeholders (`{project_root}`, `{output_dir}`, `{tool:name}`, `{python}`, `{skill_dir}`, `{platform}`, `{exe_suffix}`).
- **Do not hardcode toolchain `-isystem` paths** into `static.extra_args`; OpenEmbeddLint auto-probes triples, includes, and identity macros from `compile_commands.json`.
- **Keep personal/temporary overrides outside Git** via `--config <external.json>`.

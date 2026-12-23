---
name: openembeddlint
description: Verify C/C++ changes with a bundled private LLVM/Cppcheck/Lizard toolchain on Windows, Linux and macOS. Use for static analysis, bug detection, clang-format, McCabe cyclomatic complexity, cognitive complexity, readability and maintainability review, state-design anti-bloat governance (struct fields, bool flags, file statics, mutable globals), pre-commit checks, build/test verification, ASan/UBSan, llvm-cov branch coverage, libFuzzer, stack usage analysis, packed-member alignment checks, multi-target firmware builds, and explicit evidence about checks that were not executed.
---

# OpenEmbeddLint

Run deterministic C/C++ checks through the installed `openembeddlint` CLI and its private toolchain. Never substitute analyzers from `PATH`, and never fall back to `scripts/c_verify.py` just because a scan returned `FAIL`, `ERROR` or `INCOMPLETE`.

## Usage

```bash
openembeddlint --project-root /path/to/project [--git-modified | --git-staged | --git-all | -f file1.c ... | -d dir] --format text
```

- **Selectors**: `-f` (repeatable/multi-arg), `-d`, `--git-staged`, `--git-modified`, `--git-all`, `--baseline <commit>` (Git incremental comparison without touching index/branches; `-f`/`-d` without `--baseline` checks whole files). Use `--allow-empty` only for valid empty pre-commit scopes.
- **Key options**: `--profile quick|full|fuzz`, `--compdb <path|dir>`, `--target <id>` (repeatable), `--config <path>`, `--jobs N`, `--timeout <s>`, `--no-cache`, `--prune-temp`, `--no-misra-c2012`, `--strict-clang`, `--fail-on-policy-change` / `--allow-policy-change`, `--policy-base <ref>`.
- **Discovery & self-checks**: `--discover --format text` inspects `compile_commands.json` / multi-target builds / `.su` stack files and prints a portable `.c-verify.json` draft; `--doctor` verifies private binaries + `libclang`; `--self-test` runs framework tests.

## Token-Efficient Output

**Always prefer `--format text` in AI sessions.** Default output caps findings globally at 5 (prioritizing `ERROR` and `error` before `warning`), omits zero/empty fields, and prints `omitted_by_rule` plus `detail: <report.json>` when truncated. Use `--actionable` or `--limit N` (`0` for unlimited) only when you need more findings; open `report.json` or logs only for follow-up detail.

## Exit Codes

`0` = `PASS` | `1` = `FAIL` (policy/lint/test/stack/coverage violation) | `2` = `ERROR` (tool/config/context error) | `3` = `INCOMPLETE` (required check skipped or attribution incomplete).

## Hard Rules

- **Fix blocking errors**: never lower thresholds, downgrade, suppress, skip checks, or add inline `NOLINT`/`cppcheck-suppress`/`#pragma diagnostic ignored` without explicit user authorization (`policy_guard` detects config and inline-suppression tampering).
- **No machine-local paths in project configs**: never commit user/machine absolute paths (`C:\Users\...`, `/Users/...`, local SDK/GCC paths, or `misra-c2012-rule-texts.txt`) into `.c-verify.json` or `.clang-tidy`. Always use project-relative POSIX paths and built-in placeholders.
- **Zero-config dual-firmware & AI setup**: mixed CMake `compile_commands.json` (e.g. Boot + App) auto-splits without config. When onboarding a project or configuring `targets`/`stack_usage`/`coverage`, run `--discover --format text` first and read [references/project-config-authoring.md](references/project-config-authoring.md).
- **Honest incremental reporting**: unchanged `existing` errors may coexist with `Gate PASS`; never claim the whole file is clean, and never treat static analysis as hardware/business proof.

## On-Demand References (load only when needed)

| Task | Reference |
|---|---|
| Onboard a project (`--discover`), configure `targets`/`stack_usage`/`coverage`/`policy_guard`, downgrade errors (`severity_overrides`), or suppress false positives | [references/project-config-authoring.md](references/project-config-authoring.md) |
| Full schema, incremental gate limits, MISRA text discovery, custom clang-tidy queries, ASan/UBSan/coverage/libFuzzer | [references/configuration.md](references/configuration.md) |
| JSON/text report fields and gate semantics | [references/report-contract.md](references/report-contract.md) |
| Semantic maintainability code review checklist | [references/quality-review.md](references/quality-review.md) |

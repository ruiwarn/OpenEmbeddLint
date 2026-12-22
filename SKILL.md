---
name: openembeddlint
description: Verify C/C++ changes with a bundled private LLVM/Cppcheck/Lizard toolchain on Windows, Linux and macOS. Use for static analysis, bug detection, clang-format, McCabe cyclomatic complexity, cognitive complexity, readability and maintainability review, pre-commit checks, build/test verification, ASan/UBSan, llvm-cov branch coverage, libFuzzer, and explicit evidence about checks that were not executed.
---

# OpenEmbeddLint

Run deterministic C/C++ checks through the installed `openembeddlint` CLI and its private toolchain. Never substitute analyzers from `PATH`, and never fall back to `scripts/c_verify.py` just because a scan returned `FAIL`, `ERROR` or `INCOMPLETE`.

## Usage

```bash
openembeddlint --project-root /path/to/project [--git-modified | --git-staged | --git-all | -f file1.c ... | -d dir] --format text
```

- **Selectors**: `-f` (repeatable/multi-arg), `-d`, `--git-staged`, `--git-modified`, `--git-all`, `--baseline <commit>` (Git incremental comparison without touching index/branches; `-f`/`-d` without `--baseline` checks whole files). Use `--allow-empty` only for valid empty pre-commit scopes.
- **Key options**: `--profile quick|full|fuzz`, `--compdb <path|dir>`, `--config <path>`, `--jobs N`, `--timeout <s>`, `--no-cache`, `--prune-temp`, `--no-misra-c2012` (MISRA-C:2012 and Cppcheck warnings-as-errors are enabled by default).
- **Diagnostics & self-checks**: `--doctor` verifies private binaries; `--self-test` runs framework tests.

## Token-Efficient Output

**Always prefer `--format text` in AI sessions.** Default output caps findings globally at 5 (prioritizing `ERROR` and `error` before `warning`), omits zero/empty fields, and prints `omitted_by_rule` plus `detail: <report.json>` when truncated. Use `--actionable` or `--limit N` (`0` for unlimited) only when you need more findings; open `report.json` or logs only for follow-up detail.

## Exit Codes

`0` = `PASS` | `1` = `FAIL` (policy/lint/test violation) | `2` = `ERROR` (tool/config/context error) | `3` = `INCOMPLETE` (required check skipped or attribution incomplete).

## Hard Rules

- **Fix blocking errors**: never lower thresholds, downgrade, suppress, or skip blocking checks without explicit user authorization.
- **No machine-local paths in project configs**: never commit user/machine absolute paths (`C:\Users\...`, `/Users/...`, local SDK/GCC paths, or `misra-c2012-rule-texts.txt`) into `.c-verify.json` or `.clang-tidy`. Always use project-relative POSIX paths and built-in placeholders.
- **Honest incremental reporting**: unchanged `existing` errors may coexist with `Gate PASS`; never claim the whole file is clean, and never treat static analysis as hardware/business proof.

## On-Demand References (load only when needed)

| Task | Reference |
|---|---|
| Downgrade errors (`severity_overrides`), suppress false positives, or write/edit `.c-verify.json` / `.clang-tidy` | [references/project-config-authoring.md](references/project-config-authoring.md) |
| Full schema, incremental gate limits, MISRA text discovery, custom clang-tidy queries, ASan/UBSan/coverage/libFuzzer | [references/configuration.md](references/configuration.md) |
| JSON/text report fields and gate semantics | [references/report-contract.md](references/report-contract.md) |
| Semantic maintainability code review checklist | [references/quality-review.md](references/quality-review.md) |

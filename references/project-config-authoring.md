# Authoring Portable Project Configs

Load this short guide when a user asks to downgrade errors to warnings, mute reviewed false positives, or tune project lint settings. Always edit `<project-root>/.c-verify.json` (never modify the global skill's `defaults/`).

## 1. Downgrade or promote rules (`severity_overrides`)

`severity_overrides` works uniformly across **clang-tidy** (including rule aliases), **Cppcheck**, **MISRA-C:2012**, **Lizard**, **clang-format**, and **`project_rule`**. Entries **append** across skill defaults -> `.c-verify.json` -> `--config`; the **last matching entry wins**.

```json
{
  "schema_version": 2,
  "severity_overrides": [
    {"check": "readability-magic-numbers", "severity": "warning", "path": "code/APP/*"},
    {"check": "misra-c2012-15.5", "severity": "error"}
  ]
}
```

- Required fields: `check` (exact rule ID or glob), `severity` (`"error" | "warning" | "info"`).
- Optional scoping: `path`, `message`, `symbol`, `line_pattern`, `reason`.
- Built-in defaults already set 10 single-TU / embedded-noisy MISRA Advisory rules (`2.3`, `2.4`, `2.5`, `8.7`, `11.4`, `11.5`, `15.4`, `15.5`, `19.2`, `20.10`) to `"warning"` while keeping `8.9` and all Mandatory/Required rules as `"error"`.
- Compilation-context and tool-config errors (`is_context_error`) can **never** be downgraded or suppressed.

## 2. Suppress reviewed false positives (`suppressions`)

Use narrow `suppressions` (with mandatory `reason`) only for verified false positives or target-hardware exceptions:

```json
{
  "schema_version": 2,
  "suppressions": [
    {
      "check": "nullPointer",
      "path": "drivers/cmsis/core_cm0.h",
      "message": "vectors",
      "reason": "Cortex-M0 vector table is mapped at 0x0."
    }
  ]
}
```

## 3. Strict portability rules (required for Git-tracked configs)

- **Never commit machine-local absolute paths** (`C:\Users\...`, `/Users/...`, `/home/...`, personal GCC/SDK install roots, local temp dirs, or `misra-c2012-rule-texts.txt` paths) into `.c-verify.json` or `.clang-tidy`.
- **Always use project-relative POSIX forward-slash paths** for `compile_commands`, `exclude_directories`, `cppcheck_includes`, `path` globs, and `format.config` (e.g. `build/compile_commands.json`, `drivers/`, `code/APP/*.c`).
- **Use built-in placeholders** in `commands`/`coverage`/`fuzz`: `{project_root}`, `{output_dir}`, `{tool:name}`, `{python}`, `{skill_dir}`, `{platform}`, `{exe_suffix}`.
- **Do not hardcode toolchain `-isystem` paths** into `static.extra_args`; OpenEmbeddLint auto-probes triples, system includes, and identity macros from `compile_commands.json`.
- **Keep `.clang-tidy` optional**: a project `.clang-tidy` replaces `defaults/.clang-tidy` completely (unlike `.c-verify.json`, which merges). Only create `.clang-tidy` when you need custom `CheckOptions`, `CustomChecks`, or a custom `Checks` list.
- **Keep temporary/personal overrides outside Git**: pass `--config <external.json>` for one-off local runs.

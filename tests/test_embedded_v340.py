"""Unit and integration tests for OpenEmbeddLint v3.4.0 embedded capabilities."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from cverify.checks import _check_coverage_threshold, _merge_coverage_thresholds
from cverify.cli import load_config
from cverify.compiler import run_packed_escape_check
from cverify.execution import ERROR, FAIL, PASS, CheckResult, Toolchain
from cverify.incremental.snapshots import git
from cverify.policy import evaluate_policy_guard
from cverify.stack import parse_su_line, run_stack_usage
from cverify.targets import discover_project, resolve_targets, split_mixed_compdb_auto
from test_integration import invoke


SKILL_DIR = Path(__file__).resolve().parents[1]


class PolicyGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cverify-policy-")
        self.env = patch.dict(os.environ, {"GIT_TRACE2_EVENT": "0", "OPENEMBEDDLINT_CACHE_DIR": str(Path(self.temp.name) / "cache")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.root = Path(self.temp.name) / "repo"
        self.root.mkdir()
        self.output = Path(self.temp.name) / "out"
        git(self.root, "init", "--quiet")
        (self.root / ".gitignore").write_text("compile_commands.json\n", encoding="utf-8")
        (self.root / "a.c").write_text("int main(void)\n{\n    return 0;\n}\n", encoding="utf-8")
        (self.root / ".c-verify.json").write_text(json.dumps({
            "schema_version": 2,
            "policy_guard": {"mode": "fail"},
            "format": {"enabled": False},
            "cyclomatic": {"enabled": False},
        }), encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "-c", "user.name=Test", "-c", "user.email=t@e.invalid", "commit", "--quiet", "-m", "init")
        compiler = Toolchain(SKILL_DIR).require("clang")
        (self.root / "compile_commands.json").write_text(json.dumps([
            {"directory": str(self.root), "file": "a.c", "arguments": [str(compiler), "-std=c11", "-c", "a.c"]},
        ]), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_baseline_fail_mode_cannot_be_weakened_by_candidate_config(self):
        # Candidate tries to disable policy_guard and suppress checks
        (self.root / ".c-verify.json").write_text(json.dumps({
            "schema_version": 2,
            "policy_guard": {"mode": "off"},
            "format": {"enabled": False},
            "cyclomatic": {"enabled": False},
        }), encoding="utf-8")
        code, doc = invoke([
            "--project-root", str(self.root), "--output-dir", str(self.output),
            "-f", "a.c", "--baseline", "HEAD", "--skip-cppcheck", "--detail",
        ])
        self.assertEqual(code, 1, doc)
        self.assertIn("policy-guard", doc["gate"]["required_failures"])
        # Explicit human override allows it
        code_ok, doc_ok = invoke([
            "--project-root", str(self.root), "--output-dir", str(self.output),
            "-f", "a.c", "--baseline", "HEAD", "--skip-cppcheck", "--allow-policy-change",
        ])
        self.assertEqual(code_ok, 0, doc_ok)

    def test_detects_newly_added_inline_suppressions_in_source(self):
        (self.root / "a.c").write_text(
            "int main(void)\n"
            "{\n"
            "    // NOLINT(readability-magic-numbers)\n"
            "    /* cppcheck-suppress misra-c2012-15.1 */\n"
            "    #pragma GCC diagnostic ignored \"-Wshadow\"\n"
            "    return 0;\n"
            "}\n",
            encoding="utf-8",
        )
        code, doc = invoke([
            "--project-root", str(self.root), "--output-dir", str(self.output),
            "--git-modified", "--skip-cppcheck", "--detail",
        ])
        self.assertEqual(code, 1, doc)
        pg = next(c for c in doc["checks"] if c["id"] == "policy-guard")
        self.assertEqual(pg["status"], FAIL)
        self.assertEqual(len(pg["issues"]), 3, pg["issues"])
        self.assertTrue(all(i["rule"] == "policy-inline-suppression" for i in pg["issues"]))

    def test_duplicate_json_keys_in_config_are_rejected(self):
        (self.root / ".c-verify.json").write_text('{"schema_version":2,"static":{"misra_c2012":true},"static":{"misra_c2012":false}}', encoding="utf-8")
        with self.assertRaisesRegex(Exception, "duplicate JSON key"):
            load_config(self.root, None)

    def test_policy_guard_short_circuits_before_candidate_commands_and_handles_dotfiles_and_literals(self):
        # 1. --fail-on-policy-change without --policy-base in non-incremental mode must ERROR
        code, doc = invoke([
            "--project-root", str(self.root), "--output-dir", str(self.output),
            "-f", "a.c", "--fail-on-policy-change", "--skip-cppcheck",
        ])
        self.assertEqual(code, 2, doc)

        # 2. --policy-base short-circuits BEFORE candidate project_rule runs
        marker = self.root / "ran.txt"
        (self.root / ".c-verify.json").write_text(json.dumps({
            "schema_version": 2,
            "commands": [{"id": "side-effect", "kind": "project_rule", "argv": [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('ran'); print('{{\"issues\":[]}}')"]}],
        }), encoding="utf-8")
        code, doc = invoke([
            "--project-root", str(self.root), "--output-dir", str(self.output),
            "-f", "a.c", "--policy-base", "HEAD", "--fail-on-policy-change", "--skip-cppcheck",
        ])
        self.assertEqual(code, 1, doc)
        self.assertFalse(marker.exists())

        # 3. Dot-prefixed protected_files (.github/...) and string literal "NOLINT" vs _Pragma
        before = Path(self.temp.name) / "b_dir"
        after = Path(self.temp.name) / "a_dir"
        (before / ".github" / "workflows").mkdir(parents=True)
        (after / ".github" / "workflows").mkdir(parents=True)
        (before / ".github" / "workflows" / "ci.yml").write_text("name: old\n", encoding="utf-8")
        (after / ".github" / "workflows" / "ci.yml").write_text("name: new\n", encoding="utf-8")
        (before / "x.c").write_text("int f(void) { return 0; }\n", encoding="utf-8")
        (after / "x.c").write_text(
            'const char *msg = "NOLINT";\n'
            '_Pragma("GCC diagnostic ignored \\"-Wshadow\\"")\n'
            "int f(void) { return 0; }\n",
            encoding="utf-8",
        )
        res = evaluate_policy_guard(
            before, after, ["x.c"], {},
            {"policy_guard": {"mode": "fail", "protected_files": [".github/workflows/ci.yml"]}},
        )
        self.assertEqual(res.status, FAIL)
        self.assertTrue(any(i.file == ".github/workflows/ci.yml" for i in res.issues), res.issues)
        inline_issues = [i for i in res.issues if i.rule == "policy-inline-suppression"]
        self.assertEqual(len(inline_issues), 1, inline_issues)
        self.assertEqual(inline_issues[0].line, 2)


class PackedEscapeAndStrictClangTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cverify-packed-")
        self.root = Path(self.temp.name) / "proj"
        self.root.mkdir()
        self.output = Path(self.temp.name) / "out"

    def tearDown(self):
        self.temp.cleanup()

    def test_libclang_catches_pragma_pack_address_and_array_decay_but_allows_byte_and_value(self):
        code = (
            "#include <stdint.h>\n"
            "#pragma pack(push, 1)\n"
            "typedef struct {\n"
            "    uint8_t tag;\n"
            "    uint32_t val;\n"
            "    uint16_t arr[4];\n"
            "} PackedFrame;\n"
            "#pragma pack(pop)\n"
            "void take_u32(uint32_t *ptr);\n"
            "void take_u16(const uint16_t *ptr);\n"
            "void take_u8(const uint8_t *ptr);\n"
            "void take_void(const void *ptr);\n"
            "static uint32_t exercise(PackedFrame *frame) {\n"
            "    take_u32(&frame->val);\n"
            "    take_u16(frame->arr);\n"
            "    take_u8((const uint8_t *)&frame->val);\n"
            "    take_void(&frame->val);\n"
            "    uint32_t copy = frame->val;\n"
            "    uint16_t elem = frame->arr[1];\n"
            "    return copy + elem + (uint32_t)sizeof(frame->arr);\n"
            "}\n"
            "int main(void) {\n"
            "    PackedFrame frame = {0};\n"
            "    return (int)exercise(&frame);\n"
            "}\n"
        )
        src = self.root / "packed.c"
        src.write_text(code, encoding="utf-8")
        compiler = Toolchain(SKILL_DIR).require("clang")
        compdb = self.root / "compile_commands.json"
        compdb.write_text(json.dumps([
            {"directory": str(self.root), "file": str(src), "arguments": [str(compiler), "-std=c11", "-c", str(src)]},
        ]), encoding="utf-8")
        status, doc = invoke([
            "--project-root", str(self.root), "--output-dir", str(self.output),
            "-f", "packed.c", "--compdb", str(compdb),
            "--skip-cppcheck", "--skip-clang-tidy", "--skip-format", "--skip-cyclomatic",
            "--strict-clang", "--detail",
        ])
        self.assertEqual(status, 1, doc)
        packed = next(c for c in doc["checks"] if c["id"] == "packed-alignment")
        self.assertEqual(packed["status"], FAIL, packed)
        lines = sorted(i["line"] for i in packed["issues"])
        # Line 14 (&frame->val) and line 15 (frame->arr decay) caught; lines 16-20 allowed!
        self.assertEqual(lines, [14, 15], packed["issues"])

    def test_nested_packed_caught_and_pointer_increment_not_false_positive_and_default_vla_caught(self):
        code = (
            "#include <stdint.h>\n"
            "typedef struct { uint32_t inner_val; } Inner;\n"
            "#pragma pack(push, 1)\n"
            "typedef struct {\n"
            "    uint8_t tag;\n"
            "    Inner nested;\n"
            "    uint8_t *cursor;\n"
            "} OuterPacked;\n"
            "#pragma pack(pop)\n"
            "void take_u32(uint32_t *ptr);\n"
            "static int run_vla(int count, OuterPacked *outer) {\n"
            "    int dyn_arr[count];\n"
            "    outer->cursor++;\n"
            "    take_u32(&outer->nested.inner_val);\n"
            "    dyn_arr[0] = 0;\n"
            "    return dyn_arr[0];\n"
            "}\n"
            "int main(void) {\n"
            "    OuterPacked item = {0};\n"
            "    return run_vla(1, &item);\n"
            "}\n"
        )
        src = self.root / "nested.c"
        src.write_text(code, encoding="utf-8")
        compiler = Toolchain(SKILL_DIR).require("clang")
        compdb = self.root / "compile_commands.json"
        compdb.write_text(json.dumps([
            {"directory": str(self.root), "file": str(src), "arguments": [str(compiler), "-std=c11", "-c", str(src)]},
        ]), encoding="utf-8")
        status, doc = invoke([
            "--project-root", str(self.root), "--output-dir", str(self.output),
            "-f", "nested.c", "--compdb", str(compdb),
            "--skip-cppcheck", "--skip-format", "--skip-cyclomatic", "--detail",
        ])
        self.assertEqual(status, 1, doc)
        tidy = next(c for c in doc["checks"] if c["id"] == "clang-tidy")
        self.assertTrue(any(i["rule"] == "clang-diagnostic-vla" and i["severity"] == "error" for i in tidy["issues"]), tidy["issues"])
        packed = next(c for c in doc["checks"] if c["id"] == "packed-alignment")
        self.assertEqual([i["line"] for i in packed["issues"]], [14], packed["issues"])

    def test_macos_find_libclang_skips_libclang_cpp(self):
        with tempfile.TemporaryDirectory() as directory:
            plat = Path(directory) / "macos-arm64"
            lib_dir = plat / "lib"
            lib_dir.mkdir(parents=True)
            (lib_dir / "libclang-cpp.23.1.dylib").write_bytes(b"")
            (lib_dir / "libclang.13.dylib").write_bytes(b"")
            with patch.dict(os.environ, {"OPENEMBEDDLINT_TOOLS_DIR": directory}):
                tc = Toolchain(SKILL_DIR, "macos-arm64")
                found = tc.find_libclang()
            self.assertIsNotNone(found)
            self.assertEqual(found.name, "libclang.13.dylib")


class StackUsageTests(unittest.TestCase):
    def test_su_parsing_thresholds_and_callgraph_budget(self):
        with tempfile.TemporaryDirectory(prefix="cverify-stack-") as directory:
            root = Path(directory)
            su_dir = root / "build"
            su_dir.mkdir()
            (su_dir / "app.su").write_text(
                f"{root.as_posix()}/src/app.c:10:5:small_fn\t64\tstatic\n"
                f"{root.as_posix()}/src/app.c:20:5:mid_fn\t600\tstatic\n"
                f"{root.as_posix()}/src/app.c:30:5:huge_fn\t1200\tstatic\n"
                f"{root.as_posix()}/src/app.c:40:5:vla_fn\t128\tdynamic\n"
                f"{root.as_posix()}/src/app.c:50:5:bounded_fn\t256\tdynamic,bounded\n"
                f"{root.as_posix()}/src/app.cpp:60:ns::Cls::method()\t48\tstatic\n",
                encoding="utf-8",
            )
            cg = su_dir / "cg.json"
            cg.write_text(json.dumps({
                "edges": {"main": ["mid_fn"], "mid_fn": ["small_fn"], "rec_a": ["rec_a"]},
                "indirect_callers": ["mid_fn"],
            }), encoding="utf-8")
            res = run_stack_usage({
                "enabled": True,
                "files": ["build/**/*.su"],
                "warn_frame_bytes": 512,
                "max_frame_bytes": 1024,
                "callgraph": {
                    "file": "build/cg.json",
                    "format": "json",
                    "roots": [
                        {"name": "main", "budget_bytes": 700, "reserve_bytes": 100},
                        {"name": "rec_a", "budget_bytes": 512},
                    ],
                },
            }, root)
            self.assertEqual(res.status, FAIL, res.to_dict())
            by_rule = {i.rule: i for i in res.issues}
            self.assertEqual(by_rule["stack-frame-warning"].severity, "warning")
            self.assertEqual(by_rule["stack-frame-limit"].severity, "error")
            self.assertEqual(by_rule["stack-dynamic-unbounded"].severity, "error")
            self.assertEqual(by_rule["stack-callchain-limit"].severity, "error")
            self.assertTrue(any("recursion" in g for g in res.gaps), res.gaps)
            self.assertTrue(any("indirect" in g for g in res.gaps), res.gaps)

    def test_parse_windows_drive_and_cpp_colons(self):
        row = parse_su_line("C:/proj/src/a.cpp:42:9:foo::bar(int)\t128\tstatic", Path("C:/proj"))
        self.assertEqual((row["function"], row["bytes"], row["line"], row["column"]), ("foo::bar(int)", 128, 42, 9))
        with self.assertRaises(ValueError):
            parse_su_line("a.c:1:1:fn\t16\tunknown_qual", Path("."))

    def test_stack_require_complete_graph_not_bypassed_by_warning_and_rejects_corrupt_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.su").write_text("a.c:1:1:rec\t850\tstatic\n", encoding="utf-8")
            (root / "cg.json").write_text(json.dumps({"edges": {"rec": ["rec"]}}), encoding="utf-8")
            res = run_stack_usage({
                "enabled": True, "files": ["a.su"],
                "callgraph": {"file": "cg.json", "format": "json", "require_complete_graph": True, "roots": [{"name": "rec", "budget_bytes": 1000}]},
            }, root)
            self.assertEqual(res.status, ERROR, res.to_dict())

            (root / "bad.vcg").write_text("totally corrupt text\n", encoding="utf-8")
            res_vcg = run_stack_usage({
                "enabled": True, "files": ["a.su"],
                "callgraph": {"file": "bad.vcg", "format": "vcg", "roots": [{"name": "rec", "budget_bytes": 1000}]},
            }, root)
            self.assertEqual(res_vcg.status, ERROR)

            (root / "empty.su").write_text("\n", encoding="utf-8")
            res_empty = run_stack_usage({"enabled": True, "files": ["empty.su"]}, root)
            self.assertEqual(res_empty.status, ERROR)

    def test_coverage_exact_threshold_and_zero_lines_and_partial_merge(self):
        res = CheckResult("llvm-cov", "sufficiency", PASS)
        _check_coverage_threshold(res, "all", {"lines": {"covered": 74999, "count": 100000, "percent": 75.0}, "branches": {"covered": 0, "count": 0, "percent": 0.0}}, {"lines": 75.0, "branches": 60.0})
        self.assertEqual(len(res.issues), 1)
        res_zero = CheckResult("llvm-cov", "sufficiency", PASS)
        _check_coverage_threshold(res_zero, "all", {"lines": {"covered": 0, "count": 0, "percent": 0.0}, "branches": {"covered": 0, "count": 0, "percent": 0.0}}, {"lines": 75.0})
        self.assertEqual(res_zero.status, ERROR)
        merged = _merge_coverage_thresholds({"all": {"lines": 85.0}})
        self.assertEqual(merged["all"]["branches"], 60.0)
        self.assertEqual(merged["changed_files"]["lines"], 80.0)


class MultiTargetAndDiscoverTests(unittest.TestCase):
    def test_mixed_cmake_compdb_auto_splits_in_incremental_and_discover(self):
        with tempfile.TemporaryDirectory(prefix="cverify-multi-") as directory:
            with patch.dict(os.environ, {"GIT_TRACE2_EVENT": "0", "OPENEMBEDDLINT_CACHE_DIR": str(Path(directory) / "cache")}):
                root = Path(directory) / "repo"
                out = Path(directory) / "out"
                root.mkdir()
                git(root, "init", "--quiet")
                (root / ".gitignore").write_text("build/\n", encoding="utf-8")
                (root / "shared.c").write_text("static int calc(void) { return 0; }\nint main(void) { return calc(); }\n", encoding="utf-8")
                (root / ".c-verify.json").write_text(json.dumps({
                    "schema_version": 2,
                    "static": {"compile_commands": "build/compile_commands.json"},
                    "format": {"enabled": False},
                    "cyclomatic": {"enabled": False},
                }), encoding="utf-8")
                git(root, "add", ".")
                git(root, "-c", "user.name=Test", "-c", "user.email=t@e.invalid", "commit", "--quiet", "-m", "init")

                compiler = Toolchain(SKILL_DIR).require("clang")
                bdir = root / "build"
                bdir.mkdir()
                (bdir / "compile_commands.json").write_text(json.dumps([
                    {
                        "directory": str(bdir),
                        "file": str(root / "shared.c"),
                        "output": "CMakeFiles/boot.dir/shared.c.obj",
                        "arguments": [str(compiler), "-DBOOT=1", "-std=c11", "-c", str(root / "shared.c"), "-o", "CMakeFiles/boot.dir/shared.c.obj"],
                    },
                    {
                        "directory": str(bdir),
                        "file": str(root / "shared.c"),
                        "output": "CMakeFiles/app.dir/shared.c.obj",
                        "arguments": [str(compiler), "-DAPP=1", "-std=c11", "-c", str(root / "shared.c"), "-o", "CMakeFiles/app.dir/shared.c.obj"],
                    },
                ]), encoding="utf-8")

                # 1. --discover detects both CMake targets and emits portable relative config
                code_d, disc = invoke(["--project-root", str(root), "--discover"])
                self.assertEqual(code_d, 0, disc)
                self.assertEqual([t["id"] for t in disc["suggested_config"]["targets"]], ["app", "boot"])
                self.assertEqual(disc["suggested_config"]["targets"][0]["compile_commands"], "build/compile_commands.json")

                # 2. Zero-config incremental run auto-splits boot & app and catches APP-only new violation!
                (root / "shared.c").write_text(
                    "static int calc(void) {\n"
                    "#ifdef APP\n"
                    "    return 42;\n"
                    "#else\n"
                    "    return 0;\n"
                    "#endif\n"
                    "}\n"
                    "int main(void) { return calc(); }\n",
                    encoding="utf-8",
                )
                code_i, doc_i = invoke([
                    "--project-root", str(root), "--output-dir", str(out),
                    "--git-modified", "--skip-cppcheck", "--detail",
                ])
                self.assertEqual(code_i, 1, doc_i)
                self.assertEqual(sorted(doc_i["gate"]["targets"]), ["app", "boot"])
                self.assertTrue(any(rec["check"] == "clang-tidy@app" and rec["classification"] == "new" for rec in doc_i["gate"]["issues"]), doc_i["gate"])
                self.assertFalse(any(rec["check"] == "clang-tidy@boot" and rec["classification"] == "new" for rec in doc_i["gate"]["issues"]), doc_i["gate"])

                # 3. Non-incremental multi-target uses targets/<id>/compile_commands.json (clang-tidy -p works)
                code_w, doc_w = invoke([
                    "--project-root", str(root), "--output-dir", str(out),
                    "-f", "shared.c", "--skip-cppcheck", "--detail",
                ])
                self.assertEqual(code_w, 1, doc_w)
                self.assertTrue(any(c["id"] == "clang-tidy@app" and c["status"] == FAIL for c in doc_w["checks"]), doc_w["checks"])
                self.assertTrue(any(c["id"] == "clang-tidy@boot" and c["status"] == PASS for c in doc_w["checks"]), doc_w["checks"])

                # 4. Duplicate/colliding target ids are rejected
                with self.assertRaisesRegex(ValueError, "duplicate or colliding"):
                    resolve_targets(root, {"static": {}, "targets": [{"id": "app"}, {"id": "APP"}]}, None, [], out)

                # 5. Multi-target orphan header cannot pass silently
                (root / "orphan.h").write_text("enum { ORPHAN_VAL = 99 };\n", encoding="utf-8")
                code_o, doc_o = invoke([
                    "--project-root", str(root), "--output-dir", str(out),
                    "-f", "orphan.h", "--baseline", "HEAD", "--skip-cppcheck", "--detail",
                ])
                self.assertEqual(code_o, 3, doc_o)
                self.assertFalse(doc_o["gate"]["complete"])

    def test_doctor_libclang_probe_passes(self):
        with tempfile.TemporaryDirectory() as out:
            code, doc = invoke(["--doctor", "--output-dir", out, "--detail"])
            self.assertEqual(code, 0, doc)
            libclang_checks = [c for c in doc["checks"] if c["id"] == "tool:libclang"]
            self.assertEqual(len(libclang_checks), 1, doc["checks"])
            self.assertEqual(libclang_checks[0]["status"], PASS, libclang_checks[0])
            self.assertTrue(libclang_checks[0]["metrics"].get("version"), libclang_checks[0])

    def test_policy_guard_v340_rereview_regressions(self):
        with tempfile.TemporaryDirectory() as directory:
            before = Path(directory) / "before"
            after = Path(directory) / "after"
            before.mkdir()
            after.mkdir()
            # 1. Adjacent NOLINT move, multiline backslash pragma edit, and string literal "#pragma ..."
            (before / "s.c").write_text(
                'const char *msg = "#pragma GCC diagnostic ignored \\"-Wfoo\\"";\n'
                "int a(void); // NOLINT\n"
                "int b(void);\n"
                "#pragma GCC diagnostic \\\n"
                '    warning "-Wshadow"\n',
                encoding="utf-8",
            )
            (after / "s.c").write_text(
                'const char *msg = "#pragma GCC diagnostic ignored \\"-Wfoo\\"";\n'
                "int a(void);\n"
                "int b(void); // NOLINT\n"
                "#pragma GCC diagnostic \\\n"
                '    ignored "-Wshadow"\n',
                encoding="utf-8",
            )
            res = evaluate_policy_guard(before, after, ["s.c"], {}, {"policy_guard": {"mode": "fail"}})
            self.assertEqual(res.status, FAIL, res.to_dict())
            msgs = [i.message for i in res.issues]
            self.assertTrue(any("NOLINT" in m for m in msgs), msgs)
            self.assertTrue(any("ignored" in m for m in msgs), msgs)
            self.assertEqual(len(res.issues), 2, msgs)

            # 2. Repo-local --config and format.config are automatically protected
            (before / "cfg").mkdir()
            (after / "cfg").mkdir()
            (before / ".c-verify.json").write_text(json.dumps({"schema_version": 2, "policy_guard": {"mode": "fail"}, "format": {"config": "cfg/fmt.yml"}}), encoding="utf-8")
            (after / ".c-verify.json").write_text(json.dumps({"schema_version": 2, "policy_guard": {"mode": "fail"}, "format": {"config": "cfg/fmt.yml"}}), encoding="utf-8")
            (before / "cfg" / "ci.json").write_text(json.dumps({"schema_version": 2}), encoding="utf-8")
            (after / "cfg" / "ci.json").write_text(json.dumps({"schema_version": 2, "severity_overrides": [{"check": "misra-*", "severity": "warning"}]}), encoding="utf-8")
            (before / "cfg" / "fmt.yml").write_text("ColumnLimit: 100\n", encoding="utf-8")
            (after / "cfg" / "fmt.yml").write_text("ColumnLimit: 200\n", encoding="utf-8")
            res_cfg = evaluate_policy_guard(
                before, after, [], {},
                {"policy_guard": {"mode": "fail"}, "format": {"config": "cfg/fmt.yml"}},
                explicit_config=str(after / "cfg" / "ci.json"),
            )
            self.assertEqual(res_cfg.status, FAIL, res_cfg.to_dict())
            flagged = {i.file for i in res_cfg.issues}
            self.assertIn("cfg/ci.json", flagged)
            self.assertIn("cfg/fmt.yml", flagged)

    def test_incremental_policy_guard_short_circuits_policy_only_change(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            root = Path(directory) / "repo"
            out = Path(directory) / "out"
            root.mkdir()
            git(root, "init", "--quiet")
            (root / "app.c").write_text("int ok(void) { return 0; }\n", encoding="utf-8")
            (root / ".c-verify.json").write_text(json.dumps({
                "schema_version": 2,
                "policy_guard": {"mode": "fail"},
                "commands": [{"id": "must-not-run", "kind": "project_rule", "argv": [sys.executable, "-c", "raise SystemExit(99)"]}],
            }), encoding="utf-8")
            git(root, "add", ".")
            git(root, "-c", "user.name=Test", "-c", "user.email=t@e.invalid", "commit", "--quiet", "-m", "init")
            # Modify ONLY .c-verify.json (no C files changed, no compdb present!)
            (root / ".c-verify.json").write_text(json.dumps({
                "schema_version": 2,
                "policy_guard": {"mode": "off"},
                "commands": [{"id": "must-not-run", "kind": "project_rule", "argv": [sys.executable, "-c", "raise SystemExit(99)"]}],
            }), encoding="utf-8")
            code, doc = invoke(["--project-root", str(root), "--output-dir", str(out), "--git-modified", "--detail"])
            self.assertEqual(code, 1, doc)
            self.assertEqual([c["id"] for c in doc["checks"]], ["policy-guard"])

    def test_packed_ast_nested_array_and_pointer_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "proj"
            logs = Path(directory) / "logs"
            root.mkdir()
            src = root / "nested_arr.c"
            src.write_text(
                "#include <stdint.h>\n"
                "struct N { uint32_t x; };\n"
                "#pragma pack(1)\n"
                "struct F { uint8_t tag; struct N records[3]; struct N *ref; uint32_t word; };\n"
                "#pragma pack()\n"
                "uint32_t *bad_arr0(struct F *f) { return &f->records[0].x; }\n"
                "uint32_t *bad_arri(struct F *f, int i) { return &f->records[i].x; }\n"
                "uint32_t *good_ptr_deref(struct F *f) { return &f->ref->x; }\n",
                encoding="utf-8",
            )
            res = run_packed_escape_check(
                [src], root, Toolchain(SKILL_DIR),
                {"static": {"allow_without_compdb": True, "extra_args": []}, "compiler_diagnostics": {"mode": "required", "packed_escape": True}},
                60, logs, None, force_required=True,
            )
            self.assertEqual(res.status, FAIL, res.to_dict())
            lines = {issue.line for issue in res.issues}
            self.assertIn(6, lines, res.to_dict())
            self.assertIn(7, lines, res.to_dict())
            self.assertNotIn(8, lines, res.to_dict())

    def test_strict_clang_overrides_compdb_wno_vla_and_cpp17(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "proj"
            out = Path(directory) / "out"
            root.mkdir()
            src = root / "vla.cpp"
            src.write_text("int f(int n) { int a[n]; a[0] = 1; return a[0]; }\n", encoding="utf-8")
            compiler = Toolchain(SKILL_DIR).require("clang++")
            compdb = root / "compile_commands.json"
            compdb.write_text(json.dumps([{
                "directory": str(root), "file": str(src),
                "arguments": [str(compiler), "-std=c++17", "-Wno-vla", "-Wno-vla-cxx-extension", "-c", str(src), "-o", "vla.o"],
            }]), encoding="utf-8")
            (root / ".c-verify.json").write_text(json.dumps({
                "schema_version": 2,
                "static": {"compile_commands": "compile_commands.json"},
                "format": {"enabled": False},
                "cyclomatic": {"enabled": False},
                "compiler_diagnostics": {"mode": "auto", "packed_escape": False},
            }), encoding="utf-8")
            code, doc = invoke([
                "--project-root", str(root), "--output-dir", str(out),
                "-f", "vla.cpp", "--skip-cppcheck", "--strict-clang", "--detail",
            ])
            self.assertEqual(code, 1, doc)
            tidy = next(c for c in doc["checks"] if c["id"] == "clang-tidy")
            self.assertTrue(any("vla" in i["rule"] for i in tidy["issues"]), tidy)
            # --strict-clang must also enforce packed-alignment instead of silently skipping
            packed = next(c for c in doc["checks"] if c["id"] == "packed-alignment")
            self.assertEqual(packed["status"], PASS, packed)
            self.assertTrue(packed["required"], packed)

    def test_stack_usage_truncated_vcg_missing_root_and_vcg_dynamic(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.su").write_text("src/a.c:1:1:main\t100\tstatic\nsrc/a.c:5:1:child\t950\tstatic\n", encoding="utf-8")
            # 1. Truncated VCG edge must ERROR, never PASS
            (root / "trunc.vcg").write_text(
                'graph: { title: "cg"\n'
                'node: { title: "main" label: "main\\n100 bytes (static)" }\n'
                'node: { title: "child" label: "child\\n950 bytes (static)" }\n'
                'edge: { sourcename: "main" targetname: "child"\n',
                encoding="utf-8",
            )
            res_t = run_stack_usage({
                "enabled": True, "files": ["*.su"],
                "callgraph": {"file": "trunc.vcg", "format": "vcg", "require_complete_graph": True, "roots": [{"name": "main", "budget_bytes": 1000}]},
            }, root)
            self.assertEqual(res_t.status, ERROR, res_t.to_dict())

            # 2. Missing root in VCG under require_complete_graph must ERROR
            (root / "other.vcg").write_text('graph: { title: "cg"\nnode: { title: "unrelated" label: "unrelated\\n16 bytes (static)" }\n}\n', encoding="utf-8")
            res_m = run_stack_usage({
                "enabled": True, "files": ["*.su"],
                "callgraph": {"file": "other.vcg", "format": "vcg", "require_complete_graph": True, "roots": [{"name": "main", "budget_bytes": 1000}]},
            }, root)
            self.assertEqual(res_m.status, ERROR, res_m.to_dict())

            # 3. VCG dynamic node must FAIL
            (root / "dyn.vcg").write_text(
                'graph: { title: "cg"\n'
                'node: { title: "main" label: "main\\n40 bytes (dynamic)" }\n'
                '}\n',
                encoding="utf-8",
            )
            res_d = run_stack_usage({
                "enabled": True, "files": ["*.su"],
                "callgraph": {"file": "dyn.vcg", "format": "vcg", "roots": [{"name": "main", "budget_bytes": 1000}]},
            }, root)
            self.assertEqual(res_d.status, FAIL, res_d.to_dict())

            # 4. Duplicate JSON key in callgraph must ERROR
            (root / "dup.json").write_text('{"edges": {"main": ["child"], "main": []}}', encoding="utf-8")
            res_j = run_stack_usage({
                "enabled": True, "files": ["*.su"],
                "callgraph": {"file": "dup.json", "format": "json", "roots": [{"name": "main", "budget_bytes": 1000}]},
            }, root)
            self.assertEqual(res_j.status, ERROR, res_j.to_dict())

    def test_coverage_exact_rational_fraction(self):
        res = CheckResult("llvm-cov", "sufficiency", PASS, required=True)
        agg = {"lines": {"covered": 7504, "count": 10000, "percent": 75.04}, "branches": {"covered": 6000, "count": 10000, "percent": 60.0}}
        _check_coverage_threshold(res, "all", agg, {"lines": 75.04, "branches": 60.0})
        self.assertEqual(res.status, PASS, res.to_dict())
        self.assertEqual(res.issues, [], res.to_dict())

    def test_auto_split_case_collision_distinct_dirs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            out = Path(directory) / "out"
            root.mkdir()
            (root / "s.c").write_text("int f(void) { return 0; }\n", encoding="utf-8")
            db = root / "compile_commands.json"
            db.write_text(json.dumps([
                {"directory": str(root), "file": str(root / "s.c"), "output": "CMakeFiles/APP.dir/s.c.o", "arguments": ["clang", "-DA=1", "-c", "s.c", "-o", "CMakeFiles/APP.dir/s.c.o"]},
                {"directory": str(root), "file": str(root / "s.c"), "output": "CMakeFiles/app.dir/s.c.o", "arguments": ["clang", "-DB=1", "-c", "s.c", "-o", "CMakeFiles/app.dir/s.c.o"]},
            ]), encoding="utf-8")
            specs = split_mixed_compdb_auto(db, root, out)
            self.assertIsNotNone(specs)
            self.assertEqual(len(specs), 2)
            self.assertNotEqual(str(specs[0].compdb).lower(), str(specs[1].compdb).lower())


if __name__ == "__main__":
    unittest.main()

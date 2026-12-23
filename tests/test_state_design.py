"""Regression tests for OpenEmbeddLint v3.5.0 state-design AST rules and tightened defaults."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_DIR / "scripts"))

from cverify.cli import main  # noqa: E402
from cverify.execution import Toolchain  # noqa: E402


def invoke(argv: list[str]) -> tuple[int, dict]:
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv)
    return code, json.loads(buf.getvalue())


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _write_compdb(root: Path, files: list[Path], compiler: str) -> Path:
    entries = []
    for src in files:
        entries.append({
            "directory": str(root),
            "file": str(src),
            "arguments": [compiler, "-std=c11", "-c", str(src), "-o", str(root / (src.stem + ".o"))],
        })
    compdb = root / "compile_commands.json"
    compdb.write_text(json.dumps(entries, indent=2), encoding="utf-8")
    return compdb


class StateDesignTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="oel-v350-", ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name) / "repo"
        self.out = Path(self._tmp.name) / "out"
        self.root.mkdir()
        self.out.mkdir()
        self.tc = Toolchain(SKILL_DIR)
        self.clang = str(self.tc.require("clang"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _base_args(self, compdb: Path, *files: str) -> list[str]:
        return [
            "--project-root", str(self.root),
            "--compdb", str(compdb),
            "--output-dir", str(self.out),
            "--skip-cppcheck",
            "--skip-format",
            "--skip-cyclomatic",
            "--detail",
            *[arg for f in files for arg in ("-f", f)],
        ]

    def test_local_variable_threshold_tightened_to_10_with_hint(self) -> None:
        ok_src = self.root / "locals_ok.c"
        ok_src.write_text(
            "int sum_ten(int seed) {\n"
            "    int val01 = seed + 1; int val02 = val01 + 1; int val03 = val02 + 1; int val04 = val03 + 1; int val05 = val04 + 1;\n"
            "    int val06 = val05 + 1; int val07 = val06 + 1; int val08 = val07 + 1; int val09 = val08 + 1; int val10 = val09 + 1;\n"
            "    return val01 + val02 + val03 + val04 + val05 + val06 + val07 + val08 + val09 + val10;\n"
            "}\n",
            encoding="utf-8",
        )
        bad_src = self.root / "locals_bad.c"
        bad_src.write_text(
            "int sum_eleven(int seed) {\n"
            "    int val01 = seed + 1; int val02 = val01 + 1; int val03 = val02 + 1; int val04 = val03 + 1; int val05 = val04 + 1;\n"
            "    int val06 = val05 + 1; int val07 = val06 + 1; int val08 = val07 + 1; int val09 = val08 + 1; int val10 = val09 + 1;\n"
            "    int val11 = val10 + 1;\n"
            "    return val01 + val02 + val03 + val04 + val05 + val06 + val07 + val08 + val09 + val10 + val11;\n"
            "}\n",
            encoding="utf-8",
        )
        compdb = _write_compdb(self.root, [ok_src, bad_src], self.clang)

        code_ok, doc_ok = invoke(self._base_args(compdb, "locals_ok.c"))
        tidy_ok = next(c for c in doc_ok["checks"] if c["id"] == "clang-tidy")
        self.assertFalse(any(i["rule"] == "readability-function-size" for i in tidy_ok["issues"]), (code_ok, tidy_ok))

        code_bad, doc_bad = invoke(self._base_args(compdb, "locals_bad.c"))
        self.assertEqual(code_bad, 1, doc_bad)
        tidy_bad = next(c for c in doc_bad["checks"] if c["id"] == "clang-tidy")
        fn_issues = [i for i in tidy_bad["issues"] if i["rule"] == "readability-function-size"]
        self.assertTrue(fn_issues, tidy_bad)
        self.assertTrue(any("11 variables (threshold 10)" in n["message"] for n in fn_issues[0]["notes"]), fn_issues[0])
        from cverify.report import compact_document
        compact = compact_document(doc_bad, limit=0)
        compact_fn = [
            iss for chk in compact.get("findings", []) for iss in chk.get("issues", [])
            if iss["rule"] == "readability-function-size"
        ]
        self.assertTrue(compact_fn and "FSM" in compact_fn[0].get("hint", ""), compact_fn)

    def test_external_mutable_globals_tentative_defs_const_and_exemptions(self) -> None:
        src = self.root / "globals.c"
        src.write_text(
            "#include <stdint.h>\n"
            "extern int pure_extern_decl;\n"
            "const int const_global = 7;\n"
            "static const uint16_t const_lut[4] = {1U, 2U, 3U, 4U};\n"
            "int *const const_ptr_to_mut = 0;\n"
            "__attribute__((section(\"autoInit\"))) const void *auto_sec_var = 0;\n"
            "const void *autoInitParam_0[] = {0};\n"
            "int tentative_ext_global;\n"
            "extern int initialized_ext_global = 1;\n"
            "const int *mutable_ptr_to_const;\n"
            "int use_globals(void) {\n"
            "    return pure_extern_decl + const_global + (int)const_lut[0] + (const_ptr_to_mut != 0) + (auto_sec_var != 0) + (autoInitParam_0[0] != 0) + tentative_ext_global + initialized_ext_global + (mutable_ptr_to_const != 0);\n"
            "}\n",
            encoding="utf-8",
        )
        (self.root / ".c-verify.json").write_text(
            json.dumps({
                "schema_version": 2,
                "state_design": {
                    "exempt_symbol_prefixes": ["autoInitParam"],
                },
            }),
            encoding="utf-8",
        )
        compdb = _write_compdb(self.root, [src], self.clang)
        code, doc = invoke([*self._base_args(compdb, "globals.c"), "--skip-clang-tidy"])
        self.assertEqual(code, 1, doc)
        sd = next(c for c in doc["checks"] if c["id"] == "state-design")
        self.assertEqual(sd["status"], "FAIL", sd)
        flagged = sorted(i["metric"]["entity"] for i in sd["issues"] if i["rule"] == "oel-external-mutable-global")
        self.assertEqual(
            flagged,
            [
                "global:globals.c:initialized_ext_global",
                "global:globals.c:mutable_ptr_to_const",
                "global:globals.c:tentative_ext_global",
            ],
            sd["issues"],
        )

    def test_struct_fields_bools_typedef_and_packed_exemption(self) -> None:
        src = self.root / "structs.c"
        src.write_text(
            "#include <stdbool.h>\n"
            "#include <stdint.h>\n"
            "typedef struct {\n"
            "    int f1; int f2; int f3; int f4; int f5; int f6;\n"
            "    int f7; int f8; int f9; int f10; int f11; int f12;\n"
            "} OkTwelve_T;\n"
            "typedef struct {\n"
            "    int f1; int f2; int f3; int f4; int f5; int f6;\n"
            "    int f7; int f8; int f9; int f10; int f11; int f12; int f13;\n"
            "    bool b1; bool b2; bool b3; bool b4;\n"
            "} BloatedCtx_T;\n"
            "#pragma pack(push, 1)\n"
            "typedef struct {\n"
            "    uint8_t h1; uint32_t w1; uint8_t h2; uint32_t w2;\n"
            "    uint8_t h3; uint32_t w3; uint8_t h4; uint32_t w4;\n"
            "    uint8_t h5; uint32_t w5; uint8_t h6; uint32_t w6;\n"
            "    uint8_t h7; uint32_t w7; bool b1; bool b2; bool b3; bool b4;\n"
            "} PackedWireFrame_T;\n"
            "#pragma pack(pop)\n"
            "struct __attribute__((packed)) AttrPackedWire_S {\n"
            "    uint8_t a1; uint16_t a2; uint8_t a3; uint16_t a4;\n"
            "    uint8_t a5; uint16_t a6; uint8_t a7; uint16_t a8;\n"
            "    uint8_t a9; uint16_t a10; uint8_t a11; uint16_t a12;\n"
            "    uint8_t a13; bool b1; bool b2; bool b3; bool b4;\n"
            "};\n"
            "int touch_structs(const OkTwelve_T *a, const BloatedCtx_T *b, const PackedWireFrame_T *c, const struct AttrPackedWire_S *d) {\n"
            "    return a->f1 + b->f1 + (int)c->h1 + (int)d->a1;\n"
            "}\n",
            encoding="utf-8",
        )
        compdb = _write_compdb(self.root, [src], self.clang)
        code, doc = invoke([*self._base_args(compdb, "structs.c"), "--skip-clang-tidy"])
        self.assertEqual(code, 1, doc)
        sd = next(c for c in doc["checks"] if c["id"] == "state-design")
        rules_entities = {(i["rule"], i["metric"]["entity"]): i for i in sd["issues"]}
        self.assertIn(("oel-struct-field-count", "struct_fields:structs.c:BloatedCtx_T"), rules_entities)
        self.assertIn(("oel-struct-bool-count", "struct_bools:structs.c:BloatedCtx_T"), rules_entities)
        self.assertEqual(len(rules_entities), 2, rules_entities)
        field_msg = rules_entities[("oel-struct-field-count", "struct_fields:structs.c:BloatedCtx_T")]["message"]
        bool_msg = rules_entities[("oel-struct-bool-count", "struct_bools:structs.c:BloatedCtx_T")]["message"]
        self.assertIn("FSM", field_msg)
        self.assertIn("avoid opaque bitmasks", field_msg)
        self.assertLessEqual(len(field_msg), 240)
        self.assertIn("FSM enum state", bool_msg)
        self.assertLessEqual(len(bool_msg), 240)

    def test_file_static_and_bool_counts_with_tentative_definitions(self) -> None:
        src = self.root / "statics.c"
        src.write_text(
            "#include <stdbool.h>\n"
            "#include <stdint.h>\n"
            "static const uint16_t lut[4] = {1U, 2U, 3U, 4U};\n"
            "static int s1;\n"
            "static int s2;\n"
            "static int s3;\n"
            "static int s4;\n"
            "static bool sb1;\n"
            "static bool sb2;\n"
            "static bool sb3;\n"
            "int read_statics(void) {\n"
            "    return (int)lut[0] + s1 + s2 + s3 + s4 + (int)sb1 + (int)sb2 + (int)sb3;\n"
            "}\n",
            encoding="utf-8",
        )
        compdb = _write_compdb(self.root, [src], self.clang)
        code, doc = invoke([*self._base_args(compdb, "statics.c"), "--skip-clang-tidy"])
        self.assertEqual(code, 1, doc)
        sd = next(c for c in doc["checks"] if c["id"] == "state-design")
        by_rule = {i["rule"]: i for i in sd["issues"]}
        self.assertEqual(by_rule["oel-file-static-count"]["metric"]["value"], 7)
        self.assertEqual(by_rule["oel-file-static-count"]["metric"]["threshold"], 6)
        self.assertEqual(by_rule["oel-file-static-bool-count"]["metric"]["value"], 3)
        self.assertEqual(by_rule["oel-file-static-bool-count"]["metric"]["threshold"], 2)

    def test_incremental_existing_worsened_resolved_and_policy_guard(self) -> None:
        _git(self.root, "init")
        _git(self.root, "config", "user.email", "test@example.com")
        _git(self.root, "config", "user.name", "Test")

        src = self.root / "mod.c"
        base_code = (
            "#include <stdbool.h>\n"
            "typedef struct {\n"
            "    int f1; int f2; int f3; int f4; int f5; int f6;\n"
            "    int f7; int f8; int f9; int f10; int f11; int f12;\n"
            "    int f13; int f14;\n"
            "} LegacyCtx_T;\n"
            "int read_ctx(const LegacyCtx_T *ctx) {\n"
            "    return ctx->f1;\n"
            "}\n"
        )
        src.write_text(base_code, encoding="utf-8")
        cfg_file = self.root / ".c-verify.json"
        cfg_file.write_text(json.dumps({"schema_version": 2, "policy_guard": {"mode": "fail"}}), encoding="utf-8")
        _git(self.root, "add", "mod.c", ".c-verify.json")
        _git(self.root, "commit", "-m", "baseline")
        compdb = _write_compdb(self.root, [src], self.clang)

        # 1) Unrelated change leaving 14-field LegacyCtx_T unchanged -> existing, gate PASS.
        src.write_text(base_code.replace("return ctx->f1;", "return ctx->f2;"), encoding="utf-8")
        code1, doc1 = invoke([*self._base_args(compdb, "mod.c"), "--skip-clang-tidy", "--baseline", "HEAD", "--no-cache"])
        self.assertEqual(code1, 0, doc1)
        self.assertEqual(doc1["gate"]["status"], "PASS", doc1["gate"])
        self.assertEqual(doc1["gate"]["counts"]["existing"], 1, doc1["gate"])

        # 2) Adding +1 field to already bloated 14-field LegacyCtx_T -> worsened, gate FAIL.
        src.write_text(base_code.replace("int f14;\n", "int f14; int f15;\n"), encoding="utf-8")
        code2, doc2 = invoke([*self._base_args(compdb, "mod.c"), "--skip-clang-tidy", "--baseline", "HEAD", "--no-cache"])
        self.assertEqual(code2, 1, doc2)
        self.assertEqual(doc2["gate"]["status"], "FAIL", doc2["gate"])
        self.assertEqual(doc2["gate"]["counts"]["worsened"], 1, doc2["gate"])

        # 3) Shrinking LegacyCtx_T from 14 -> 12 fields -> resolved, gate PASS.
        src.write_text(base_code.replace("    int f13; int f14;\n", ""), encoding="utf-8")
        code3, doc3 = invoke([*self._base_args(compdb, "mod.c"), "--skip-clang-tidy", "--baseline", "HEAD", "--no-cache"])
        self.assertEqual(code3, 0, doc3)
        self.assertEqual(doc3["gate"]["status"], "PASS", doc3["gate"])
        self.assertEqual(doc3["gate"]["counts"]["resolved"], 1, doc3["gate"])

        # 4) Attempting to relax max_struct_fields in .c-verify.json -> blocked by policy_guard.
        src.write_text(base_code.replace("int f14;\n", "int f14; int f15;\n"), encoding="utf-8")
        cfg_file.write_text(
            json.dumps({"schema_version": 2, "policy_guard": {"mode": "fail"}, "state_design": {"max_struct_fields": 30}}),
            encoding="utf-8",
        )
        code4, doc4 = invoke([*self._base_args(compdb, "mod.c"), "--skip-clang-tidy", "--baseline", "HEAD", "--no-cache"])
        self.assertEqual(code4, 1, doc4)
        self.assertIn("policy-guard", doc4["gate"]["required_failures"], doc4["gate"])

    def test_two_pass_attribution_prevents_domino_unattributed_cascade(self) -> None:
        from cverify.incremental.attribution import compare_reports

        before_dir = self.root / "b_domino"
        after_dir = self.root / "a_domino"
        before_dir.mkdir()
        after_dir.mkdir()
        (before_dir / "a.c").write_text(
            "int top_old(int x) { return x; }\n"
            "int keep1(int x) { return x; }\n"
            "int keep2(int x) { return x; }\n"
            "int keep3(int x) { return x; }\n",
            encoding="utf-8",
        )
        (after_dir / "a.c").write_text(
            "int top_new_a(int x) { return x; }\n"
            "int top_new_b(int x) { return x; }\n"
            "int keep1(int x) { return x; }\n"
            "int keep2(int x) { return x; }\n"
            "int keep3(int x) { return x; }\n",
            encoding="utf-8",
        )

        def _make_doc(lines: list[int]) -> dict:
            return {
                "summary": {"complete": True},
                "checks": [{
                    "id": "clang-tidy",
                    "status": "FAIL",
                    "issues": [
                        {
                            "file": "a.c",
                            "line": ln,
                            "column": 22,
                            "rule": "readability-implicit-bool-conversion",
                            "severity": "error",
                            "message": "implicit conversion 'int' -> 'bool'",
                            "notes": [],
                        }
                        for ln in lines
                    ],
                }],
            }

        # Baseline had identical warnings on lines 2, 3, 4; current shifted them to lines 3, 4, 5
        # and introduced a new warning on modified line 2 above them.
        gate = compare_reports(_make_doc([2, 3, 4]), _make_doc([2, 3, 4, 5]), before_dir, after_dir)
        self.assertEqual(gate["counts"]["existing"], 3, gate)
        self.assertEqual(gate["counts"]["new"], 1, gate)
        self.assertEqual(gate["counts"]["unattributed"], 0, gate)

    def test_verify_origin_ignores_unrelated_non_source_mutation_and_names_source_mutation(self) -> None:
        from cverify.incremental.runner import verify_origin
        from cverify.incremental.snapshots import file_digest, git
        import hashlib

        _git(self.root, "init")
        _git(self.root, "config", "user.email", "test@example.com")
        _git(self.root, "config", "user.name", "Test")
        src = self.root / "app.c"
        note = self.root / "scratch.log"
        src.write_text("int ok(void) { return 0; }\n", encoding="utf-8")
        note.write_text("v1\n", encoding="utf-8")
        _git(self.root, "add", "app.c")
        _git(self.root, "commit", "-m", "init")

        idx_digest = hashlib.sha256(git(self.root, "ls-files", "--stage", "-z")).hexdigest()
        head_sha = git(self.root, "rev-parse", "HEAD").decode().strip()
        identity = {"index_digest": idx_digest, "current_commit": head_sha}
        manifest = {"app.c": file_digest(src), "scratch.log": file_digest(note)}

        # Mutating an unrelated non-source file during a quick scan should not invalidate the C/C++ gate.
        note.write_text("v2\n", encoding="utf-8")
        gaps_ok = verify_origin(self.root, identity, manifest, staged=False, timeout=30, watched_files={"app.c"})
        self.assertEqual(gaps_ok, [])

        # Mutating an actual verified C source file must still invalidate the gate and name the file.
        src.write_text("int ok(void) { return 1; }\n", encoding="utf-8")
        gaps_bad = verify_origin(self.root, identity, manifest, staged=False, timeout=30, watched_files={"app.c"})
        self.assertEqual(len(gaps_bad), 1)
        self.assertIn("worktree inputs changed after the verification snapshot was captured: app.c", gaps_bad[0])

    def test_cross_tu_header_worsening_is_order_independent(self) -> None:
        _git(self.root, "init")
        _git(self.root, "config", "user.email", "test@example.com")
        _git(self.root, "config", "user.name", "Test")
        hdr = self.root / "shared.h"
        tu_a = self.root / "tu_a.c"
        tu_b = self.root / "tu_b.c"
        hdr.write_text(
            "typedef struct {\n"
            "    int f1; int f2; int f3; int f4; int f5; int f6;\n"
            "    int f7; int f8; int f9; int f10; int f11; int f12; int f13;\n"
            "} Shared_T;\n",
            encoding="utf-8",
        )
        tu_a.write_text('#include "shared.h"\nint use_a(const Shared_T *s) { return s->f1; }\n', encoding="utf-8")
        tu_b.write_text('#include "shared.h"\nint use_b(const Shared_T *s) { return s->f2; }\n', encoding="utf-8")
        _git(self.root, "add", "shared.h", "tu_a.c", "tu_b.c")
        _git(self.root, "commit", "-m", "base")

        # tu_b defines EXTRA_FIELD=1 while tu_a does not -> after editing shared.h, tu_a has 13 and tu_b has 14 fields.
        hdr.write_text(
            "typedef struct {\n"
            "    int f1; int f2; int f3; int f4; int f5; int f6;\n"
            "    int f7; int f8; int f9; int f10; int f11; int f12; int f13;\n"
            "#ifdef EXTRA_FIELD\n"
            "    int f14;\n"
            "#endif\n"
            "} Shared_T;\n",
            encoding="utf-8",
        )
        entries = [
            {"directory": str(self.root), "file": str(tu_a), "arguments": [self.clang, "-std=c11", "-c", str(tu_a), "-o", str(self.root / "tu_a.o")]},
            {"directory": str(self.root), "file": str(tu_b), "arguments": [self.clang, "-std=c11", "-DEXTRA_FIELD=1", "-c", str(tu_b), "-o", str(self.root / "tu_b.o")]},
        ]
        compdb = self.root / "compile_commands.json"
        compdb.write_text(json.dumps(entries, indent=2), encoding="utf-8")

        for order in (("tu_a.c", "tu_b.c"), ("tu_b.c", "tu_a.c")):
            code, doc = invoke([*self._base_args(compdb, *order), "--skip-clang-tidy", "--baseline", "HEAD", "--no-cache"])
            self.assertEqual(code, 1, (order, doc["gate"]))
            self.assertEqual(doc["gate"]["status"], "FAIL", (order, doc["gate"]))
            self.assertEqual(doc["gate"]["counts"]["worsened"], 1, (order, doc["gate"]))

    def test_partial_compdb_coverage_with_required_state_design_errors(self) -> None:
        f1 = self.root / "covered.c"
        f2 = self.root / "missing.c"
        f1.write_text("int ok_one(void) { return 0; }\n", encoding="utf-8")
        f2.write_text("int ok_two(void) { return 0; }\n", encoding="utf-8")
        compdb = _write_compdb(self.root, [f1], self.clang)
        (self.root / ".c-verify.json").write_text(
            json.dumps({"schema_version": 2, "state_design": {"required": True}}),
            encoding="utf-8",
        )
        code, doc = invoke([*self._base_args(compdb, "covered.c", "missing.c"), "--skip-clang-tidy"])
        self.assertEqual(code, 2, doc)
        sd = next(c for c in doc["checks"] if c["id"] == "state-design")
        self.assertEqual(sd["status"], "ERROR", sd)
        self.assertIn("missing.c", sd["reason"])

    def test_p1_edge_cases_extern_c_header_static_packed_bytes_section_and_override(self) -> None:
        hdr = self.root / "edge.h"
        hdr.write_text(
            "#include <stdbool.h>\n"
            "#include <stdint.h>\n"
            "static bool hb1;\n"
            "static bool hb2;\n"
            "static bool hb3;\n"
            "#pragma pack(push, 1)\n"
            "typedef struct {\n"
            "    uint8_t b01; uint8_t b02; uint8_t b03; uint8_t b04;\n"
            "    uint8_t b05; uint8_t b06; uint8_t b07; uint8_t b08;\n"
            "    uint8_t b09; uint8_t b10; uint8_t b11; uint8_t b12;\n"
            "    uint8_t b13; bool bf1; bool bf2; bool bf3; bool bf4;\n"
            "} PureBytePacked_T;\n"
            "#pragma pack(pop)\n"
            "typedef struct {\n"
            "    int f1; int f2; int f3; int f4; int f5; int f6;\n"
            "    int f7; int f8; int f9; int f10; int f11; int f12;\n"
            "    union { int u1; int u2; };\n"
            "} StructWithAnonUnion_T;\n"
            "typedef struct {\n"
            "    int f1; int f2; int f3; int f4; int f5; int f6;\n"
            "    int f7; int f8; int f9; int f10; int f11; int f12; int f13;\n"
            "} VeryLongStructNameExceedingOneHundredCharactersForVerifyingTwoHundredFortyCharacterDiagnosticLengthCap_T;\n",
            encoding="utf-8",
        )
        src_c = self.root / "edge_c.c"
        src_c.write_text(
            '#include "edge.h"\n'
            "enum { section = 8 };\n"
            "int aligned_not_section __attribute__((aligned(section)));\n"
            "int tentative_then_section;\n"
            'int tentative_then_section __attribute__((section("autoInit"))) = 1;\n'
            "int use_edge_c(const PureBytePacked_T *p, const StructWithAnonUnion_T *u, const VeryLongStructNameExceedingOneHundredCharactersForVerifyingTwoHundredFortyCharacterDiagnosticLengthCap_T *v) {\n"
            "    return aligned_not_section + tentative_then_section + (int)hb1 + (int)hb2 + (int)hb3 + (int)p->b01 + u->f1 + v->f1;\n"
            "}\n",
            encoding="utf-8",
        )
        src_cpp = self.root / "edge_cpp.cpp"
        src_cpp.write_text(
            'extern "C" int single_extern_c_decl;\n'
            "namespace detail {\n"
            "struct NamespacedBloat {\n"
            "    int f1; int f2; int f3; int f4; int f5; int f6;\n"
            "    int f7; int f8; int f9; int f10; int f11; int f12; int f13;\n"
            "};\n"
            "}\n"
            "int use_edge_cpp(const detail::NamespacedBloat *n) {\n"
            "    return single_extern_c_decl + n->f1;\n"
            "}\n",
            encoding="utf-8",
        )
        clangxx = str(self.tc.require("clang++"))
        entries = [
            {
                "directory": str(self.root),
                "file": str(src_c),
                "arguments": [self.clang, "-std=c11", "-c", str(src_c), "-o", str(self.root / "edge_c.o")],
            },
            {
                "directory": str(self.root),
                "file": str(src_cpp),
                "arguments": [clangxx, "-std=c++17", "-c", str(src_cpp), "-o", str(self.root / "edge_cpp.o")],
            },
        ]
        compdb = self.root / "compile_commands.json"
        compdb.write_text(json.dumps(entries, indent=2), encoding="utf-8")

        code, doc = invoke([*self._base_args(compdb, "edge_c.c", "edge_cpp.cpp"), "--skip-clang-tidy"])
        self.assertEqual(code, 1, doc)
        sd = next(c for c in doc["checks"] if c["id"] == "state-design")
        by_rule_entity = {(i["rule"], i["metric"]["entity"]): i for i in sd["issues"]}

        # Header static bools must be caught; pure-byte #pragma pack(1) struct must be exempted.
        self.assertIn(("oel-file-static-bool-count", "file_static_bools:edge.h"), by_rule_entity)
        self.assertFalse(any("PureBytePacked_T" in ent for _, ent in by_rule_entity), by_rule_entity)
        # Anonymous union pushes StructWithAnonUnion_T to 13 direct members; namespaced struct caught.
        self.assertIn(("oel-struct-field-count", "struct_fields:edge.h:StructWithAnonUnion_T"), by_rule_entity)
        self.assertIn(("oel-struct-field-count", "struct_fields:edge_cpp.cpp:detail::NamespacedBloat"), by_rule_entity)
        # Single-statement `extern "C" int single_extern_c_decl;` and merged section definition must NOT be flagged.
        self.assertFalse(any("single_extern_c_decl" in ent for _, ent in by_rule_entity), by_rule_entity)
        self.assertFalse(any("tentative_then_section" in ent for _, ent in by_rule_entity), by_rule_entity)
        # `aligned(section)` is NOT a section attribute and MUST be flagged.
        self.assertIn(("oel-external-mutable-global", "global:edge_c.c:aligned_not_section"), by_rule_entity)
        # Even 100+ char struct names must stay <= 240 chars.
        long_issue = next(v for (r, e), v in by_rule_entity.items() if r == "oel-struct-field-count" and "VeryLongStructName" in e)
        self.assertLessEqual(len(long_issue["message"]), 240, long_issue["message"])

    def test_report_only_upgraded_via_severity_overrides_fails_scan(self) -> None:
        src = self.root / "upgrade.c"
        src.write_text("int mutable_g = 1;\nint read_g(void) { return mutable_g; }\n", encoding="utf-8")
        (self.root / ".c-verify.json").write_text(
            json.dumps({
                "schema_version": 2,
                "state_design": {"policy": "report_only"},
                "severity_overrides": [{"check": "oel-external-mutable-global", "severity": "error"}],
            }),
            encoding="utf-8",
        )
        compdb = _write_compdb(self.root, [src], self.clang)
        code, doc = invoke([*self._base_args(compdb, "upgrade.c"), "--skip-clang-tidy"])
        self.assertEqual(code, 1, doc)
        sd = next(c for c in doc["checks"] if c["id"] == "state-design")
        self.assertEqual(sd["status"], "FAIL", sd)

    def test_same_coord_different_traces_and_column_drift_no_steal(self) -> None:
        from cverify.incremental.attribution import compare_reports

        bdir = self.root / "b_trace"
        adir = self.root / "a_trace"
        bdir.mkdir()
        adir.mkdir()
        code_txt = "int f(int x) { return x; }\n"
        (bdir / "t.c").write_text(code_txt, encoding="utf-8")
        (adir / "t.c").write_text(code_txt, encoding="utf-8")

        # 1) Same line/col with two distinct traces unchanged -> both existing, 0 unattributed.
        doc_same = {
            "summary": {"complete": True},
            "checks": [{
                "id": "clang-tidy",
                "status": "FAIL",
                "issues": [
                    {"file": "t.c", "line": 1, "column": 5, "rule": "clang-analyzer-core.DivideZero", "severity": "error", "message": "Division by zero", "notes": [{"file": "t.c", "line": 1, "column": 1, "message": "path A"}]},
                    {"file": "t.c", "line": 1, "column": 5, "rule": "clang-analyzer-core.DivideZero", "severity": "error", "message": "Division by zero", "notes": [{"file": "t.c", "line": 1, "column": 2, "message": "path B"}]},
                ],
            }],
        }
        gate1 = compare_reports(doc_same, doc_same, bdir, adir)
        self.assertEqual(gate1["counts"]["existing"], 2, gate1)
        self.assertEqual(gate1["counts"]["unattributed"], 0, gate1)

        # 2) Baseline col 5, current has col 6 (new) before col 5 (unchanged) -> col 5 must claim baseline col 5, not get stolen by col 6.
        base_col = {
            "summary": {"complete": True},
            "checks": [{
                "id": "clang-tidy",
                "status": "FAIL",
                "issues": [{"file": "t.c", "line": 1, "column": 5, "rule": "readability-implicit-bool-conversion", "severity": "error", "message": "implicit conversion 'int' -> 'bool'", "notes": []}],
            }],
        }
        curr_col = {
            "summary": {"complete": True},
            "checks": [{
                "id": "clang-tidy",
                "status": "FAIL",
                "issues": [
                    {"file": "t.c", "line": 1, "column": 6, "rule": "readability-implicit-bool-conversion", "severity": "error", "message": "implicit conversion 'int' -> 'bool'", "notes": []},
                    {"file": "t.c", "line": 1, "column": 5, "rule": "readability-implicit-bool-conversion", "severity": "error", "message": "implicit conversion 'int' -> 'bool'", "notes": []},
                ],
            }],
        }
        gate2 = compare_reports(base_col, curr_col, bdir, adir)
        self.assertEqual(gate2["counts"]["existing"], 1, gate2)
        self.assertEqual(gate2["counts"]["new"], 1, gate2)
        self.assertEqual(gate2["counts"]["unattributed"], 0, gate2)

    def test_pragma_pack_preprocessing_cross_include_macro_section_and_namespaces(self) -> None:
        packed_inc = self.root / "cross_packed.h"
        packed_inc.write_text(
            "#include <stdbool.h>\n"
            "#include <stdint.h>\n"
            "typedef struct {\n"
            "    uint8_t b01; uint8_t b02; uint8_t b03; uint8_t b04;\n"
            "    uint8_t b05; uint8_t b06; uint8_t b07; uint8_t b08;\n"
            "    uint8_t b09; uint8_t b10; uint8_t b11; uint8_t b12;\n"
            "    uint8_t b13; bool bf1; bool bf2; bool bf3; bool bf4;\n"
            "} CrossIncludePureBytePacked_T;\n"
            "typedef struct {\n"
            "    uint8_t h1; uint32_t w1; uint8_t h2; uint32_t w2;\n"
            "    uint8_t h3; uint32_t w3; uint8_t h4; uint32_t w4;\n"
            "    uint8_t h5; uint32_t w5; uint8_t h6; uint32_t w6; uint8_t h7;\n"
            "} CrossIncludeMixedPacked_T;\n",
            encoding="utf-8",
        )
        src_c = self.root / "preproc_edge.c"
        src_c.write_text(
            "#include <stdbool.h>\n"
            "#include <stdint.h>\n"
            "#define MY_SEC \"autoInit\"\n"
            "int macro_sec_global __attribute__((section(MY_SEC))) = 1;\n"
            "#if 0\n"
            "#pragma pack(push, 1)\n"
            "#endif\n"
            "/* #pragma pack(1) */\n"
            "typedef struct {\n"
            "    int f1; int f2; int f3; int f4; int f5; int f6;\n"
            "    int f7; int f8; int f9; int f10; int f11; int f12; int f13;\n"
            "} NotPackedAfterIf0_T;\n"
            "typedef struct {\n"
            "    uint8_t b01; uint8_t b02; uint8_t b03; uint8_t b04;\n"
            "    uint8_t b05; uint8_t b06; uint8_t b07; uint8_t b08;\n"
            "    uint8_t b09; uint8_t b10; uint8_t b11; uint8_t b12; uint8_t b13;\n"
            "} NotPackedPureByteAfterIf0_T;\n"
            "#pragma pack(push, 1)\n"
            '#include "cross_packed.h"\n'
            "#pragma pack(pop)\n"
            "int use_preproc(const NotPackedAfterIf0_T *a, const NotPackedPureByteAfterIf0_T *b, const CrossIncludePureBytePacked_T *c, const CrossIncludeMixedPacked_T *d) {\n"
            "    return macro_sec_global + a->f1 + (int)b->b01 + (int)c->b01 + (int)d->h1;\n"
            "}\n",
            encoding="utf-8",
        )
        src_cpp = self.root / "ns_globals.cpp"
        src_cpp.write_text(
            "namespace A { int g = 1; }\n"
            "namespace B { int g = 2; }\n"
            "int use_ns(void) { return A::g + B::g; }\n",
            encoding="utf-8",
        )
        clangxx = str(self.tc.require("clang++"))
        entries = [
            {"directory": str(self.root), "file": str(src_c), "arguments": [self.clang, "-std=c11", "-c", str(src_c), "-o", str(self.root / "preproc_edge.o")]},
            {"directory": str(self.root), "file": str(src_cpp), "arguments": [clangxx, "-std=c++17", "-c", str(src_cpp), "-o", str(self.root / "ns_globals.o")]},
        ]
        compdb = self.root / "compile_commands.json"
        compdb.write_text(json.dumps(entries, indent=2), encoding="utf-8")

        code, doc = invoke([*self._base_args(compdb, "preproc_edge.c", "ns_globals.cpp"), "--skip-clang-tidy"])
        self.assertEqual(code, 1, doc)
        sd = next(c for c in doc["checks"] if c["id"] == "state-design")
        entities = {(i["rule"], i["metric"]["entity"]) for i in sd["issues"]}

        # Both non-packed structs after #if 0 / block comment must be flagged.
        self.assertIn(("oel-struct-field-count", "struct_fields:preproc_edge.c:NotPackedAfterIf0_T"), entities)
        self.assertIn(("oel-struct-field-count", "struct_fields:preproc_edge.c:NotPackedPureByteAfterIf0_T"), entities)
        # Both cross-include packed structs (mixed and pure-byte) must be exempted.
        self.assertFalse(any("CrossIncludePureBytePacked_T" in ent for _, ent in entities), entities)
        self.assertFalse(any("CrossIncludeMixedPacked_T" in ent for _, ent in entities), entities)
        # Macro-arg section attribute must be exempted.
        self.assertFalse(any("macro_sec_global" in ent for _, ent in entities), entities)
        # Namespaced globals must produce distinct qualified entity keys A::g and B::g.
        self.assertIn(("oel-external-mutable-global", "global:ns_globals.cpp:A::g"), entities)
        self.assertIn(("oel-external-mutable-global", "global:ns_globals.cpp:B::g"), entities)

    def test_out_of_namespace_definitions_template_spec_aligned_section_fn_and_pack2(self) -> None:
        _git(self.root, "init")
        _git(self.root, "config", "user.email", "test@example.com")
        _git(self.root, "config", "user.name", "Test")
        src = self.root / "out_ns.cpp"
        base_cpp = (
            "#include <stdint.h>\n"
            "namespace A { extern int g; }\n"
            "namespace B { extern int g; }\n"
            "int A::g = 1;\n"
            "constexpr int section(int x) { return x * 8; }\n"
            "int aligned_call __attribute__((aligned(section(1)))) = 1;\n"
            "#pragma pack(push, 2)\n"
            "struct Pack2Shorts {\n"
            "    int16_t s01; int16_t s02; int16_t s03; int16_t s04;\n"
            "    int16_t s05; int16_t s06; int16_t s07; int16_t s08;\n"
            "    int16_t s09; int16_t s10; int16_t s11; int16_t s12; int16_t s13;\n"
            "};\n"
            "#pragma pack(pop)\n"
            "#pragma pack(push, 1)\n"
            "struct __attribute__((aligned(4))) Pack1Aligned4 {\n"
            "    uint8_t a01; uint32_t w01; uint8_t a02; uint32_t w02;\n"
            "    uint8_t a03; uint32_t w03; uint8_t a04; uint32_t w04;\n"
            "    uint8_t a05; uint32_t w05; uint8_t a06; uint32_t w06; uint8_t a07;\n"
            "};\n"
            "#pragma pack(pop)\n"
            "template <typename T> struct Box { int v; };\n"
            "template <> struct Box<int> {\n"
            "    int f1; int f2; int f3; int f4; int f5; int f6;\n"
            "    int f7; int f8; int f9; int f10; int f11; int f12; int f13;\n"
            "};\n"
            "typedef struct { int a1; int a2; int a3; int a4; int a5; int a6; int a7; int a8; int a9; int a10; int a11; int a12; int a13; } SameLineA; typedef struct { int b1; int b2; int b3; int b4; int b5; int b6; int b7; int b8; int b9; int b10; int b11; int b12; int b13; } SameLineB;\n"
            "int use_out_ns(const Pack2Shorts *p2, const Pack1Aligned4 *p1, const Box<int> *bx, const SameLineA *sa, const SameLineB *sb) {\n"
            "    return A::g + aligned_call + p2->s01 + (int)p1->a01 + bx->f1 + sa->a1 + sb->b1;\n"
            "}\n"
        )
        src.write_text(base_cpp, encoding="utf-8")
        _git(self.root, "add", "out_ns.cpp")
        _git(self.root, "commit", "-m", "base")

        # Add out-of-namespace definition `int B::g = 2;`: must be classified as new=1, gate FAIL!
        src.write_text(
            base_cpp.replace("int A::g = 1;\n", "int A::g = 1;\nint B::g = 2;\n")
                    .replace("return A::g +", "return A::g + B::g +"),
            encoding="utf-8",
        )
        clangxx = str(self.tc.require("clang++"))
        compdb = self.root / "compile_commands.json"
        compdb.write_text(json.dumps([{
            "directory": str(self.root),
            "file": str(src),
            "arguments": [clangxx, "-std=c++17", "-c", str(src), "-o", str(self.root / "out_ns.o")],
        }], indent=2), encoding="utf-8")

        code, doc = invoke([*self._base_args(compdb, "out_ns.cpp"), "--skip-clang-tidy", "--baseline", "HEAD", "--no-cache"])
        self.assertEqual(code, 1, doc["gate"])
        self.assertEqual(doc["gate"]["status"], "FAIL", doc["gate"])
        self.assertEqual(doc["gate"]["counts"]["new"], 1, doc["gate"])
        sd = next(c for c in doc["checks"] if c["id"] == "state-design")
        entities = {(i["rule"], i["metric"]["entity"]) for i in sd["issues"]}
        self.assertIn(("oel-external-mutable-global", "global:out_ns.cpp:A::g"), entities)
        self.assertIn(("oel-external-mutable-global", "global:out_ns.cpp:B::g"), entities)
        self.assertIn(("oel-external-mutable-global", "global:out_ns.cpp:aligned_call"), entities)
        self.assertFalse(any("Pack2Shorts" in ent for _, ent in entities), entities)
        self.assertFalse(any("Pack1Aligned4" in ent for _, ent in entities), entities)
        self.assertIn(("oel-struct-field-count", "struct_fields:out_ns.cpp:Box<int>"), entities)
        self.assertIn(("oel-struct-field-count", "struct_fields:out_ns.cpp:SameLineA"), entities)
        self.assertIn(("oel-struct-field-count", "struct_fields:out_ns.cpp:SameLineB"), entities)

    def test_watched_inputs_preserves_dot_dir_and_expands_stack_globs(self) -> None:
        from cverify.incremental.runner import _collect_watched_inputs
        import types

        (self.root / ".config").mkdir()
        style = self.root / ".config" / "style.yaml"
        style.write_text("BasedOnStyle: LLVM\n", encoding="utf-8")
        (self.root / "build" / "app").mkdir(parents=True)
        su = self.root / "build" / "app" / "main.su"
        su.write_text("main.c:1:5:main\t16\tstatic\n", encoding="utf-8")

        cfg = {
            "format": {"config": ".config/style.yaml"},
            "policy_guard": {"protected_files": []},
            "commands": [],
            "stack_usage": {"enabled": True, "files": ["build/**/*.su"]},
        }
        args = types.SimpleNamespace(profile="quick", config=None)
        watched = _collect_watched_inputs(self.root, self.root, {"main.c"}, cfg, {}, [], args)
        self.assertIsNotNone(watched)
        self.assertIn(".config/style.yaml", watched)
        self.assertIn("build/app/main.su", watched)

    def test_temp_run_pruning_enforces_byte_budget_and_slims_clean_temp_dir(self) -> None:
        from cverify.cli import _slim_default_temp_run, _write_temp_marker, prune_temp_runs
        import os

        temp_parent = self.out / "temp_root"
        temp_parent.mkdir()
        for idx in range(4):
            d = temp_parent / f"c-verify-run{idx}"
            d.mkdir()
            _write_temp_marker(d, active=False)
            (d / "report.json").write_bytes(b"x" * 1024)
            ts = 1_700_000_000 + idx * 10
            os.utime(d, (ts, ts))
        # Set high age window, keep_last=5, but strict 2500-byte total budget -> keeps only 2 newest (each ~1050 B).
        pruned, freed = prune_temp_runs(temp_parent, keep_last=5, max_age_days=36500.0, max_total_bytes=2500)
        self.assertEqual(pruned, 2)
        self.assertGreaterEqual(freed, 2048)
        remaining = sorted(p.name for p in temp_parent.iterdir())
        self.assertEqual(remaining, ["c-verify-run2", "c-verify-run3"])

        # _slim_default_temp_run removes redundant subdirs while keeping top-level report.json and clearing deleted refs.
        run_dir = temp_parent / "c-verify-slim"
        (run_dir / "logs").mkdir(parents=True)
        (run_dir / "targets" / "app").mkdir(parents=True)
        (run_dir / "baseline").mkdir(parents=True)
        (run_dir / "current").mkdir(parents=True)
        log_file = run_dir / "logs" / "cppcheck-0.log"
        log_file.write_text("big log", encoding="utf-8")
        base_rep = run_dir / "baseline" / "report.json"
        base_rep.write_text("{}", encoding="utf-8")
        curr_rep = run_dir / "current" / "report.json"
        curr_rep.write_text("{}", encoding="utf-8")
        curr_db = run_dir / "current" / "compile_commands.json"
        curr_db.write_text("[]", encoding="utf-8")
        (run_dir / "targets" / "app" / "report.json").write_text("{}", encoding="utf-8")
        (run_dir / "report.json").write_text("{}", encoding="utf-8")
        doc = {
            "summary": {"status": "PASS", "complete": True},
            "compdb": str(curr_db),
            "gate": {"status": "PASS", "baseline_report": str(base_rep), "current_report": str(curr_rep)},
            "checks": [{"id": "cppcheck", "log": str(log_file), "metrics": {"runs": [{"log": str(log_file)}]}}],
        }
        _slim_default_temp_run(run_dir, doc)
        self.assertTrue((run_dir / "report.json").is_file())
        self.assertFalse((run_dir / "logs").exists())
        self.assertFalse((run_dir / "targets").exists())
        self.assertIsNone(doc["compdb"])
        self.assertNotIn("baseline_report", doc["gate"])
        self.assertNotIn("current_report", doc["gate"])
        self.assertIsNone(doc["checks"][0]["log"])
        self.assertNotIn("log", doc["checks"][0]["metrics"]["runs"][0])

        # When gate is INCOMPLETE / complete=False (e.g. baseline ERROR + current PASS), evidence must be preserved.
        inc_dir = temp_parent / "c-verify-incomplete"
        (inc_dir / "baseline").mkdir(parents=True)
        (inc_dir / "logs").mkdir(parents=True)
        inc_base_rep = inc_dir / "baseline" / "report.json"
        inc_base_rep.write_text('{"error": true}', encoding="utf-8")
        inc_doc = {
            "summary": {"status": "PASS", "complete": True},
            "gate": {"status": "INCOMPLETE", "complete": False, "baseline_report": str(inc_base_rep)},
            "checks": [],
        }
        _slim_default_temp_run(inc_dir, inc_doc)
        self.assertTrue(inc_base_rep.is_file())
        self.assertTrue((inc_dir / "logs").is_dir())
        self.assertEqual(inc_doc["gate"]["baseline_report"], str(inc_base_rep))

    def test_unnamed_structs_same_line_incremental_and_qualified_template_args(self) -> None:
        _git(self.root, "init")
        _git(self.root, "config", "user.email", "test@example.com")
        _git(self.root, "config", "user.name", "Test")
        src_c = self.root / "anon_same_line.c"
        base_c = (
            "static struct { int a1; int a2; int a3; int a4; int a5; int a6; int a7; int a8; int a9; int a10; int a11; int a12; int a13; } s_a; static struct { int b1; int b2; int b3; int b4; int b5; int b6; int b7; int b8; int b9; int b10; int b11; int b12; int b13; } s_b;\n"
            "int use_anon(void) { return s_a.a1 + s_b.b1; }\n"
        )
        src_c.write_text(base_c, encoding="utf-8")
        src_cpp = self.root / "tpl_qual.cpp"
        base_cpp = (
            "namespace { struct AnonNsState { int s1; int s2; int s3; int s4; int s5; int s6; int s7; int s8; int s9; int s10; int s11; int s12; int s13; }; }\n"
            "namespace A { struct T {}; }\n"
            "namespace B { struct T {}; }\n"
            "template <typename X> struct Box { int v; };\n"
            "template <> struct Box<A::T> {\n"
            "    int f1; int f2; int f3; int f4; int f5; int f6;\n"
            "    int f7; int f8; int f9; int f10; int f11; int f12; int f13;\n"
            "};\n"
            "int use_box(const Box<A::T> *a, const AnonNsState *st) { return a->f1 + st->s1; }\n"
        )
        src_cpp.write_text(base_cpp, encoding="utf-8")
        _git(self.root, "add", "anon_same_line.c", "tpl_qual.cpp")
        _git(self.root, "commit", "-m", "base")

        # 1) Insert a comment at the TOP of anon_same_line.c (shifting lines 1->2) -> both unnamed structs must still stay existing=2, new=0, resolved=0!
        src_c.write_text("// top header comment shifting lines\n" + base_c, encoding="utf-8")
        clangxx = str(self.tc.require("clang++"))
        compdb = self.root / "compile_commands.json"
        compdb.write_text(json.dumps([
            {"directory": str(self.root), "file": str(src_c), "arguments": [self.clang, "-std=c11", "-c", str(src_c), "-o", str(self.root / "anon_same_line.o")]},
            {"directory": str(self.root), "file": str(src_cpp), "arguments": [clangxx, "-std=c++17", "-c", str(src_cpp), "-o", str(self.root / "tpl_qual.o")]},
        ], indent=2), encoding="utf-8")

        code_c, doc_c = invoke([*self._base_args(compdb, "anon_same_line.c"), "--skip-clang-tidy", "--baseline", "HEAD", "--no-cache"])
        self.assertEqual(code_c, 0, doc_c["gate"])
        self.assertEqual(doc_c["gate"]["status"], "PASS", doc_c["gate"])
        self.assertEqual(doc_c["gate"]["counts"]["existing"], 2, doc_c["gate"])
        self.assertEqual(doc_c["gate"]["counts"]["new"], 0, doc_c["gate"])
        self.assertEqual(doc_c["gate"]["counts"]["resolved"], 0, doc_c["gate"])
        sd_c = next(c for c in doc_c["checks"] if c["id"] == "state-design")
        anon_entities = [i["metric"]["entity"] for i in sd_c["issues"] if i["rule"] == "oel-struct-field-count"]
        self.assertEqual(len(anon_entities), 2, anon_entities)
        for ent in anon_entities:
            self.assertIn("<anon>@L2C", ent)
            self.assertNotIn("snapshots-", ent)
            self.assertNotIn("unnamed", ent)

        # 2) Shift top of tpl_qual.cpp (moving anonymous namespace line 1->2) AND add Box<B::T>:
        # AnonNsState must remap `<anon_ns@L2C...>` -> `<anon_ns@L1C...>` as existing (not new/resolved),
        # and Box<B::T> must be new=1 without colliding with Box<A::T>.
        src_cpp.write_text(
            "// top comment shifting anonymous namespace\n"
            + base_cpp.replace(
                "int use_box(const Box<A::T> *a, const AnonNsState *st) { return a->f1 + st->s1; }\n",
                "template <> struct Box<B::T> {\n"
                "    int g1; int g2; int g3; int g4; int g5; int g6;\n"
                "    int g7; int g8; int g9; int g10; int g11; int g12; int g13;\n"
                "};\n"
                "int use_box(const Box<A::T> *a, const Box<B::T> *b, const AnonNsState *st) { return a->f1 + b->g1 + st->s1; }\n",
            ),
            encoding="utf-8",
        )
        code_cpp, doc_cpp = invoke([*self._base_args(compdb, "tpl_qual.cpp"), "--skip-clang-tidy", "--baseline", "HEAD", "--no-cache"])
        self.assertEqual(code_cpp, 1, doc_cpp["gate"])
        self.assertEqual(doc_cpp["gate"]["status"], "FAIL", doc_cpp["gate"])
        self.assertEqual(doc_cpp["gate"]["counts"]["existing"], 2, doc_cpp["gate"])
        self.assertEqual(doc_cpp["gate"]["counts"]["new"], 1, doc_cpp["gate"])
        self.assertEqual(doc_cpp["gate"]["counts"]["resolved"], 0, doc_cpp["gate"])
        sd_cpp = next(c for c in doc_cpp["checks"] if c["id"] == "state-design")
        tpl_entities = {i["metric"]["entity"] for i in sd_cpp["issues"] if i["rule"] == "oel-struct-field-count"}
        self.assertIn("struct_fields:tpl_qual.cpp:Box<A::T>", tpl_entities)
        self.assertIn("struct_fields:tpl_qual.cpp:Box<B::T>", tpl_entities)

    def test_watched_inputs_catches_deleted_stack_glob_in_after_snapshot(self) -> None:
        from cverify.incremental.runner import _collect_watched_inputs
        import types

        after_dir = self.out / "after_snap"
        (after_dir / "build" / "app").mkdir(parents=True)
        (after_dir / "build" / "app" / "deleted_files.su").write_text("main.c:1:5:main\t16\tstatic\n", encoding="utf-8")
        (after_dir / "build" / "globs").mkdir(parents=True)
        (after_dir / "build" / "globs" / "deleted_glob.su").write_text("main.c:1:5:main\t16\tstatic\n", encoding="utf-8")
        (after_dir / "build" / "proj").mkdir(parents=True)
        (after_dir / "build" / "proj" / "deleted_pr.su").write_text("main.c:1:5:main\t16\tstatic\n", encoding="utf-8")
        (after_dir / "build" / "proj" / "cg.vcg").write_text("graph: {}\n", encoding="utf-8")
        # Original root does NOT have these files (deleted during scan).
        args = types.SimpleNamespace(profile="quick", config=None)

        cfg_files = {
            "format": {"config": None},
            "policy_guard": {"protected_files": []},
            "commands": [],
            "stack_usage": {
                "enabled": True,
                "files": ["build/app/**/*.su", "{project_root}/build/proj/**/*.su"],
                "callgraph": {"file": "{project_root}/build/proj/cg.vcg"},
            },
        }
        watched_files = _collect_watched_inputs(self.root, after_dir, {"main.c"}, cfg_files, {}, [], args)
        self.assertIsNotNone(watched_files)
        self.assertIn("build/app/deleted_files.su", watched_files)
        self.assertIn("build/proj/deleted_pr.su", watched_files)
        self.assertIn("build/proj/cg.vcg", watched_files)

        cfg_su_globs = {
            "format": {"config": None},
            "policy_guard": {"protected_files": []},
            "commands": [],
            "stack_usage": {"enabled": True, "su_globs": ["build/globs/**/*.su", "{project_root}/build/proj/**/*.su"]},
        }
        watched_globs = _collect_watched_inputs(self.root, after_dir, {"main.c"}, cfg_su_globs, {}, [], args)
        self.assertIsNotNone(watched_globs)
        self.assertIn("build/globs/deleted_glob.su", watched_globs)
        self.assertIn("build/proj/deleted_pr.su", watched_globs)

    def test_temp_run_pruning_protects_live_and_foreign_and_caps_current_inclusive(self) -> None:
        from cverify.cli import _write_temp_marker, prune_temp_runs, run, parser
        import os
        from unittest import mock

        temp_parent = self.out / "temp_ownership"
        temp_parent.mkdir()
        # 1) Active run with live PID -> must NOT be pruned.
        live_dir = temp_parent / "c-verify-live"
        live_dir.mkdir()
        _write_temp_marker(live_dir, active=True)
        # 2) Foreign directory with same prefix -> must NOT be pruned.
        foreign_dir = temp_parent / "c-verify-foreign"
        foreign_dir.mkdir()
        (foreign_dir / "user.txt").write_text("do not delete", encoding="utf-8")
        foreign_rep = temp_parent / "c-verify-foreign-json"
        foreign_rep.mkdir()
        (foreign_rep / "report.json").write_text('{"columns": ["schema_version", "generated_at", "host"]}', encoding="utf-8")
        empty_marker = temp_parent / "c-verify-empty-marker"
        empty_marker.mkdir()
        (empty_marker / ".oel-run.json").write_text("{}", encoding="utf-8")
        # 3) Finished owned dir + legacy OpenEmbeddLint dir -> MUST be pruned.
        done_dir = temp_parent / "c-verify-done"
        done_dir.mkdir()
        _write_temp_marker(done_dir, active=False)
        legacy_dir = temp_parent / "c-verify-legacy"
        legacy_dir.mkdir()
        legacy_report = legacy_dir / "report.json"
        legacy_report.write_text(
            json.dumps({
                "schema_version": 1,
                "generated_at": "2026-01-01T00:00:00Z",
                "host": {"system": "Windows", "machine": "AMD64", "python": "3.13.1"},
                "tool_platform": "windows-x86_64",
                "report_path": str(legacy_report),
                "summary": {"status": "PASS", "complete": True},
                "checks": [],
            }),
            encoding="utf-8",
        )

        pruned, _ = prune_temp_runs(temp_parent, keep_last=0, max_age_days=0.0)
        self.assertEqual(pruned, 2)
        self.assertTrue(live_dir.is_dir())
        self.assertTrue(foreign_dir.is_dir())
        self.assertTrue(foreign_rep.is_dir())
        self.assertTrue(empty_marker.is_dir())
        self.assertFalse(done_dir.exists())
        self.assertFalse(legacy_dir.exists())

        # 3b) Negative remaining byte budget (when current run exceeds cap) prunes even 0-byte owned dirs.
        zero_dir = temp_parent / "c-verify-zero"
        zero_dir.mkdir()
        _write_temp_marker(zero_dir, active=False)
        pruned_neg, _ = prune_temp_runs(temp_parent, keep_last=5, max_age_days=36500.0, max_total_bytes=-1)
        self.assertEqual(pruned_neg, 1)
        self.assertFalse(zero_dir.exists())

        # 4) End-to-end default temp run with OPENEMBEDDLINT_TEMP_KEEP=2 retains <= 2 owned dirs INCLUDING current.
        e2e_temp = self.out / "temp_e2e"
        e2e_temp.mkdir()
        for idx in range(4):
            d = e2e_temp / f"c-verify-old{idx}"
            d.mkdir()
            _write_temp_marker(d, active=False)
            (d / "report.json").write_text("{}", encoding="utf-8")
            ts = 1_700_000_000 + idx * 10
            os.utime(d, (ts, ts))
        args = parser().parse_args(["--doctor"])
        with mock.patch.dict(os.environ, {"OPENEMBEDDLINT_TEMP_KEEP": "2", "OPENEMBEDDLINT_TEMP_MAX_MB": "10"}):
            with mock.patch("cverify.cli.tempfile.gettempdir", return_value=str(e2e_temp)):
                doc, code = run(args)
        self.assertEqual(code, 0, doc)
        owned_left = [p for p in e2e_temp.iterdir() if p.is_dir() and p.name.startswith("c-verify-")]
        self.assertLessEqual(len(owned_left), 2, owned_left)
        self.assertTrue(Path(doc["report_path"]).is_file())

    def test_ordinary_bitfield_struct_is_not_exempted_as_packed(self) -> None:
        _git(self.root, "init")
        _git(self.root, "config", "user.email", "test@example.com")
        _git(self.root, "config", "user.name", "Test")
        src = self.root / "bits.c"
        src.write_text("int keep_ok(void) { return 0; }\n", encoding="utf-8")
        _git(self.root, "add", "bits.c")
        _git(self.root, "commit", "-m", "base")

        # Add a non-packed struct with 13 ordinary 1-bit unsigned bitfields -> MUST be flagged as new=1, gate FAIL!
        bits = " ".join(f"unsigned b{i}:1;" for i in range(13))
        src.write_text(
            f"typedef struct {{ {bits} }} OrdinaryBits_T;\n"
            "int use_bits(const OrdinaryBits_T *p) { return (int)p->b0; }\n",
            encoding="utf-8",
        )
        compdb = _write_compdb(self.root, [src], self.clang)
        code, doc = invoke([*self._base_args(compdb, "bits.c"), "--skip-clang-tidy", "--baseline", "HEAD", "--no-cache"])
        self.assertEqual(code, 1, doc["gate"])
        self.assertEqual(doc["gate"]["status"], "FAIL", doc["gate"])
        self.assertEqual(doc["gate"]["counts"]["new"], 1, doc["gate"])
        sd = next(c for c in doc["checks"] if c["id"] == "state-design")
        entities = {(i["rule"], i["metric"]["entity"]) for i in sd["issues"]}
        self.assertIn(("oel-struct-field-count", "struct_fields:bits.c:OrdinaryBits_T"), entities)


if __name__ == "__main__":
    unittest.main()

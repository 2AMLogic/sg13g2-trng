#!/usr/bin/env python3
"""Hermetic unit tests for ``verification/gate_level.py``, the gate-level runner.

No simulator is needed for most of this module.  The binding of the
committed netlist to its synthesis record is pinned against a mutated copy
of the tree (an edited netlist, edited RTL, a record that names a parameter
override, a flip-flop that does not reset), the PDK resolution against a
temporary install, and every verdict path against an injected simulator
result: a clean run, an applicable case that fails, errors, is skipped or
missing, an inapplicable case that ran, a planted netlist fault caught at
its named assertion or not, and each refusal and skip.  The committed
record is checked to be a passed run of the committed netlist that
``flow/README.md`` cites.  The tests that need cocotb or the PDK skip with a
reason when either is absent.
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

VERIFICATION_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = VERIFICATION_DIR.parent
sys.path.insert(0, str(VERIFICATION_DIR))
sys.path.insert(0, str(VERIFICATION_DIR / "digital"))

import digital_cases as cases  # noqa: E402
import digital_model as dgm  # noqa: E402
import gate_level as gl  # noqa: E402
import smoke  # noqa: E402

FOUND = lambda name: f"/usr/bin/{name}"  # noqa: E731
INAPPLICABLE_AT_DEFAULTS = frozenset(
    {"test_block_fault_acceptance_trace", "test_raw_tap_is_never_gated"}
)
CHECKS = (
    "netlist_bound_to_record",
    "pdk_pinned_release",
    "gate_level_bench",
    "gate_level_negative_control",
)
BOUND_TREE = (
    "flow/synthesize-request.json",
    "flow/synthesize-report.json",
    "flow/trng_digital_synth.v",
    "rtl/trng_digital.v",
    "rtl/trng_conditioner.v",
    "rtl/trng_health_test.v",
)


def copy_tree(tmp: Path) -> Path:
    """A copy of the files the netlist binding reads, under ``tmp``."""
    for rel in BOUND_TREE:
        (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / rel, tmp / rel)
    return tmp


def fake_run(argv, **kwargs) -> subprocess.CompletedProcess:
    kind = "runtime " if Path(argv[0]).name == "vvp" else ""
    line = f"Icarus Verilog {kind}version 13.0 (stable) (v13_0)\n" if argv[1] == "-V" else "klt 0.10.10\n"
    return subprocess.CompletedProcess(argv, 0, stdout=line, stderr="")


def fake_pdk(tmp: Path, release: str = "0.3.0") -> Path:
    """A PDK root holding an ``ihp-sg13g2`` variant with the release marker
    and the two cell-model files."""
    variant = tmp / "pdk" / gl.PDK_VARIANT
    models = variant / "libs.ref" / gl.CELL_LIBRARY / "verilog"
    models.mkdir(parents=True)
    for name in gl.CELL_MODELS:
        (models / name).write_text(f"// {name}\n")
    if release is not None:
        (variant / gl.RELEASE_MARKER).write_text(release + "\n")
    return tmp / "pdk"


def clean_results(names) -> dict:
    return {
        "cases": {name: {"result": "pass", "message": "", "sim_time_ns": 1.0, "wall_time_s": 0.1} for name in names},
        "detections": [],
    }


def caught_fault(fault: str, names) -> dict:
    """A planted-fault run in which the guarding case failed at its own
    named assertion."""
    planted = gl.NETLIST_PLANTED_FAULTS[fault]
    results = clean_results(names)
    results["cases"][planted.case] = {"result": "fail", "message": "AssertionError", "sim_time_ns": 1.0, "wall_time_s": 0.1}
    results["detections"] = [{"case": planted.case, "check": planted.check, "detail": "planted"}]
    return results


class FakeSimulator:
    """Stands in for the simulator: records every run and answers with the
    clean result and per-planted-fault results it was given, defaulting to a
    clean bench and to each fault caught at its own assertion."""

    def __init__(self, clean=None, **faults) -> None:
        self.runs: list[gl.GateRun] = []
        self.clean = clean
        self.overrides = faults

    def __call__(self, run: gl.GateRun) -> dict:
        self.runs.append(run)
        if run.fault is not None:
            results = self.overrides.get(run.fault) or caught_fault(run.fault, run.applicable)
        else:
            results = self.clean if self.clean is not None else clean_results(run.applicable)
        return {**results, "cases": dict(results["cases"])}


def check(report: dict, name: str) -> dict:
    return next(c for c in report["checks"] if c["name"] == name)


def latest_record() -> tuple[Path, dict]:
    records = sorted((VERIFICATION_DIR / "records").glob("*.json"))
    assert records, "verification/records holds no gate-level record"
    path = records[-1]
    return path, json.loads(path.read_text(encoding="utf-8"))


class NetlistBindingTests(unittest.TestCase):
    def test_the_committed_netlist_binds_to_its_record(self):
        problems = []
        binding = gl.netlist_binding(problems=problems)
        self.assertEqual(problems, [])
        record = json.loads((REPO_ROOT / gl.SYNTH_REPORT).read_text(encoding="utf-8"))
        self.assertEqual(binding["sha256"], record["netlist_sha256"])
        self.assertEqual(gl.sha256_file(REPO_ROOT / gl.NETLIST), record["netlist_sha256"])
        self.assertEqual((binding["cells"], binding["cell_types"], binding["flops"], binding["flops_reset_by"]), (940, 25, 214, "rst_n"))
        self.assertEqual(
            binding["parameters"],
            {"N": 3, "W": 1024, "C_RCT": 87, "C_APT": 828, "C_LIVE": [1076, 1076, 1076], "K": 4, "L": 1076},
        )

    def test_the_inventory_is_the_record_s_and_every_flop_resets_on_rst_n(self):
        record = json.loads((REPO_ROOT / gl.SYNTH_REPORT).read_text(encoding="utf-8"))
        cells, resets = gl.netlist_inventory((REPO_ROOT / gl.NETLIST).read_text(encoding="utf-8"))
        self.assertEqual(dict(cells), record["instance_counts_by_type"])
        self.assertEqual(len(resets), record["instance_counts_by_type"][gl.FLOP])
        self.assertEqual(set(resets), {"rst_n"})

    def test_the_rtl_in_file_defaults_are_the_model_s(self):
        self.assertEqual(gl.rtl_defaults(smoke.DIGITAL_RTL.read_text(encoding="utf-8")), dict(dgm.DEFAULTS))
        self.assertEqual(gl.rtl_defaults("module m; endmodule"), {})
        text = smoke.DIGITAL_RTL.read_text(encoding="utf-8").replace("parameter integer     W      = 1024,", "parameter integer     W      = 512,")
        self.assertEqual(gl.rtl_defaults(text)["w"], 512)

    def test_an_edited_netlist_is_not_the_record_s(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = copy_tree(Path(scratch))
            path = root / gl.NETLIST
            path.write_text(path.read_text(encoding="utf-8").replace("assign raw_bit = raw_s;", "assign raw_bit = raw_m;"))
            problems = []
            gl.netlist_binding(root, problems)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("is not the netlist_sha256", problems[0])

    def test_edited_rtl_sources_drift_the_record(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = copy_tree(Path(scratch))
            path = root / "rtl/trng_conditioner.v"
            path.write_text(path.read_text(encoding="utf-8") + "\n// a comment\n")
            problems = []
            gl.netlist_binding(root, problems)
        self.assertTrue(any("the netlist was synthesized from other RTL" in problem for problem in problems), problems)

    def test_a_record_that_names_a_parameter_override_is_refused(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = copy_tree(Path(scratch))
            path = root / gl.SYNTH_REPORT
            record = json.loads(path.read_text(encoding="utf-8"))
            record["parameters"] = {"N": 2}
            path.write_text(json.dumps(record))
            problems = []
            gl.netlist_binding(root, problems)
        self.assertTrue(any("parameters is {'N': 2}" in problem for problem in problems), problems)

    def test_an_rtl_default_that_is_not_the_model_s_is_refused(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = copy_tree(Path(scratch))
            path = root / "rtl/trng_digital.v"
            path.write_text(path.read_text(encoding="utf-8").replace("parameter integer     K      = 4", "parameter integer     K      = 8"))
            problems = []
            gl.netlist_binding(root, problems)
        self.assertTrue(any("in-file defaults" in problem for problem in problems), problems)

    def test_a_flip_flop_that_does_not_reset_on_rst_n_is_refused(self):
        """The reset claim is checked on the netlist itself, so the edited
        copy also has the record's hash rewritten: the reset is the only
        thing that differs."""
        import hashlib

        with tempfile.TemporaryDirectory() as scratch:
            root = copy_tree(Path(scratch))
            path = root / gl.NETLIST
            text = path.read_text(encoding="utf-8")
            self.assertEqual(text.count("    .RESET_B(rst_n)\n"), 214)
            path.write_text(text.replace("    .RESET_B(rst_n)\n", "    .RESET_B(1'b1)\n", 1))
            report = root / gl.SYNTH_REPORT
            record = json.loads(report.read_text(encoding="utf-8"))
            record["netlist_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
            report.write_text(json.dumps(record))
            problems = []
            gl.netlist_binding(root, problems)
        self.assertEqual(problems, [f"{gl.NETLIST}: 1 of 214 {gl.FLOP} instances do not reset on rst_n"])

    def test_a_missing_record_is_a_problem(self):
        with tempfile.TemporaryDirectory() as scratch:
            problems = []
            self.assertIsNone(gl.netlist_binding(Path(scratch), problems))
        self.assertEqual(len(problems), 1)
        self.assertIn("cannot read", problems[0])


class PdkResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        fake_pdk(self.tmp)

    def resolved(self, env, which=FOUND, run=fake_run) -> tuple[Path, dict]:
        variant, info = gl.resolve_pdk(env=env, which=which, run=run)
        return variant, info

    def test_sgx13g2_pdk_path_names_the_variant(self):
        variant = self.tmp / "pdk" / gl.PDK_VARIANT
        found, info = self.resolved({"SG13G2_PDK_PATH": str(variant)})
        self.assertEqual(found, variant)
        self.assertEqual((info["resolved_via"], info["release"], info["pinned_release"]), ("SG13G2_PDK_PATH environment variable", "0.3.0", "0.3.0"))

    def test_pdk_root_names_the_root_or_the_variant(self):
        found, info = self.resolved({"PDK_ROOT": str(self.tmp / "pdk")})
        self.assertEqual((found, info["resolved_via"]), (self.tmp / "pdk" / gl.PDK_VARIANT, "PDK_ROOT environment variable"))
        found, _ = self.resolved({"PDK_ROOT": str(self.tmp / "pdk" / gl.PDK_VARIANT)})
        self.assertEqual(found, self.tmp / "pdk" / gl.PDK_VARIANT)

    def test_the_release_must_be_the_pinned_one(self):
        fake_pdk(self.tmp / "other", release="0.4.0")
        with self.assertRaises(gl.GateRefused) as caught:
            self.resolved({"SG13G2_PDK_PATH": str(self.tmp / "other" / "pdk" / gl.PDK_VARIANT)})
        self.assertIn("release '0.4.0' is not the pinned '0.3.0'", caught.exception.reason)
        fake_pdk(self.tmp / "bare", release=None)
        with self.assertRaisesRegex(gl.GateRefused, "cannot read the release marker"):
            self.resolved({"SG13G2_PDK_PATH": str(self.tmp / "bare" / "pdk" / gl.PDK_VARIANT)})

    def test_klt_pdk_find_resolves_when_no_variable_is_set(self):
        payload = {
            "root": str(self.tmp / "pdk"),
            "variant": gl.PDK_VARIANT,
            "resolved_via": "search root: ~/share/pdk",
            "version": "fetched:0.3.0",
            "install": {"sha256": "b" * 64},
        }
        run = lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=json.dumps(payload), stderr="")  # noqa: E731
        found, info = self.resolved({}, run=run)
        self.assertEqual(found, self.tmp / "pdk" / gl.PDK_VARIANT)
        self.assertEqual(
            (info["resolved_via"], info["install_sha256"], info["reported_version"]),
            ("klt pdk find (search root: ~/share/pdk)", "b" * 64, "fetched:0.3.0"),
        )
        failing = lambda *a, **k: subprocess.CompletedProcess(a, 6, stdout="{}", stderr="mismatch")  # noqa: E731
        with self.assertRaisesRegex(gl.GateSkipped, "klt pdk find --pdk ihp-sg13g2 failed \\(exit 6\\): mismatch"):
            self.resolved({}, run=failing)

    def test_without_an_install_the_run_skips_naming_the_three_ways(self):
        with self.assertRaises(gl.GateSkipped) as caught:
            self.resolved({}, which=lambda name: None)
        for needle in ("SG13G2_PDK_PATH", "PDK_ROOT", "klt pdk find"):
            self.assertIn(needle, caught.exception.reason)

    def test_the_cell_models_must_both_be_there(self):
        variant = self.tmp / "pdk" / gl.PDK_VARIANT
        models = gl.cell_models(variant)
        self.assertEqual([path.name for path in models], list(gl.CELL_MODELS))
        models[1].unlink()
        with self.assertRaisesRegex(gl.GateRefused, "cell model not found: .*sg13g2_udp\\.v"):
            gl.cell_models(variant)


class VerdictTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {"PDK_ROOT": str(fake_pdk(self.root))}
        self.applicable = sorted(smoke.DIGITAL_CASES - INAPPLICABLE_AT_DEFAULTS)

    def run_gate(self, sim: FakeSimulator | None = None, **overrides) -> dict:
        kwargs = dict(env=self.env, which=FOUND, cocotb=lambda: True, run=fake_run, run_bench=sim or FakeSimulator())
        kwargs.update(overrides)
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            return gl.run_gate_level(self.root / "build", **kwargs)

    def test_a_clean_run_passes_with_every_check(self):
        sim = FakeSimulator()
        report = self.run_gate(sim)
        self.assertEqual((report["status"], report["exit"]), ("pass", 0))
        self.assertEqual([c["name"] for c in report["checks"]], list(CHECKS))
        self.assertTrue(all(c["pass"] for c in report["checks"]))
        self.assertIn("11/11 applicable cases passed, 2 inapplicable", check(report, "gate_level_bench")["detail"])
        control = check(report, "gate_level_negative_control")["detail"]
        for fault, planted in gl.NETLIST_PLANTED_FAULTS.items():
            self.assertIn(f"{fault}: {planted.case} failed at {planted.check}", control)
        self.assertEqual(set(report["cases"]), set(smoke.DIGITAL_CASES))
        for name, case in report["cases"].items():
            if name in INAPPLICABLE_AT_DEFAULTS:
                self.assertEqual(case["result"], "skipped")
                self.assertRegex(case["reason"], r"C_LIVE")
            else:
                self.assertEqual(case["result"], "pass", name)
        self.assertEqual(report["parameters"]["C_LIVE"], [1076, 1076, 1076])
        self.assertEqual(report["netlist"]["sha256"], gl.sha256_file(REPO_ROOT / gl.NETLIST))
        self.assertEqual([m["path"].rsplit("/", 1)[-1] for m in report["cell_models"]], list(gl.CELL_MODELS))
        for model in report["cell_models"]:
            self.assertEqual(model["sha256"], gl.sha256_file(Path(self.env["PDK_ROOT"]) / gl.PDK_VARIANT / model["path"]))
        self.assertTrue(report["tools"]["iverilog"].startswith("Icarus Verilog version"))
        self.assertTrue(report["tools"]["vvp"].startswith("Icarus Verilog runtime version"))
        self.assertEqual(report["compiler"], {})

    def test_the_clean_run_comes_first_then_one_planted_copy_per_fault(self):
        sim = FakeSimulator()
        report = self.run_gate(sim)
        self.assertEqual([run.fault for run in sim.runs], [None, *gl.NETLIST_PLANTED_FAULTS])
        clean = sim.runs[0]
        self.assertEqual((clean.netlist, clean.applicable), (REPO_ROOT / gl.NETLIST, tuple(self.applicable)))
        self.assertEqual(clean.config.parameters, gl.netlist_config().parameters)
        self.assertEqual([path.name for path in clean.cell_models], list(gl.CELL_MODELS))
        self.assertEqual(len({run.build for run in sim.runs}), 3)
        text = (REPO_ROOT / gl.NETLIST).read_text(encoding="utf-8")
        for run in sim.runs[1:]:
            self.assertEqual(run.netlist.parent, run.build)
            self.assertEqual(run.config, clean.config)
            planted = run.netlist.read_text(encoding="utf-8")
            self.assertEqual(planted, smoke.plant_fault(text, run.fault, gl.NETLIST_PLANTED_FAULTS))
            before, after = text.splitlines(), planted.splitlines()
            self.assertEqual(len(before), len(after))
            self.assertEqual(sum(b != a for b, a in zip(before, after)), 1)
        for fault, results in report["planted_faults"].items():
            self.assertTrue(results["what"].startswith("the "))
            self.assertEqual(results["cases"][gl.NETLIST_PLANTED_FAULTS[fault].case]["result"], "fail")

    def test_an_applicable_case_that_fails_errors_is_skipped_or_missing_fails_the_run(self):
        name = "test_rct_and_apt_trip_at_their_cutoffs"
        for results in (
            {**clean_results(self.applicable), "cases": {**clean_results(self.applicable)["cases"], name: {"result": "fail", "message": "x"}}},
            {**clean_results(self.applicable), "cases": {**clean_results(self.applicable)["cases"], name: {"result": "error", "message": "x"}}},
            {**clean_results(self.applicable), "cases": {**clean_results(self.applicable)["cases"], name: {"result": "skipped", "message": "x"}}},
            clean_results([other for other in self.applicable if other != name]),
        ):
            with self.subTest(results=results["cases"].get(name, "missing")):
                report = self.run_gate(FakeSimulator(clean=results))
                self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                self.assertFalse(check(report, "gate_level_bench")["pass"])
                self.assertIn(name, check(report, "gate_level_bench")["detail"])

    def test_an_inapplicable_case_that_runs_fails_the_run(self):
        for name in INAPPLICABLE_AT_DEFAULTS:
            with self.subTest(name=name):
                results = clean_results([*self.applicable, name])
                report = self.run_gate(FakeSimulator(clean=results))
                self.assertEqual(report["exit"], 1)
                self.assertIn(f"run despite being inapplicable: {name}", check(report, "gate_level_bench")["detail"])

    def test_a_case_that_is_not_the_bench_s_fails_the_run(self):
        report = self.run_gate(FakeSimulator(clean=clean_results([*self.applicable, "test_not_a_case"])))
        self.assertEqual(report["exit"], 1)
        self.assertIn("not a case of the bench: test_not_a_case", check(report, "gate_level_bench")["detail"])

    def test_the_text_report_names_the_skips_and_keeps_scratch_paths_out_of_the_record(self):
        report = self.run_gate()
        text = gl.format_report(report, {"gate_level_bench": "/scratch/sim.log", "restart_trip_input_stuck_at_0": "/scratch/f.log"})
        self.assertIn("11/11 applicable cases passed, 2 inapplicable", text)
        self.assertIn("case test_block_fault_acceptance_trace: skipped: its retrip lands inside the re-run", text)
        self.assertIn("simulator log: /scratch/sim.log", text)
        self.assertIn("/scratch/f.log", text)
        self.assertIn("RESULT: PASS", text.splitlines()[-1])
        self.assertNotIn("/scratch", json.dumps(report))
        self.assertNotIn(str(self.root), json.dumps(report["planted_faults"]))

    def test_a_planted_netlist_fault_is_caught_only_at_its_own_assertion(self):
        for fault, planted in gl.NETLIST_PLANTED_FAULTS.items():
            self.assertNotIn(planted.case, INAPPLICABLE_AT_DEFAULTS)
            report = self.run_gate(FakeSimulator(**{fault: caught_fault(fault, self.applicable)}))
            self.assertEqual((report["status"], report["exit"]), ("pass", 0), fault)
            self.assertIn(f"{fault}: {planted.case} failed at {planted.check}", check(report, "gate_level_negative_control")["detail"])

    def test_an_unrelated_failure_does_not_catch_a_planted_netlist_fault(self):
        """A passing bench, another case or assertion failing, a missing
        record, a crash, a short run or an error is not a detection."""
        planted = gl.NETLIST_PLANTED_FAULTS["restart_trip_input_stuck_at_0"]
        base = caught_fault("restart_trip_input_stuck_at_0", self.applicable)
        other = "test_single_transient_trip_recovers_into_a_fresh_word"
        for results in (
            clean_results(self.applicable),
            {**base, "cases": {**clean_results(self.applicable)["cases"], other: base["cases"][planted.case]}},
            {**base, "detections": [{"case": planted.case, "check": "model_pins", "detail": ""}]},
            {**base, "detections": [{"case": other, "check": planted.check, "detail": ""}]},
            {**base, "detections": []},
            {**base, "cases": {**base["cases"], other: {"result": "error", "message": "x"}}},
            {**base, "cases": {**base["cases"], other: {"result": "skipped", "message": "x"}}},
            {**base, "cases": {name: case for name, case in base["cases"].items() if name != other}},
            {"cases": {}, "detections": [], "detail": "cocotb wrote no JUnit report"},
        ):
            with self.subTest(detections=results.get("detections"), cases=len(results["cases"])):
                report = self.run_gate(FakeSimulator(**{"restart_trip_input_stuck_at_0": results}))
                self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                control = check(report, "gate_level_negative_control")
                self.assertFalse(control["pass"])
                self.assertIn("restart_trip_input_stuck_at_0: NOT caught", control["detail"])

    def test_an_edited_netlist_refuses_the_run_before_any_simulator_starts(self):
        sim = FakeSimulator()
        with tempfile.TemporaryDirectory() as scratch:
            root = copy_tree(Path(scratch))
            path = root / gl.NETLIST
            path.write_text(path.read_text(encoding="utf-8") + "\n")
            report = gl.run_gate_level(self.root / "build", root=root, env=self.env, which=FOUND, cocotb=lambda: True, run=fake_run, run_bench=sim)
        self.assertEqual((report["status"], report["exit"]), ("refused", 3))
        self.assertEqual([c["name"] for c in report["checks"]], ["netlist_bound_to_record"])
        self.assertIn("is not the netlist_sha256", check(report, "netlist_bound_to_record")["detail"])
        self.assertEqual(sim.runs, [])
        self.assertNotIn("cases", report)

    def test_a_pdk_of_another_release_refuses_the_run(self):
        fake_pdk(self.root / "other", release="0.4.0")
        sim = FakeSimulator()
        report = self.run_gate(sim, env={"PDK_ROOT": str(self.root / "other" / "pdk")})
        self.assertEqual((report["status"], report["exit"]), ("refused", 3))
        self.assertIn("is not the pinned", check(report, "pdk_pinned_release")["detail"])
        self.assertEqual(sim.runs, [])

    def test_a_missing_cell_model_refuses_the_run(self):
        (Path(self.env["PDK_ROOT"]) / gl.PDK_VARIANT / "libs.ref" / gl.CELL_LIBRARY / "verilog" / gl.CELL_MODELS[0]).unlink()
        sim = FakeSimulator()
        report = self.run_gate(sim)
        self.assertEqual((report["status"], report["exit"]), ("refused", 3))
        self.assertIn("cell model not found", check(report, "cell_models_found")["detail"])
        self.assertEqual(sim.runs, [])

    def test_missing_tools_or_pdk_skip_the_run_without_touching_the_simulator(self):
        sim = FakeSimulator()
        report = self.run_gate(sim, which=lambda name: None if name == "vvp" else FOUND(name))
        self.assertEqual((report["status"], report["exit"]), ("skipped", 0))
        self.assertIn("vvp not found on PATH", report["skip_reason"])
        report = self.run_gate(sim, env={}, which=lambda name: None if name == "klt" else FOUND(name))
        self.assertEqual((report["status"], report["exit"]), ("skipped", 0))
        self.assertIn("IHP-Open-PDK not found", report["skip_reason"])
        report = self.run_gate(sim, cocotb=lambda: False)
        self.assertIn("cocotb Python package is not importable", report["skip_reason"])
        report = self.run_gate(sim, which=lambda name: None, cocotb=lambda: False, env={})
        self.assertEqual(
            report["skip_reason"],
            "iverilog not found on PATH; vvp not found on PATH; the cocotb Python package is not importable (pip install cocotb); "
            "IHP-Open-PDK not found: set SG13G2_PDK_PATH to the ihp-sg13g2 directory or PDK_ROOT to the root holding it, "
            "or put klt on PATH for klt pdk find",
        )
        self.assertEqual(sim.runs, [])
        self.assertEqual(gl.format_report(report).splitlines()[-1], "RESULT: SKIPPED")

    def test_require_tools_turns_a_skip_into_a_failure(self):
        skipped = {"status": "skipped", "exit": 0, "skip_reason": "IHP-Open-PDK not found", "checks": []}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(gl, "run_gate_level", return_value=dict(skipped)):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = gl.main(["--require-tools", "--json"])
                self.assertEqual(gl.main(["--json"]), 0)
        self.assertEqual(code, 1)
        self.assertIn("FAIL (--require-tools): IHP-Open-PDK not found", err.getvalue())
        self.assertIn('"status": "skipped"', out.getvalue())

    def test_the_compiler_diagnostics_are_counted_from_the_simulator_log(self):
        with tempfile.TemporaryDirectory() as scratch:
            log = Path(scratch) / "simulator.log"
            log.write_text(
                "INFO: Running command iverilog\n"
                + "pdk/sg13g2_stdcell.v:2735: sorry: ifnone with an edge-sensitive path is not supported.\n" * 3
                + "x.v:10: warning: implicit wire\ny.v:12: error: bad\nz.v:13: sorry: nope\n** TESTS=11 PASS=11 **\n"
            )
            self.assertEqual(gl.compiler_notices(log), {"ifnone_edge_sensitive_path": 3, "other": 3})
            self.assertEqual(gl.compiler_notices(Path(scratch) / "absent.log"), {"ifnone_edge_sensitive_path": 0, "other": 0})

    def test_failure_messages_come_from_the_simulator_log(self):
        with tempfile.TemporaryDirectory() as scratch:
            log = Path(scratch) / "simulator.log"
            log.write_text(
                "     0.01ns INFO     cocotb.regression                  running test_a (1/2)\n"
                "     0.01ns INFO     cocotb.regression                  test_digital.test_a failed\n"
                "                                                        Traceback (most recent call last):\n"
                "                                                          File \"x\", line 1\n"
                "                                                        AssertionError: [check_a] detail\n"
                "     0.01ns INFO     cocotb.regression                  running test_b (2/2)\n"
                "     0.02ns INFO     cocotb.regression                  test_digital.test_b failed\n"
                "                                                        AssertionError: edge 3: data_valid is True\n"
            )
            self.assertEqual(
                gl.log_messages(log),
                {"test_a": "AssertionError: [check_a] detail", "test_b": "AssertionError: edge 3: data_valid is True"},
            )
            xml = Path(scratch) / "results.xml"
            xml.write_text(
                '<testsuite><testcase name="test_a"><failure message="Test failed with RANDOM_SEED=1"/></testcase>'
                '<testcase name="test_b"><failure/></testcase><testcase name="test_c"><skipped/></testcase><testcase name="test_d"/>'
                '<testcase name="test_e"><error/></testcase></testsuite>'
            )
            cases = gl.case_results(xml, gl.log_messages(log))
        self.assertEqual({name: case["result"] for name, case in cases.items()}, {"test_a": "fail", "test_b": "fail", "test_c": "skipped", "test_d": "pass", "test_e": "error"})
        self.assertEqual(cases["test_a"]["message"], "AssertionError: [check_a] detail")
        self.assertEqual(cases["test_c"]["message"], "")


class PlantedFaultTests(unittest.TestCase):
    def test_every_planted_fault_changes_the_committed_netlist_at_one_site(self):
        text = (REPO_ROOT / gl.NETLIST).read_text(encoding="utf-8")
        for fault, planted in gl.NETLIST_PLANTED_FAULTS.items():
            with self.subTest(fault=fault):
                self.assertEqual(text.count(planted.anchor), 1)
                self.assertNotEqual(planted.anchor, planted.replacement)
                before, after = text.splitlines(), smoke.plant_fault(text, fault, gl.NETLIST_PLANTED_FAULTS).splitlines()
                self.assertEqual(len(before), len(after))
                changed = [(b, a) for b, a in zip(before, after, strict=True) if b != a]
                self.assertEqual(len(changed), 1)
                self.assertIn("1'b", changed[0][1])

    def test_a_fault_that_cannot_be_planted_is_refused(self):
        with self.assertRaises(smoke.FixtureError):
            smoke.plant_fault("module m; endmodule", "restart_trip_input_stuck_at_0", gl.NETLIST_PLANTED_FAULTS)
        with self.assertRaises(ValueError):
            smoke.plant_fault("module m; endmodule", "stuck_bit", gl.NETLIST_PLANTED_FAULTS)


class ApplicabilityTests(unittest.TestCase):
    def test_the_netlist_s_parameter_set_cannot_drive_two_cases(self):
        reasons = gl.inapplicable_cases(gl.netlist_config())
        self.assertEqual(set(reasons), INAPPLICABLE_AT_DEFAULTS)
        self.assertRegex(reasons["test_block_fault_acceptance_trace"], r"C_LIVE < L.*L 1076")
        self.assertRegex(reasons["test_raw_tap_is_never_gated"], r"re-run sample 5")
        self.assertTrue(set(reasons) < smoke.DIGITAL_CASES)

    def test_the_rtl_bench_parameter_sets_drive_every_case(self):
        for name, config in smoke.DIGITAL_CONFIGS.items():
            with self.subTest(config=name):
                self.assertEqual(gl.inapplicable_cases(config), {})

    def test_a_cutoff_between_the_two_bounds_keeps_the_trace_and_drops_the_raw_tap_case(self):
        self.assertEqual(set(cases.inapplicable(3, 1024, 87, (1076, 1076, 1075))), {"test_raw_tap_is_never_gated"})
        self.assertEqual(cases.inapplicable(2, 64, 20, (64, 60)), {})
        self.assertEqual(set(cases.inapplicable(2, 64, 20, (64, 61))), {"test_raw_tap_is_never_gated"})

    def test_the_model_confirms_the_raw_tap_scenario_cannot_latch_at_the_defaults(self):
        """The scenario holds the shortest ring from re-run sample 5 for its
        own cutoff: at the netlist's parameters the trip lands after the
        re-run of L samples has passed, a first trip; at the RTL bench's
        design point, where that ring's cutoff is 87, it is a retrip."""

        def held(words, bit: int, value: int) -> list[int]:
            mask = 1 << bit
            return [word | mask if value else word & ~mask for word in words]

        def outcome(**parameters) -> tuple[int, bool]:
            m = dgm.DigitalPartition(**parameters)
            length, c_rct = m.length, m.c_rct
            ring = min(range(m.n), key=lambda index: m.c_live[index])
            healthy = dgm.uniform_samples(33, 2 * length + 512, m.n)
            k = length + c_rct
            head = cases.TAP_RERUN_HEAD
            stream = (
                healthy[:k]
                + held(healthy[k : k + c_rct], 0, 1 - (healthy[k - 1] & 1))
                + healthy[k + c_rct : k + c_rct + head]
                + held(
                    healthy[k + c_rct + head : k + c_rct + head + m.c_live[ring] + 8],
                    ring + 1,
                    1 - (healthy[k + c_rct + head - 1] >> (ring + 1) & 1),
                )
            )
            for word in stream:
                m.cycle(dgm.Inputs.sample(word, m.n, enable=1, data_ready=0))
            return m.trip_count, m.fault

        self.assertEqual(outcome(**dgm.DEFAULTS), (2, False))
        design = smoke.DIGITAL_CONFIGS["digital"]
        self.assertEqual(
            outcome(n=design.n, w=design.w, c_rct=design.c_rct, c_apt=design.c_apt, c_live=design.c_live, k=design.k),
            (1, True),
        )


class RecordTests(unittest.TestCase):
    def test_the_committed_record_is_a_passed_run_of_the_committed_netlist(self):
        path, record = latest_record()
        self.assertEqual(gl.record_problems(record), [])
        self.assertEqual(record["netlist"]["sha256"], gl.sha256_file(REPO_ROOT / gl.NETLIST))
        self.assertIn(path.name, (REPO_ROOT / "flow" / "README.md").read_text(encoding="utf-8"))
        self.assertIn(path.name, (VERIFICATION_DIR / "README.md").read_text(encoding="utf-8"))
        self.assertEqual(path.name.split("-", 2)[2], record["netlist"]["sha256"][:8] + ".json")
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("_build", text)
        self.assertNotIn('"logs"', text)
        self.assertEqual(record["compiler"]["other"], 0)
        self.assertGreater(record["compiler"]["ifnone_edge_sensitive_path"], 0)
        self.assertEqual(record["parameters"]["C_LIVE"], [1076, 1076, 1076])
        for name in INAPPLICABLE_AT_DEFAULTS:
            self.assertEqual(record["cases"][name]["result"], "skipped")
            self.assertIn("C_LIVE", record["cases"][name]["reason"])
        self.assertEqual(record["pdk"]["release"], json.loads((REPO_ROOT / gl.SIM_TOOLCHAIN).read_text())["pdk_version"])
        for source in record["bench"]["sources"]:
            self.assertEqual(source["sha256"], gl.sha256_file(REPO_ROOT / source["path"]), source["path"])

    def test_a_record_with_a_gap_is_not_clean(self):
        _, record = latest_record()
        self.assertEqual(gl.record_problems(record), [])

        def flunk_check(r):
            r["checks"][0]["pass"] = False

        for mutate, needle in (
            (lambda r: r.update(status="fail", exit=1), "status/exit"),
            (lambda r: r["netlist"].update(sha256="0" * 64), "is not the committed"),
            (lambda r: r["netlist"].update(recorded_sha256="0" * 64), "differs from the simulated"),
            (lambda r: r["netlist"].update(flops_reset_by="clk"), "flops_reset_by"),
            (lambda r: r["netlist"].update(flops=0), "netlist flops"),
            (lambda r: r["cell_models"].pop(), "cell_models"),
            (lambda r: r["cell_models"][0].update(sha256="abc"), "sha256"),
            (lambda r: r["tools"].update(cocotb=None), "tools.cocotb"),
            (lambda r: r["cases"].pop("test_rct_and_apt_trip_at_their_cutoffs"), "cases are"),
            (lambda r: r["cases"]["test_rct_and_apt_trip_at_their_cutoffs"].update(result="fail"), "test_rct_and_apt_trip_at_their_cutoffs: fail"),
            (lambda r: r["cases"]["test_raw_tap_is_never_gated"].pop("reason"), "skipped without a reason"),
            (lambda r: r["planted_faults"].pop("restart_trip_input_stuck_at_0"), "planted_faults are"),
            (lambda r: r["planted_faults"]["restart_trip_input_stuck_at_0"]["detections"].clear(), "did not fail at trip_edge_data_valid"),
            (flunk_check, "did not pass"),
            (lambda r: r.update(schema="other"), "schema"),
            (lambda r: r["parameters"].update(C_LIVE=[1076, 639, 87]), "parameters"),
        ):
            with self.subTest(needle=needle):
                mutated = json.loads(json.dumps(record))
                mutate(mutated)
                problems = gl.record_problems(mutated)
                self.assertTrue(any(needle in problem for problem in problems), problems)

    def test_the_record_names_its_netlist_and_is_never_replaced(self):
        _, record = latest_record()
        with tempfile.TemporaryDirectory() as scratch:
            path = gl.write_record(Path(scratch), record)
            self.assertEqual(path.name.split("-", 2)[2], record["netlist"]["sha256"][:8] + ".json")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), record)
            with self.assertRaises(FileExistsError):
                gl.write_record(Path(scratch), record)
            self.assertEqual(len(list(Path(scratch).iterdir())), 1)

    def test_the_record_is_written_only_for_a_run_that_ran(self):
        bench = {"name": "gate_level_bench", "pass": False, "detail": "x"}
        for status, exit_code, expected in (("skipped", 0, 0), ("refused", 3, 3), ("fail", 1, 1)):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as scratch:
                report = {
                    "status": status,
                    "exit": exit_code,
                    "checks": [bench],
                    "netlist": {"sha256": "1" * 64},
                    "started_utc": "2026-12-20T00:00:00+00:00",
                }
                out = io.StringIO()
                with mock.patch.object(gl, "run_gate_level", return_value=dict(report)):
                    with contextlib.redirect_stdout(out):
                        code = gl.main(["--record", scratch])
                self.assertEqual(code, expected)
                records = list(Path(scratch).glob("*.json")) if Path(scratch).is_dir() else []
                self.assertEqual([record.name for record in records], ["20261220-000000-11111111.json"] if status == "fail" else [])
                self.assertEqual("record: " in out.getvalue(), status == "fail")


class RealGateLevelTests(unittest.TestCase):
    def test_the_gate_level_run_passes_on_this_host(self):
        if not (shutil.which("iverilog") and shutil.which("vvp") and smoke.cocotb_available()):
            self.skipTest("Icarus Verilog or cocotb not installed: the gate-level bench was not run")
        try:
            gl.resolve_pdk()
        except gl.GateSkipped as exc:
            self.skipTest(f"IHP-Open-PDK not installed: {exc.reason}")
        with tempfile.TemporaryDirectory() as scratch:
            report = gl.run_gate_level(Path(scratch) / "build")
        self.assertEqual(report["exit"], 0, json.dumps(report["checks"], indent=1))
        self.assertEqual(gl.record_problems(report), [])


if __name__ == "__main__":
    unittest.main()

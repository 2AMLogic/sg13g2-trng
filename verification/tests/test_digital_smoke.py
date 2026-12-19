#!/usr/bin/env python3
"""Hermetic unit tests for ``verification/smoke.py``, the digital smoke runner.

No simulator is needed: each cocotb run is replaced by an injected result,
and tool availability by injected lookups, so every verdict path is
exercised -- a clean run of both benches, a failing or erroring cocotb
test, a skipped test, an inconsistent fixture, missing tools with and
without ``--require-tools``, and a planted fault the bench does or does not
catch. The tool-gated tests run cocotb + Icarus in a long build path
and exercise a real setup failure.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

VERIFICATION_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = VERIFICATION_DIR.parent
sys.path.insert(0, str(VERIFICATION_DIR))

import conditioner_model as cm  # noqa: E402
import smoke  # noqa: E402

FOUND = lambda name: f"/usr/bin/{name}"  # noqa: E731
HEALTH_CASES = sorted(smoke.REQUIRED_CASES)
CONDITIONER_CASES = sorted(smoke.CONDITIONER_CASES)
RANDOMIZED_CASE = "test_random_blocks_match_the_model"


def clean(names: list[str]) -> dict:
    """A cocotb run in which every case passed."""
    return {
        "tests": len(names),
        "failures": 0,
        "errors": 0,
        "skipped": 0,
        "failed": [],
        "names": list(names),
    }


def caught(block: int) -> dict:
    """A planted-fault run with a readback mismatch in the randomized case."""
    return dict(
        clean(CONDITIONER_CASES),
        failures=1,
        failed=[RANDOMIZED_CASE],
        word_mismatch={"block": block, "actual": 0, "expected": 1},
    )


CLEAN = clean(HEALTH_CASES)
#: check name -> the FakeSimulator result it is reported from
SIMULATED = {"cocotb_bench": "health", "conditioner_bench": "conditioner"}
CHECKS = (
    "fixture_consistent",
    "rtl_defaults_match_fixture",
    "cocotb_bench",
    "conditioner_bench",
    "conditioner_negative_control",
)


class FakeSimulator:
    """Stands in for the simulator: records every run and answers with the
    health-test, conditioner and per-planted-fault results it was given."""

    def __init__(self, health=None, conditioner=None, **faults) -> None:
        self.health = health if health is not None else dict(CLEAN)
        self.conditioner = (
            conditioner if conditioner is not None else clean(CONDITIONER_CASES)
        )
        self.faults = dict(wrong_polynomial=caught(0), no_state_clear=caught(1))
        self.faults.update(faults)
        self.runs: list[smoke.Run] = []

    def __call__(self, run: smoke.Run) -> dict:
        self.runs.append(run)
        if run.fault is not None:
            return dict(self.faults[run.fault])
        return dict(self.conditioner if run.bench is smoke.CONDITIONER else self.health)


def checks(report: dict) -> dict:
    return {c["name"]: c["pass"] for c in report["checks"]}


def check(report: dict, name: str) -> dict:
    return next(c for c in report["checks"] if c["name"] == name)


class FixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "fixture.json"

    def _write(self, **edits) -> Path:
        fixture = json.loads(smoke.FIXTURE.read_text())
        fixture.update(edits)
        self.path.write_text(json.dumps(fixture))
        return self.path

    def test_committed_fixture_loads_and_its_cutoffs_match_the_formulas(self):
        fixture = smoke.load_fixture()
        self.assertEqual((fixture["c_rct"], fixture["c_apt"]), (41, 793))

    def test_fair_bit_fixtures_require_the_reference_inclusive_apt_cutoff(self):
        for alpha, c_rct, c_apt in ((2.0**-14, 15, 575), (2.0**-40, 41, 626)):
            with self.subTest(alpha=alpha):
                fixture = self._write(assumed_h=1, alpha=alpha, c_rct=c_rct, c_apt=c_apt)
                self.assertEqual(smoke.load_fixture(fixture)["c_apt"], c_apt)
                with self.assertRaisesRegex(
                    smoke.FixtureError, "disagree with the reference formulas"
                ):
                    smoke.load_fixture(
                        self._write(assumed_h=1, alpha=alpha, c_rct=c_rct, c_apt=c_apt - 1)
                    )

    def test_cutoffs_that_drift_from_their_derivation_are_refused(self):
        with self.assertRaisesRegex(
            smoke.FixtureError, "disagree with the reference formulas"
        ):
            smoke.load_fixture(self._write(c_apt=800))
        with self.assertRaisesRegex(
            smoke.FixtureError, "disagree with the reference formulas"
        ):
            smoke.load_fixture(self._write(assumed_h=0.9))

    def test_malformed_fields_are_refused(self):
        for bad in (
            dict(window=0),
            dict(c_rct=2.5),
            dict(c_apt=True),
            dict(c_apt=5000),
            dict(streams={}),
            dict(assumed_h="high"),
        ):
            with self.subTest(bad=bad), self.assertRaises(smoke.FixtureError):
                smoke.load_fixture(self._write(**bad))
        with self.assertRaises(smoke.FixtureError):
            smoke.load_fixture(self.root / "absent.json")

    def test_rtl_defaults_are_parsed_and_compared_with_the_fixture(self):
        self.assertEqual(
            smoke.rtl_default_defines(),
            {"TRNG_HEALTH_C_RCT": 41, "TRNG_HEALTH_C_APT": 793, "TRNG_HEALTH_W": 1024},
        )
        self.assertEqual(smoke.rtl_defaults_match(smoke.load_fixture()), [])
        text = "`define TRNG_HEALTH_C_RCT 7\n`define TRNG_HEALTH_C_APT 3\n`define TRNG_HEALTH_W 4 \n"
        self.assertEqual(smoke.rtl_default_defines(text)["TRNG_HEALTH_W"], 4)
        with self.assertRaises(smoke.FixtureError):
            smoke.rtl_default_defines("`define TRNG_HEALTH_W 4\n")


class PrerequisiteTests(unittest.TestCase):
    def test_missing_tools_are_all_named(self):
        with self.assertRaises(smoke.SmokeSkipped) as caught:
            smoke.prerequisites(which=lambda name: None, cocotb=lambda: False)
        for needle in (
            "iverilog not found on PATH",
            "vvp not found on PATH",
            "cocotb Python package is not importable",
        ):
            self.assertIn(needle, caught.exception.reason)

    def test_present_tools_pass(self):
        smoke.prerequisites(which=FOUND, cocotb=lambda: True)

    def test_run_skips_before_touching_the_simulator_when_a_tool_is_missing(self):
        sim = FakeSimulator()
        report = smoke.run_smoke(
            self.scratch(),
            which=lambda name: None if name == "vvp" else f"/usr/bin/{name}",
            cocotb=lambda: True,
            run_bench=sim,
        )
        self.assertEqual((report["status"], report["exit"]), ("skipped", 0))
        self.assertIn("vvp not found on PATH", report["skip_reason"])
        self.assertEqual(sim.runs, [])

    @staticmethod
    def scratch() -> Path:
        tmp = tempfile.TemporaryDirectory()
        return Path(tmp.name)

    def test_require_tools_turns_a_skip_into_a_failure(self):
        saved = smoke.prerequisites
        smoke.prerequisites = lambda **_: saved(
            which=lambda name: None, cocotb=lambda: True
        )
        self.addCleanup(setattr, smoke, "prerequisites", saved)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = smoke.main(["--require-tools", "--json"])
        self.assertEqual(code, 1)
        self.assertIn(
            "FAIL (--require-tools): iverilog not found on PATH", err.getvalue()
        )
        self.assertIn('"status": "skipped"', out.getvalue())


class ResultParsingTests(unittest.TestCase):
    def test_junit_counts_failures_errors_and_skips(self):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "results.xml"
            path.write_text(
                '<?xml version="1.0" encoding="UTF-8"?>\n<testsuite name="trng_health_test" tests="4" failures="1" errors="1" skipped="1">\n'
                '<testcase name="ok_test"/>\n<testcase name="bad_test"><failure/></testcase>\n'
                '<testcase name="boom_test"><error/></testcase>\n<testcase name="skip_test"><skipped/></testcase>\n</testsuite>\n'
            )
            results = smoke.parse_results(path)
        self.assertEqual(
            (
                results["tests"],
                results["failures"],
                results["errors"],
                results["skipped"],
            ),
            (4, 1, 1, 1),
        )
        self.assertEqual(sorted(results["failed"]), ["bad_test", "boom_test"])


class VerdictTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.build = Path(tmp.name)

    def run_smoke(self, sim: FakeSimulator | None = None, **overrides) -> dict:
        kwargs = dict(
            which=FOUND, cocotb=lambda: True, run_bench=sim or FakeSimulator()
        )
        kwargs.update(overrides)
        with contextlib.redirect_stderr(io.StringIO()):
            return smoke.run_smoke(self.build, **kwargs)

    def test_a_clean_run_passes_with_every_check(self):
        report = self.run_smoke()
        self.assertEqual((report["status"], report["exit"]), ("pass", 0))
        self.assertEqual(checks(report), dict.fromkeys(CHECKS, True))
        self.assertIn(
            "4/4 cocotb tests passed", check(report, "cocotb_bench")["detail"]
        )
        self.assertIn(
            f"{len(CONDITIONER_CASES)}/{len(CONDITIONER_CASES)} cocotb tests passed",
            check(report, "conditioner_bench")["detail"],
        )
        self.assertIn(
            "mismatch at randomized block 0",
            check(report, "conditioner_negative_control")["detail"],
        )

    def test_each_bench_and_each_planted_fault_is_run_once_in_its_own_build(self):
        sim = FakeSimulator()
        report = self.run_smoke(sim)
        self.assertEqual(
            [(run.bench.name, run.fault) for run in sim.runs],
            [
                ("health_test", None),
                ("conditioner", None),
                ("conditioner", "wrong_polynomial"),
                ("conditioner", "no_state_clear"),
            ],
        )
        builds = [run.build for run in sim.runs]
        self.assertEqual(len(set(builds)), len(builds))
        self.assertEqual(set(report["benches"]), {"health_test", "conditioner"})
        self.assertEqual(set(report["planted_faults"]), set(smoke.PLANTED_FAULTS))
        self.assertEqual(
            report["benches"]["health_test"]["names"], sorted(smoke.REQUIRED_CASES)
        )

    def test_the_health_bench_carries_the_fixture_defines_and_the_conditioner_none(
        self,
    ):
        sim = FakeSimulator()
        self.run_smoke(sim)
        health, conditioner = sim.runs[:2]
        self.assertEqual(health.defines, smoke.defines(smoke.load_fixture()))
        self.assertEqual(conditioner.defines, {})

    def test_filtered_or_substituted_cases_fail_even_if_all_reported_cases_pass(self):
        for cases, name in (
            (HEALTH_CASES, "cocotb_bench"),
            (CONDITIONER_CASES, "conditioner_bench"),
        ):
            for partial in ([cases[0]], cases[:-1] + [cases[0]]):
                with self.subTest(bench=name, partial=partial):
                    sim = FakeSimulator(**{SIMULATED[name]: clean(partial)})
                    report = self.run_smoke(sim)
                    self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                    self.assertFalse(checks(report)[name])
                    self.assertIn(cases[-1], check(report, name)["detail"])

    def test_a_failing_or_erroring_cocotb_test_fails_the_smoke(self):
        for name in ("cocotb_bench", "conditioner_bench"):
            for results in (
                dict(CLEAN, failures=1, failed=["test_x"]),
                dict(CLEAN, errors=1, failed=["test_y"]),
            ):
                with self.subTest(bench=name, results=results):
                    report = self.run_smoke(FakeSimulator(**{SIMULATED[name]: results}))
                    self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                    self.assertFalse(checks(report)[name])
                    self.assertIn(results["failed"][0], check(report, name)["detail"])

    def test_a_skipped_or_empty_bench_is_not_a_pass(self):
        for name in ("cocotb_bench", "conditioner_bench"):
            for results in (dict(CLEAN, skipped=1), dict(CLEAN, tests=0, names=[])):
                with self.subTest(bench=name, results=results):
                    report = self.run_smoke(FakeSimulator(**{SIMULATED[name]: results}))
                    self.assertEqual(report["exit"], 1)

    def test_an_inconsistent_fixture_fails_before_any_bench_runs(self):
        sim = FakeSimulator()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "fixture.json"
        fixture = json.loads(smoke.FIXTURE.read_text())
        fixture["c_rct"] = 40
        path.write_text(json.dumps(fixture))
        report = smoke.run_smoke(
            self.build,
            fixture_path=path,
            which=FOUND,
            cocotb=lambda: True,
            run_bench=sim,
        )
        self.assertEqual((report["status"], report["exit"]), ("fail", 1))
        self.assertFalse(checks(report)["fixture_consistent"])
        self.assertEqual(sim.runs, [])

    def test_an_rtl_default_drift_fails_even_when_the_bench_passes(self):
        text = smoke.RTL.read_text().replace(
            "`define TRNG_HEALTH_W 1024", "`define TRNG_HEALTH_W 512"
        )
        saved = smoke.rtl_default_defines
        smoke.rtl_default_defines = lambda: saved(text)
        self.addCleanup(setattr, smoke, "rtl_default_defines", saved)
        report = self.run_smoke()
        self.assertEqual(report["exit"], 1)
        self.assertIn(
            "TRNG_HEALTH_W: RTL default 512 != fixture 1024",
            check(report, "rtl_defaults_match_fixture")["detail"],
        )

    def test_defines_carry_the_fixture_into_the_simulator(self):
        self.assertEqual(
            smoke.defines(smoke.load_fixture()),
            {
                "TRNG_HEALTH_C_RCT": 41,
                "TRNG_HEALTH_C_APT": 793,
                "TRNG_HEALTH_W": 1024,
            },
        )

    @staticmethod
    def as_the_runners_render(value: object) -> tuple[str, str]:
        """``-DNAME=`` as cocotb 1.9's Icarus runner interpolates ``value``
        and as cocotb 2.x's serialises it (an SV literal: a ``str`` is
        quoted) before the simulator sees it."""
        as_2x = str(value) if isinstance(value, (int, float)) else f'"{value}"'
        return f"-DNAME={value}", f"-DNAME={as_2x}"

    def test_defines_render_identically_under_cocotb_1_9_and_2_x(self):
        """A ``str`` define reaches the RTL from cocotb 2.x as ``"41"``: the
        packed ASCII constant 13361, a cutoff no fixture stream can reach."""
        for name, value in smoke.defines(smoke.load_fixture()).items():
            with self.subTest(define=name):
                self.assertIs(type(value), int)
                bare = f"-DNAME={value}"
                self.assertEqual(self.as_the_runners_render(value), (bare, bare))
        self.assertEqual(
            self.as_the_runners_render("41"), ("-DNAME=41", '-DNAME="41"')
        )

    def test_text_report(self):
        report = self.run_smoke()
        text = smoke.format_report(report)
        self.assertIn("FIXTURE values, not ratified", text)
        self.assertIn("PASS  cocotb_bench: 4/4 cocotb tests passed", text)
        passed = (
            f"{len(CONDITIONER_CASES)}/{len(CONDITIONER_CASES)} cocotb tests passed"
        )
        self.assertIn("PASS  conditioner_bench: " + passed, text)
        control = check(report, "conditioner_negative_control")["detail"]
        self.assertIn("wrong_polynomial:", control)
        self.assertIn("RESULT: PASS", text)
        skipped = smoke.format_report(
            self.run_smoke(FakeSimulator(), which=lambda name: None)
        )
        self.assertIn("SKIP: cocotb bench -- iverilog not found on PATH", skipped)


class NegativeControlTests(unittest.TestCase):
    def run_planted(self, results: dict) -> dict:
        """A run in which the ``no_state_clear`` build answered ``results``."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with contextlib.redirect_stderr(io.StringIO()):
            return smoke.run_smoke(
                Path(tmp.name),
                which=FOUND,
                cocotb=lambda: True,
                run_bench=FakeSimulator(no_state_clear=results),
            )

    def test_a_planted_fault_the_bench_does_not_catch_fails_the_smoke(self):
        for fault in smoke.PLANTED_FAULTS:
            with self.subTest(fault=fault):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                with contextlib.redirect_stderr(io.StringIO()):
                    report = smoke.run_smoke(
                        Path(tmp.name),
                        which=FOUND,
                        cocotb=lambda: True,
                        run_bench=FakeSimulator(**{fault: clean(CONDITIONER_CASES)}),
                    )
            self.assertEqual(report["exit"], 1)
            control = check(report, "conditioner_negative_control")
            self.assertFalse(control["pass"])
            self.assertIn(f"{fault}: NOT caught", control["detail"])
            others = [
                c["pass"] for c in report["checks"] if c["name"] != control["name"]
            ]
            self.assertTrue(all(others))

    def test_a_crash_is_not_a_caught_fault(self):
        """An errored run, a skipped case or a short run did not detect anything."""
        for results in (
            dict(caught(1), errors=1),
            dict(caught(1), skipped=1),
            dict(caught(1), names=CONDITIONER_CASES[:1]),
            dict(CLEAN, tests=0, names=[]),
        ):
            with self.subTest(results=results):
                report = self.run_planted(results)
            self.assertFalse(checks(report)["conditioner_negative_control"])

    def test_a_detection_requires_the_expected_readback_mismatch(self):
        for results in (
            dict(caught(1), word_mismatch=None),
            caught(0),
            dict(caught(1), word_mismatch={"block": 1, "actual": 1, "expected": 1}),
            dict(caught(1), failed=["test_known_answer_block"]),
        ):
            with self.subTest(results=results):
                report = self.run_planted(results)
                self.assertFalse(checks(report)["conditioner_negative_control"])

    def test_every_planted_fault_changes_the_committed_rtl_at_one_site(self):
        """The anchors keep the control honest: each fault is a real edit of
        ``rtl/trng_conditioner.v`` whose anchor occurs exactly once there."""
        text = smoke.CONDITIONER.rtl.read_text()
        for fault, (anchor, replacement) in smoke.PLANTED_FAULTS.items():
            with self.subTest(fault=fault):
                planted = smoke.plant_fault(text, fault)
                self.assertEqual(text.count(anchor), 1)
                before, after = text.splitlines(), planted.splitlines()
                self.assertEqual(len(before), len(after))
                changed = [(b, a) for b, a in zip(before, after, strict=True) if b != a]
                self.assertEqual(len(changed), 1)
                self.assertEqual(
                    changed[0][1], changed[0][0].replace(anchor, replacement)
                )

    def test_a_fault_that_cannot_be_planted_is_refused(self):
        with self.assertRaises(ValueError):
            smoke.plant_fault("module m; endmodule", "stuck_bit")
        for text in ("module m; endmodule", "a a a"):
            with self.subTest(text=text), self.assertRaises(smoke.FixtureError):
                smoke.plant_fault(text, "wrong_polynomial")
        with self.assertRaises(smoke.FixtureError):
            smoke.plant_fault("x crc_next y crc_next z", "no_state_clear")


class ConditionerVectorTests(unittest.TestCase):
    def test_the_vector_file_holds_the_model_blocks_as_little_endian_words(self):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "samples.hex"
            count = smoke.write_conditioner_vectors(path)
            lines = path.read_text().split()
        self.assertEqual((count, len(lines)), (4 * smoke.CONDITIONER_BLOCKS,) * 2)
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{8}", line) for line in lines))
        words = [int(line, 16) for line in lines]
        first, second = cm.uniform_blocks(smoke.CONDITIONER_SEED, 2)
        self.assertEqual(words[:8], cm.pack_words(first + second))

    def test_there_are_enough_distinct_randomized_blocks(self):
        """The COND row asks for no fewer than 10**4 randomized blocks."""
        self.assertGreaterEqual(smoke.CONDITIONER_BLOCKS, 10_000)
        blocks = cm.uniform_blocks(smoke.CONDITIONER_SEED, 50)
        self.assertEqual(len({tuple(block) for block in blocks}), 50)
        self.assertEqual({bit for block in blocks for bit in block}, {0, 1})

    def test_the_bench_memory_holds_the_whole_vector_file(self):
        text = smoke.CONDITIONER.hdl_sources[0].read_text()
        capacity = re.search(r"parameter\s+integer\s+SAMPLE_WORDS\s*=\s*(\d+)", text)
        self.assertIsNotNone(
            capacity, "no SAMPLE_WORDS default in trng_conditioner_bench.v"
        )
        self.assertGreaterEqual(int(capacity.group(1)), 4 * smoke.CONDITIONER_BLOCKS)


class RealBenchTests(unittest.TestCase):
    def setUp(self) -> None:
        if not (shutil.which("iverilog") and shutil.which("vvp")):
            self.skipTest(
                "Icarus Verilog not installed: the cocotb benches were not compiled or run"
            )
        if not smoke.cocotb_available():
            self.skipTest("cocotb not installed: the cocotb benches were not run")
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PYTEST_CURRENT_TEST", None)
        os.environ.pop("TRNG_COND_SAMPLES", None)
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.build = Path(scratch.name)

    def test_the_real_benches_and_planted_faults_work_in_a_long_build_path(self):
        build = self.build / ("long-build-" + "x" * 128)
        with contextlib.redirect_stderr(io.StringIO()):
            report = smoke.run_smoke(build)
        self.assertEqual(report["exit"], 0, json.dumps(report, indent=1))
        for name, cases in (
            ("health_test", HEALTH_CASES),
            ("conditioner", CONDITIONER_CASES),
        ):
            self.assertEqual(sorted(report["benches"][name]["names"]), cases)
        for fault, block in (("wrong_polynomial", 0), ("no_state_clear", 1)):
            mismatch = report["planted_faults"][fault]["word_mismatch"]
            self.assertEqual(mismatch["block"], block)
        self.assertNotIn("skip_reason", report)

    def test_a_real_vector_setup_failure_does_not_count_as_a_detection(self):
        fake = FakeSimulator()

        def run_bench(run: smoke.Run) -> dict:
            if run.fault == "no_state_clear":
                # Run the committed RTL without setting up the sample vectors.
                bench = replace(run.bench, vector_words=0)
                return smoke._run_cocotb(replace(run, bench=bench, fault=None))
            return fake(run)

        with contextlib.redirect_stderr(io.StringIO()):
            report = smoke.run_smoke(self.build, run_bench=run_bench)
        setup_failure = report["planted_faults"]["no_state_clear"]
        self.assertEqual(sorted(setup_failure["names"]), CONDITIONER_CASES)
        self.assertEqual(setup_failure["failed"], [RANDOMIZED_CASE])
        self.assertEqual((setup_failure["failures"], setup_failure["errors"]), (1, 0))
        self.assertEqual(report["exit"], 1)
        control = check(report, "conditioner_negative_control")
        self.assertFalse(control["pass"])
        self.assertIn("no_state_clear: NOT caught", control["detail"])


if __name__ == "__main__":
    unittest.main()

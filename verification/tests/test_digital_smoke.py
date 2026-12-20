#!/usr/bin/env python3
"""Hermetic unit tests for ``verification/smoke.py``, the digital smoke runner.

No simulator is needed: each cocotb run is replaced by an injected result,
and tool availability by injected lookups, so every verdict path is
exercised -- a clean run of both benches, a failing or erroring cocotb
test, a skipped test, an inconsistent fixture, missing tools with and
without ``--require-tools``, and a planted fault the bench does or does not
catch. The tool-gated tests run cocotb + Icarus in a long build path
and exercise a real setup failure.  The digital partition's two benches and
its planted-fault control are covered the same way: a planted fault counts
as caught only when its own bench case failed at its own named assertion.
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
import digital_model as dgm  # noqa: E402
import health_model as hm  # noqa: E402
import smoke  # noqa: E402

FOUND = lambda name: f"/usr/bin/{name}"  # noqa: E731
HEALTH_CASES = sorted(smoke.REQUIRED_CASES)
CONDITIONER_CASES = sorted(smoke.CONDITIONER_CASES)
DIGITAL_CASES = sorted(smoke.DIGITAL_CASES)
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
SIMULATED = {
    "cocotb_bench": "health",
    "conditioner_bench": "conditioner",
    "digital_bench": "digital",
    "digital_small_bench": "digital_small",
}
CHECKS = (
    "fixture_consistent",
    "rtl_defaults_match_fixture",
    "cocotb_bench",
    "conditioner_bench",
    "digital_bench",
    "digital_small_bench",
    "conditioner_negative_control",
    "digital_negative_control",
)


def caught_digital(fault: str) -> dict:
    """A planted-digital-fault run in which the guarding case failed at its
    own named assertion."""
    planted = smoke.DIGITAL_PLANTED_FAULTS[fault]
    return dict(
        clean(DIGITAL_CASES),
        failures=1,
        failed=[planted.case],
        detections=[{"case": planted.case, "check": planted.check, "detail": "planted"}],
    )


class FakeSimulator:
    """Stands in for the simulator: records every run and answers with the
    per-bench and per-planted-fault results it was given."""

    def __init__(self, health=None, conditioner=None, digital=None, digital_small=None, **faults) -> None:
        self.health = health if health is not None else dict(CLEAN)
        self.conditioner = (
            conditioner if conditioner is not None else clean(CONDITIONER_CASES)
        )
        self.digital = digital if digital is not None else clean(DIGITAL_CASES)
        self.digital_small = (
            digital_small if digital_small is not None else clean(DIGITAL_CASES)
        )
        self.faults = dict(wrong_polynomial=caught(0), no_state_clear=caught(1))
        self.digital_faults = {
            fault: caught_digital(fault) for fault in smoke.DIGITAL_PLANTED_FAULTS
        }
        for fault, results in faults.items():
            if fault in smoke.DIGITAL_PLANTED_FAULTS:
                self.digital_faults[fault] = results
            else:
                self.faults[fault] = results
        self.runs: list[smoke.Run] = []

    def __call__(self, run: smoke.Run) -> dict:
        self.runs.append(run)
        if run.fault is not None:
            table = self.digital_faults if run.bench is smoke.DIGITAL else self.faults
            return dict(table[run.fault])
        return dict(
            {
                "health_test": self.health,
                "conditioner": self.conditioner,
                "digital": self.digital,
                "digital_small": self.digital_small,
            }[run.bench.name]
        )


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
        for name in ("digital", "digital_small"):
            self.assertIn("13/13 cocotb tests passed", check(report, f"{name}_bench")["detail"])
        control = check(report, "digital_negative_control")["detail"]
        for fault, planted in smoke.DIGITAL_PLANTED_FAULTS.items():
            self.assertIn(f"{fault}: {planted.case} failed at {planted.check}", control)

    def test_each_bench_and_each_planted_fault_is_run_once_in_its_own_build(self):
        sim = FakeSimulator()
        report = self.run_smoke(sim)
        self.assertEqual(
            [(run.bench.name, run.fault) for run in sim.runs],
            [
                ("health_test", None),
                ("conditioner", None),
                ("digital", None),
                ("digital_small", None),
                ("conditioner", "wrong_polynomial"),
                ("conditioner", "no_state_clear"),
                ("digital", "retrip_off_by_one"),
                ("digital", "no_first_trip_flush"),
                ("digital", "retrip_does_not_latch"),
            ],
        )
        builds = [run.build for run in sim.runs]
        self.assertEqual(len(set(builds)), len(builds))
        self.assertEqual(set(report["benches"]), {"health_test", "conditioner", "digital", "digital_small"})
        self.assertEqual(set(report["planted_faults"]), set(smoke.PLANTED_FAULTS))
        self.assertEqual(set(report["digital_planted_faults"]), set(smoke.DIGITAL_PLANTED_FAULTS))
        for fault, results in report["digital_planted_faults"].items():
            self.assertEqual(results["build_dir"], sim.runs[-len(smoke.DIGITAL_PLANTED_FAULTS) + list(smoke.DIGITAL_PLANTED_FAULTS).index(fault)].build.as_posix())
        self.assertEqual(
            report["benches"]["health_test"]["names"], sorted(smoke.REQUIRED_CASES)
        )

    def test_the_health_bench_carries_the_fixture_defines_and_the_conditioner_none(
        self,
    ):
        sim = FakeSimulator()
        self.run_smoke(sim)
        health, conditioner, digital, small = sim.runs[:4]
        self.assertEqual(health.defines, smoke.defines(smoke.load_fixture()))
        self.assertEqual(conditioner.defines, {})
        self.assertEqual((digital.defines, small.defines), ({}, {}))
        self.assertEqual(digital.bench.parameters, smoke.DIGITAL_CONFIGS["digital"].parameters)
        self.assertEqual(small.bench.parameters, smoke.DIGITAL_CONFIGS["digital_small"].parameters)

    def test_filtered_or_substituted_cases_fail_even_if_all_reported_cases_pass(self):
        for cases, name in (
            (HEALTH_CASES, "cocotb_bench"),
            (CONDITIONER_CASES, "conditioner_bench"),
            (DIGITAL_CASES, "digital_bench"),
            (DIGITAL_CASES, "digital_small_bench"),
        ):
            for partial in ([cases[0]], cases[:-1] + [cases[0]]):
                with self.subTest(bench=name, partial=partial):
                    sim = FakeSimulator(**{SIMULATED[name]: clean(partial)})
                    report = self.run_smoke(sim)
                    self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                    self.assertFalse(checks(report)[name])
                    self.assertIn(cases[-1], check(report, name)["detail"])

    def test_a_failing_or_erroring_cocotb_test_fails_the_smoke(self):
        for name in SIMULATED:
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
        for name in SIMULATED:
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
        self.assertIn("PASS  digital_bench: 13/13 cocotb tests passed", text)
        self.assertIn("PASS  digital_small_bench: 13/13 cocotb tests passed", text)
        self.assertIn("planted digital fault retrip_off_by_one: build dir:", text)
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
        the committed RTL whose anchor occurs exactly once there."""
        for text, table in (
            (smoke.CONDITIONER.rtl.read_text(), smoke.PLANTED_FAULTS),
            (smoke.DIGITAL.rtl.read_text(), smoke.DIGITAL_PLANTED_FAULTS),
        ):
            for fault in table:
                with self.subTest(fault=fault):
                    anchor, replacement = table[fault][:2]
                planted = smoke.plant_fault(text, fault, table)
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
        with self.assertRaises(ValueError):
            smoke.plant_fault("module m; endmodule", "no_first_trip_flush")
        with self.assertRaises(smoke.FixtureError):
            smoke.plant_fault("x x", "no_first_trip_flush", smoke.DIGITAL_PLANTED_FAULTS)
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


class DigitalControlTests(unittest.TestCase):
    def run_fault(self, results: dict, fault: str = "retrip_off_by_one") -> dict:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with contextlib.redirect_stderr(io.StringIO()):
            return smoke.run_smoke(
                Path(tmp.name),
                which=FOUND,
                cocotb=lambda: True,
                run_bench=FakeSimulator(**{fault: results}),
            )

    def test_a_planted_digital_fault_is_caught_by_its_own_assertion(self):
        for fault, planted in smoke.DIGITAL_PLANTED_FAULTS.items():
            with self.subTest(fault=fault):
                report = self.run_fault(caught_digital(fault), fault)
                self.assertEqual((report["status"], report["exit"]), ("pass", 0))
                control = check(report, "digital_negative_control")
                self.assertTrue(control["pass"])
                self.assertIn(f"{fault}: {planted.case} failed at {planted.check}", control["detail"])
                others = [
                    c["pass"] for c in report["checks"] if c["name"] != control["name"]
                ]
                self.assertTrue(all(others))

    def test_an_unrelated_failure_does_not_catch_a_planted_digital_fault(self):
        """A passing bench, another case or assertion failing, a missing
        record, a crash, a skip or a short run is not a detection."""
        planted = smoke.DIGITAL_PLANTED_FAULTS["retrip_off_by_one"]
        for results in (
            clean(DIGITAL_CASES),
            dict(caught_digital("retrip_off_by_one"), failed=["test_single_transient_trip_recovers_into_a_fresh_word"]),
            dict(caught_digital("retrip_off_by_one"), detections=[{"case": planted.case, "check": "model_pins", "detail": ""}]),
            dict(caught_digital("retrip_off_by_one"), detections=[{"case": "test_raw_tap_is_never_gated", "check": planted.check, "detail": ""}]),
            dict(caught_digital("retrip_off_by_one"), detections=[]),
            dict(caught_digital("retrip_off_by_one"), errors=1),
            dict(caught_digital("retrip_off_by_one"), skipped=1),
            dict(caught_digital("retrip_off_by_one"), tests=6, names=DIGITAL_CASES[:6]),
        ):
            with self.subTest(results=results):
                report = self.run_fault(results)
                self.assertEqual(report["exit"], 1)
                control = check(report, "digital_negative_control")
                self.assertFalse(control["pass"])
                self.assertIn("retrip_off_by_one: NOT caught", control["detail"])


class DigitalConfigTests(unittest.TestCase):
    def test_the_cutoffs_come_from_the_spec_formulas(self):
        design = smoke.DIGITAL_CONFIGS["digital"]
        self.assertEqual((design.n, design.w, design.c_rct, design.c_apt), (3, 1024, 87, 828))
        self.assertEqual(design.c_live, (1076, 639, 87))
        small = smoke.DIGITAL_CONFIGS["digital_small"]
        self.assertEqual((small.n, small.w, small.c_rct, small.c_apt, small.c_live), (2, 64, 20, 51, (64, 24)))
        for config in (design, small):
            with self.subTest(config=config.name):
                # Ring 0's cutoff is the qualification length, so the bench
                # can drive a retrip on its last sample; another ring's is shorter.
                length = dgm.qualification_length(config.w, config.c_rct, config.c_live)
                self.assertEqual((length, config.c_live[0]), (length, length))
                self.assertLess(min(config.c_live[1:]), length)
                self.assertEqual(config.k, 4)
                self.assertEqual(dict(config.parameters)["C_LIVE"], dgm.pack_c_live(config.c_live))

    def test_the_rtl_defaults_are_the_design_point(self):
        """``rtl/trng_digital.v`` carries the spec's design-point cutoffs as
        its in-file parameter defaults, one cutoff for every ring."""
        text = smoke.DIGITAL_RTL.read_text()
        defaults = {
            name: re.search(rf"parameter\s+integer\s+{name}\s*=\s*(\d+)", text)
            for name in ("N", "W", "C_RCT", "C_APT", "K")
        }
        parsed = {name: int(match.group(1)) for name, match in defaults.items()}
        self.assertEqual(
            parsed,
            {
                "N": 3,
                "W": 1024,
                "C_RCT": hm.c_rct(0.5, smoke.ALPHA_TEST),
                "C_APT": hm.c_apt(0.5, smoke.ALPHA_TEST, 1024),
                "K": 4,
            },
        )
        self.assertRegex(text, r"parameter\s+\[16\*N-1:0\]\s+C_LIVE\s*=\s*\{N\{16'd1076\}\}")
        self.assertEqual(1076, dgm.c_live(0.04, smoke.ALPHA_TEST))

    def test_every_bench_declares_every_case_and_every_fault_its_guard(self):
        for bench in (smoke.DIGITAL, smoke.DIGITAL_SMALL):
            self.assertEqual(bench.required_cases, smoke.DIGITAL_CASES)
            self.assertEqual(bench.rtl, smoke.DIGITAL_RTL)
            self.assertIn(REPO_ROOT / "rtl" / "trng_conditioner.v", bench.hdl_sources)
        self.assertEqual(len(smoke.DIGITAL_CASES), 13)
        for planted in smoke.DIGITAL_PLANTED_FAULTS.values():
            self.assertIn(planted.case, smoke.DIGITAL_CASES)
            self.assertNotEqual(planted.anchor, planted.replacement)

    def test_the_vector_file_holds_the_bench_stream(self):
        for name, config in smoke.DIGITAL_CONFIGS.items():
            with self.subTest(config=name), tempfile.TemporaryDirectory() as scratch:
                path = Path(scratch) / "samples.hex"
                count = smoke.write_digital_vectors(path, config)
                lines = path.read_text().split()
                stream = dgm.bench_stream(dgm.BENCH_STREAM_SEED, config.n, config.c_rct, config.c_live)
            self.assertEqual((count, len(lines), len(stream)), (len(stream),) * 3)
            self.assertTrue(all(re.fullmatch(r"[0-9a-f]{8}", line) for line in lines))
            self.assertEqual([int(line, 16) for line in lines[:3]], stream[:3])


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
        for name in ("digital", "digital_small"):
            self.assertEqual(sorted(report["benches"][name]["names"]), DIGITAL_CASES)
            self.assertNotIn("detections", report["benches"][name])
        for fault, planted in smoke.DIGITAL_PLANTED_FAULTS.items():
            records = report["digital_planted_faults"][fault]["detections"]
            self.assertTrue(
                any(r["case"] == planted.case and r["check"] == planted.check for r in records),
                fault,
            )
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

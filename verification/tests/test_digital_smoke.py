#!/usr/bin/env python3
"""Hermetic unit tests for ``verification/smoke.py``, the digital smoke runner.

No simulator is needed: the cocotb run is replaced by an injected result,
and tool availability by injected lookups, so every verdict path is
exercised -- a clean bench, a failing or erroring cocotb test, a skipped
test, an inconsistent fixture, missing tools with and without
``--require-tools``.  One tool-gated test runs the real cocotb + Icarus
bench and skips, never silently passes, when either is absent.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

VERIFICATION_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(VERIFICATION_DIR))

import smoke  # noqa: E402

FOUND = lambda name: f"/usr/bin/{name}"  # noqa: E731
CLEAN = {
    "tests": 4,
    "failures": 0,
    "errors": 0,
    "skipped": 0,
    "failed": [],
    "names": sorted(smoke.REQUIRED_CASES),
}


def checks(report: dict) -> dict:
    return {c["name"]: c["pass"] for c in report["checks"]}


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
        ran = []
        report = smoke.run_smoke(
            self.scratch(),
            which=lambda name: None if name == "vvp" else f"/usr/bin/{name}",
            cocotb=lambda: True,
            run_tests=lambda *a: ran.append(a),
        )
        self.assertEqual((report["status"], report["exit"]), ("skipped", 0))
        self.assertIn("vvp not found on PATH", report["skip_reason"])
        self.assertEqual(ran, [])

    @staticmethod
    def scratch() -> Path:
        tmp = tempfile.TemporaryDirectory()
        return Path(tmp.name)

    def test_require_tools_turns_a_skip_into_a_failure(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = smoke.main(
                [
                    "--build-dir",
                    str(PrerequisiteTests.scratch()),
                    "--require-tools",
                    "--json",
                ]
            )
        if (
            shutil.which("iverilog")
            and shutil.which("vvp")
            and smoke.cocotb_available()
        ):
            self.skipTest("cocotb and Icarus are installed here: nothing to skip")
        self.assertEqual(code, 1)
        self.assertIn("FAIL (--require-tools)", err.getvalue())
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

    def run_smoke(self, results, **overrides) -> dict:
        kwargs = dict(
            which=FOUND,
            cocotb=lambda: True,
            run_tests=lambda fixture, build: dict(results),
        )
        kwargs.update(overrides)
        with contextlib.redirect_stderr(io.StringIO()):
            return smoke.run_smoke(self.build, **kwargs)

    def test_a_clean_bench_passes_with_every_check(self):
        report = self.run_smoke(CLEAN)
        self.assertEqual((report["status"], report["exit"]), ("pass", 0))
        self.assertEqual(
            checks(report),
            {
                "fixture_consistent": True,
                "rtl_defaults_match_fixture": True,
                "cocotb_bench": True,
            },
        )
        self.assertIn("4/4 cocotb tests passed", report["checks"][-1]["detail"])

    def test_filtered_or_substituted_cases_fail_even_if_all_reported_cases_pass(self):
        names = CLEAN["names"]
        for partial in ([names[0]], names[:-1] + [names[0]]):
            with self.subTest(partial=partial):
                report = self.run_smoke(dict(CLEAN, tests=len(partial), names=partial))
                self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                self.assertIn(names[-1], report["checks"][-1]["detail"])

    def test_a_failing_or_erroring_cocotb_test_fails_the_smoke(self):
        for results in (
            dict(CLEAN, failures=1, failed=["test_x"]),
            dict(CLEAN, errors=1, failed=["test_y"]),
        ):
            with self.subTest(results=results):
                report = self.run_smoke(results)
                self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                self.assertFalse(checks(report)["cocotb_bench"])
                self.assertIn(results["failed"][0], report["checks"][-1]["detail"])

    def test_a_skipped_or_empty_bench_is_not_a_pass(self):
        for results in (dict(CLEAN, skipped=1), dict(CLEAN, tests=0, names=[])):
            with self.subTest(results=results):
                self.assertEqual(self.run_smoke(results)["exit"], 1)

    def test_an_inconsistent_fixture_fails_before_the_bench_runs(self):
        ran = []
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
            run_tests=lambda *a: ran.append(a),
        )
        self.assertEqual((report["status"], report["exit"]), ("fail", 1))
        self.assertFalse(checks(report)["fixture_consistent"])
        self.assertEqual(ran, [])

    def test_an_rtl_default_drift_fails_even_when_the_bench_passes(self):
        text = smoke.RTL.read_text().replace(
            "`define TRNG_HEALTH_W 1024", "`define TRNG_HEALTH_W 512"
        )
        saved = smoke.rtl_default_defines
        smoke.rtl_default_defines = lambda: saved(text)
        self.addCleanup(setattr, smoke, "rtl_default_defines", saved)
        report = self.run_smoke(CLEAN)
        self.assertEqual(report["exit"], 1)
        self.assertIn(
            "TRNG_HEALTH_W: RTL default 512 != fixture 1024",
            report["checks"][1]["detail"],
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
        report = self.run_smoke(CLEAN)
        text = smoke.format_report(report)
        self.assertIn("FIXTURE values, not ratified", text)
        self.assertIn("PASS  cocotb_bench: 4/4 cocotb tests passed", text)
        self.assertIn("RESULT: PASS", text)
        skipped = smoke.format_report(self.run_smoke(CLEAN, which=lambda name: None))
        self.assertIn("SKIP: cocotb bench -- iverilog not found on PATH", skipped)


class RealBenchTests(unittest.TestCase):
    def test_the_real_cocotb_icarus_bench_passes(self):
        if not (shutil.which("iverilog") and shutil.which("vvp")):
            self.skipTest(
                "Icarus Verilog not installed: the cocotb bench was not compiled or run"
            )
        if not smoke.cocotb_available():
            self.skipTest("cocotb not installed: the cocotb bench was not run")
        saved = os.environ.pop("PYTEST_CURRENT_TEST", None)
        self.addCleanup(
            lambda: os.environ.update({"PYTEST_CURRENT_TEST": saved}) if saved else None
        )
        with (
            tempfile.TemporaryDirectory() as scratch,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            report = smoke.run_smoke(Path(scratch))
        self.assertEqual(report["exit"], 0, json.dumps(report, indent=1))
        self.assertEqual(len(report["names"]), 4)
        self.assertNotIn("skip_reason", report)


if __name__ == "__main__":
    unittest.main()

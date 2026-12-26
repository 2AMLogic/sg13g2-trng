#!/usr/bin/env python3
"""Hermetic unit tests for ``verification/functional_verification.py``.

No ``klt``, cocotb or simulator is needed: every verdict path is driven
against an injected ``klt`` result -- a passing bench with its planted-fault
control caught, a bench that fails, is cut short or skips a case, a control
that passes, fails elsewhere, skips its guarded case or fails without its
named assertion, and either report with counts that are not the tally of its
per-test statuses or a case listed twice -- and the staging the committed
request cannot do for itself (the vector file, the stale outputs, the
control's scratch tree, the report written only on a pass) is checked
against a temporary tree. The committed request is checked to name exactly
what the runner stages, and the committed report to pass the runner's own
check.

Run from ``verification/``::

    python3 -m unittest discover -s tests -t tests
"""

from __future__ import annotations

import json
import os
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

import digital_model as dgm  # noqa: E402
import functional_verification as fvr  # noqa: E402
import smoke  # noqa: E402

PIN = "git+https://github.com/2AMLogic/klayout-tools@" + "7e828bd9" * 5
PLANTED = smoke.DIGITAL_PLANTED_FAULTS[fvr.CONTROL]
STAGED_TREE = ("layout/toolchain.json", fvr.REQUEST) + fvr.CONTROL_TREE + ("rtl/trng_digital.v",)
CHECKS = ("functional_verification_bench", "functional_verification_negative_control")
ARTIFACTS = Path(".klt") / "functional-verification"


def envelope(status: str = "pass", failed: tuple[str, ...] = (), skipped: tuple[str, ...] = ()) -> dict:
    """A ``klt functional-verification`` report over the bench's cases."""
    tests = [
        {"name": name, "status": "skipped" if name in skipped else "failed" if name in failed else "passed"}
        for name in sorted(smoke.DIGITAL_CASES)
    ]
    return {
        "schema_version": 4,
        "status": status,
        "test_count": len(tests),
        "passed_count": sum(test["status"] == "passed" for test in tests),
        "failed_count": len(failed),
        "skipped_count": len(skipped),
        "tests": tests,
    }


class FakeKlt:
    """Stands in for ``subprocess.run`` and answers like the pinned ``klt``.

    The bench run (no ``--base-dir``) gets ``bench`` with ``bench_exit``; the
    control run gets ``control`` with ``control_exit`` and, when ``detect``,
    the bench's detection record for the planted fault written where the
    control's simulator runs. A ``None`` report is an empty stdout.
    """

    def __init__(
        self,
        bench: dict | None,
        control: dict | None,
        *,
        bench_exit: int = 0,
        control_exit: int = 3,
        detect: bool = True,
        detected_check: str | None = None,
        stderr: str = "",
    ) -> None:
        self.bench, self.control = bench, control
        self.bench_exit, self.control_exit = bench_exit, control_exit
        self.detect, self.detected_check, self.stderr = detect, detected_check or PLANTED.check, stderr
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        self.calls.append((argv, kwargs))
        if "--base-dir" in argv:
            artifacts = Path(argv[argv.index("--base-dir") + 1]) / ARTIFACTS
            if self.detect:
                (artifacts / fvr.DETECTIONS).write_text(
                    json.dumps({"case": PLANTED.case, "check": self.detected_check, "detail": "planted"}) + "\n"
                )
            body, code = self.control, self.control_exit
        else:
            body, code = self.bench, self.bench_exit
        return subprocess.CompletedProcess(
            argv, code, stdout=json.dumps(body) if body is not None else "", stderr=self.stderr
        )


def caught_control() -> dict:
    return envelope("fail", failed=(PLANTED.case,))


def recounted(report: dict, **counts: int) -> dict:
    """``report`` with its per-test list untouched and ``counts`` in place of
    the counts that list tallies to."""
    return {**report, **counts}


def relisted(report: dict, *extra: dict) -> dict:
    """``report`` listing ``extra`` tests after its own, with ``test_count``
    and ``passed_count`` recounted so that only the names are wrong."""
    tests = report["tests"] + list(extra)
    return {
        **report,
        "tests": tests,
        "test_count": len(tests),
        "passed_count": sum(test["status"] == "passed" for test in tests),
    }


def copy_tree(tmp: Path) -> Path:
    """A copy of the files the runner reads, under ``tmp``, pinning ``PIN``."""
    for rel in STAGED_TREE:
        (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / rel, tmp / rel)
    (tmp / "layout" / "toolchain.json").write_text(json.dumps({"klt_install": PIN}))
    return tmp


class StagingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_stage_writes_the_vector_file_and_clears_the_stale_outputs(self):
        artifacts = self.root / ARTIFACTS
        artifacts.mkdir(parents=True)
        (artifacts / fvr.TRANSFER_LOG).write_text("stale\n")
        (artifacts / fvr.DETECTIONS).write_text("{}\n")
        words = fvr.stage(self.root)
        self.assertEqual((artifacts / fvr.VECTORS).read_text().count("\n"), words)
        self.assertFalse((artifacts / fvr.TRANSFER_LOG).exists())
        self.assertFalse((artifacts / fvr.DETECTIONS).exists())

    def test_the_vector_file_is_the_bench_s_own_stream(self):
        words = fvr.stage(self.root)
        lines = (self.root / ARTIFACTS / fvr.VECTORS).read_text().split()
        self.assertEqual(len(lines), words)
        expected = dgm.bench_stream(dgm.BENCH_STREAM_SEED, fvr.CONFIG.n, fvr.CONFIG.c_rct, fvr.CONFIG.c_live)
        self.assertEqual([int(line, 16) for line in lines], expected)

    def test_the_pinned_klt_is_invoked_with_its_own_cocotb_extra(self):
        self.assertEqual(
            fvr.klt_argv(PIN, "functional-verification", fvr.REQUEST, "--format", "json"),
            [
                "uvx",
                "--from",
                f"klayout-tools[{fvr.KLT_EXTRA}] @ {PIN}",
                "klt",
                "functional-verification",
                fvr.REQUEST,
                "--format",
                "json",
            ],
        )

    def test_an_unreadable_pin_fails_before_anything_runs(self):
        (self.root / "layout").mkdir()
        (self.root / "layout" / "toolchain.json").write_text(json.dumps({"klt_install": ""}))
        run = FakeKlt(envelope(), caught_control())
        report = fvr.run_functional_verification(root=self.root, run=run)
        self.assertEqual((report["status"], report["exit"]), ("fail", 1))
        self.assertEqual(run.calls, [])
        self.assertFalse(report["checks"][0]["pass"])
        self.assertIn("klt_install", report["checks"][0]["detail"])

    def test_a_pin_file_the_signoff_grader_refuses_fails_before_anything_runs(self):
        """One reader for the pin: what the grader's strict decoder refuses
        names no ``klt`` here either, so the runners and the grader cannot
        disagree on which install the pin file says."""
        (self.root / "layout").mkdir()
        refused = {
            "a duplicate key": f'{{"klt_install": "{PIN}", "klt_install": "other"}}',
            "a NaN pin": '{"klt_install": NaN}',
            "an Infinity beside the pin": f'{{"klt_install": "{PIN}", "floor": Infinity}}',
        }
        for name, text in refused.items():
            with self.subTest(name=name):
                (self.root / "layout" / "toolchain.json").write_text(text)
                run = FakeKlt(envelope(), caught_control())
                report = fvr.run_functional_verification(root=self.root, run=run)
                self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                self.assertEqual([check["name"] for check in report["checks"]], ["pinned_klt"])
                self.assertFalse(report["checks"][0]["pass"], report["checks"][0])
                self.assertIn("klt_install", report["checks"][0]["detail"])
                self.assertEqual(run.calls, [])

    def test_pin_reader_uses_this_checkout_with_another_harness_on_pythonpath(self):
        harness = self.root / "harness"
        harness.mkdir()
        (harness / "__init__.py").write_text('raise AssertionError("imported harness from PYTHONPATH")\n')
        result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "StagingTests.test_a_pin_file_the_signoff_grader_refuses_fails_before_anything_runs",
            ],
            env={**os.environ, "PYTHONPATH": str(self.root)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class VerdictTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = copy_tree(Path(tmp.name))
        self.build = self.root / "scratch"

    def run_it(self, run: FakeKlt, **options) -> dict:
        return fvr.run_functional_verification(self.build, root=self.root, run=run, **options)

    def test_a_passing_bench_with_its_control_caught_passes(self):
        bench = envelope()
        run = FakeKlt(bench, caught_control())
        report = self.run_it(run)
        self.assertEqual((report["status"], report["exit"]), ("pass", 0))
        self.assertEqual([check["name"] for check in report["checks"]], list(CHECKS))
        self.assertTrue(all(check["pass"] for check in report["checks"]))
        self.assertEqual(report["bench"], bench)
        self.assertEqual(report["klt_install"], PIN)
        self.assertEqual(len(run.calls), 2)
        bench_argv, bench_kwargs = run.calls[0]
        self.assertEqual(bench_argv[-4:], ["functional-verification", fvr.REQUEST, "--format", "json"])
        self.assertNotIn("--base-dir", bench_argv)
        self.assertEqual(bench_kwargs["cwd"], self.root)
        self.assertTrue((self.root / "flow" / ARTIFACTS / fvr.VECTORS).is_file())

    def test_the_control_is_the_same_request_on_a_tree_holding_the_planted_dut(self):
        run = FakeKlt(envelope(), caught_control())
        self.run_it(run)
        control_argv, control_kwargs = run.calls[1]
        at = control_argv.index("--base-dir")
        base = Path(control_argv[at + 1]).resolve()
        self.assertEqual(control_argv[:at] + control_argv[at + 2 :], run.calls[0][0])
        self.assertEqual(control_kwargs["cwd"], self.root)
        scratch = (self.root / "scratch").resolve()
        self.assertEqual(base.relative_to(scratch).parts[1:], ("tree", "flow"))
        tree = base.parent
        committed = (REPO_ROOT / "rtl" / "trng_digital.v").read_text()
        planted = (tree / "rtl" / "trng_digital.v").read_text()
        self.assertNotEqual(planted, committed)
        self.assertIn(PLANTED.replacement, planted)
        self.assertNotIn(PLANTED.anchor, planted)
        for rel in fvr.CONTROL_TREE:
            self.assertEqual((tree / rel).read_bytes(), (REPO_ROOT / rel).read_bytes(), rel)
        self.assertTrue((base / ARTIFACTS / fvr.VECTORS).is_file())

    def test_the_bench_failing_cut_short_or_skipping_a_case_fails_the_run(self):
        short = envelope()
        short.update(tests=short["tests"][1:], test_count=12, passed_count=12)
        cases = {
            "a failed case": FakeKlt(envelope("fail", failed=(PLANTED.case,)), caught_control(), bench_exit=3),
            "no report": FakeKlt(None, caught_control(), bench_exit=1, stderr="missing tool: iverilog"),
            "a case missing": FakeKlt(short, caught_control()),
            "a case skipped": FakeKlt(envelope(skipped=(PLANTED.case,)), caught_control()),
            "counts disagree": FakeKlt({**envelope(), "passed_count": 1}, caught_control()),
        }
        for name, run in cases.items():
            with self.subTest(name=name):
                report = self.run_it(run)
                self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                self.assertFalse(report["checks"][0]["pass"], report["checks"][0])
                self.assertEqual(report["checks"][0]["name"], CHECKS[0])

    def test_bench_counts_must_be_the_tally_of_the_statuses_listed(self):
        """Counts that add up are not enough: thirteen listed passes summarized
        as twelve passed and one failed (or skipped) is not a passing run."""
        cases = len(smoke.DIGITAL_CASES)
        other = min(smoke.DIGITAL_CASES - {PLANTED.case})
        unknown = envelope()
        unknown["tests"][0]["status"] = "error"
        refused = {
            "a listed pass counted as a failure": (
                recounted(envelope(), passed_count=cases - 1, failed_count=1),
                "failed_count is 1 where the per-test list has 0",
            ),
            "a listed pass counted as a skip": (
                recounted(envelope(), passed_count=cases - 1, skipped_count=1),
                "skipped_count is 1 where the per-test list has 0",
            ),
            "a listed skip counted as a pass": (
                recounted(envelope(skipped=(other,)), passed_count=cases, skipped_count=0),
                f"passed_count is {cases} where the per-test list has {cases - 1}",
            ),
            "a test count that is not the list's length": (
                recounted(envelope(), test_count=cases + 1, skipped_count=1),
                f"test_count is {cases + 1} where the per-test list has {cases}",
            ),
            "a count that is not an integer": (
                recounted(envelope(), failed_count=None),
                "failed_count is None",
            ),
            "a case listed twice": (
                relisted(envelope(), {"name": other, "status": "passed"}),
                f"listed more than once: {other}",
            ),
            "a case the bench does not have": (
                relisted(envelope(), {"name": "test_not_in_the_bench", "status": "passed"}),
                "not cases of the bench: test_not_in_the_bench",
            ),
            "a status klt does not report": (unknown, "not a named test with a passed, failed or skipped status"),
            "no per-test list": ({**envelope(), "tests": None}, "not a per-test list"),
        }
        for name, (bench, complaint) in refused.items():
            with self.subTest(name=name):
                report = self.run_it(FakeKlt(bench, caught_control()))
                self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                self.assertFalse(report["checks"][0]["pass"], report["checks"][0])
                self.assertIn(complaint, report["checks"][0]["detail"])
                self.assertTrue(report["checks"][1]["pass"], report["checks"][1])

    def test_the_control_is_caught_only_at_its_own_assertion(self):
        other = min(smoke.DIGITAL_CASES - {PLANTED.case})
        cases = {
            "passes": FakeKlt(envelope(), envelope(), control_exit=0),
            "fails another case": FakeKlt(envelope(), envelope("fail", failed=(other,))),
            "fails two cases": FakeKlt(envelope(), envelope("fail", failed=(PLANTED.case, other))),
            "no detection record": FakeKlt(envelope(), caught_control(), detect=False),
            "another assertion": FakeKlt(envelope(), caught_control(), detected_check="another_check"),
            "no report": FakeKlt(envelope(), None, control_exit=1, stderr="RTL source not found"),
            "a case skipped": FakeKlt(envelope(), envelope("fail", failed=(PLANTED.case,), skipped=(other,))),
        }
        for name, run in cases.items():
            with self.subTest(name=name):
                report = self.run_it(run)
                self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                self.assertTrue(report["checks"][0]["pass"], report["checks"][0])
                self.assertFalse(report["checks"][1]["pass"], report["checks"][1])
                self.assertEqual(report["checks"][1]["name"], CHECKS[1])

    def test_the_control_s_case_must_be_listed_as_failed_under_counts_that_agree(self):
        """A guarded case that is ``skipped`` was not run, so a detection
        record beside it does not make the fault caught; neither does a count
        of one failure over a list that shows none."""
        cases = len(smoke.DIGITAL_CASES)
        other = min(smoke.DIGITAL_CASES - {PLANTED.case})
        skipped = envelope("fail", skipped=(PLANTED.case,))
        unknown = caught_control()
        next(test for test in unknown["tests"] if test["name"] == PLANTED.case)["status"] = "error"
        refused = {
            "its case skipped": (skipped, f"{PLANTED.case} (skipped)"),
            "its case skipped and counted as a failure": (
                recounted(skipped, failed_count=1, skipped_count=0),
                "failed_count is 1 where the per-test list has 0",
            ),
            "every case passed and one counted as a failure": (
                recounted(envelope("fail"), passed_count=cases - 1, failed_count=1),
                "failed_count is 1 where the per-test list has 0",
            ),
            "its failure counted as a pass": (
                recounted(caught_control(), passed_count=cases, failed_count=0),
                f"passed_count is {cases} where the per-test list has {cases - 1}",
            ),
            "its case listed twice": (
                {
                    **relisted(caught_control(), {"name": PLANTED.case, "status": "failed"}),
                    "failed_count": 2,
                },
                f"listed more than once: {PLANTED.case}",
            ),
            "another case listed twice": (
                relisted(caught_control(), {"name": other, "status": "passed"}),
                f"listed more than once: {other}",
            ),
            "its case under a status klt does not report": (
                unknown,
                "not a named test with a passed, failed or skipped status",
            ),
            "a pass verdict over its failure": ({**caught_control(), "status": "pass"}, "klt status 'pass'"),
        }
        for name, (control, complaint) in refused.items():
            with self.subTest(name=name):
                run = FakeKlt(envelope(), control)
                report = self.run_it(run)
                control_argv = run.calls[1][0]
                base_dir = Path(control_argv[control_argv.index("--base-dir") + 1])
                self.assertIn(PLANTED.check, (base_dir / ARTIFACTS / fvr.DETECTIONS).read_text())
                self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                self.assertTrue(report["checks"][0]["pass"], report["checks"][0])
                self.assertFalse(report["checks"][1]["pass"], report["checks"][1])
                self.assertIn("NOT caught", report["checks"][1]["detail"])
                self.assertIn(complaint, report["checks"][1]["detail"])

    def test_pythonpath_is_not_leaked_into_the_pinned_environment(self):
        run = FakeKlt(envelope(), caught_control())
        with mock.patch.dict(os.environ, {"PYTHONPATH": "/some/other/site-packages"}):
            self.run_it(run)
        for _, kwargs in run.calls:
            self.assertNotIn("PYTHONPATH", kwargs["env"])
            self.assertEqual(kwargs["env"].get("PATH"), os.environ.get("PATH"))

    def test_the_report_is_written_only_on_a_pass(self):
        target = self.root / fvr.REPORT
        passing = self.run_it(FakeKlt(envelope(), caught_control()), write_report=True)
        self.assertEqual(json.loads(target.read_text()), passing["bench"])
        target.write_text("previous good record\n")
        failing = FakeKlt(envelope("fail", failed=(PLANTED.case,)), caught_control(), bench_exit=3)
        self.run_it(failing, write_report=True)
        self.assertEqual(target.read_text(), "previous good record\n")
        self.run_it(FakeKlt(envelope(), envelope(), control_exit=0), write_report=True)
        self.assertEqual(target.read_text(), "previous good record\n")

    def test_a_report_its_own_statuses_contradict_leaves_the_prior_report(self):
        """Neither a bench whose counts are not the tally of its statuses nor
        a control whose guarded case was skipped may replace the cited
        record."""
        target = self.root / fvr.REPORT
        target.write_text("previous good record\n")
        miscounted = recounted(envelope(), passed_count=len(smoke.DIGITAL_CASES) - 1, failed_count=1)
        runs = {
            "bench counts contradict its statuses": (FakeKlt(miscounted, caught_control()), 0),
            "the control's case was skipped": (FakeKlt(envelope(), envelope("fail", skipped=(PLANTED.case,))), 1),
        }
        for name, (run, failing) in runs.items():
            with self.subTest(name=name):
                report = self.run_it(run, write_report=True)
                self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                self.assertEqual([check["pass"] for check in report["checks"]], [index != failing for index in (0, 1)])
                self.assertNotIn("report_written", report)
                self.assertEqual(target.read_text(), "previous good record\n")
                self.assertFalse(target.with_name(target.name + ".tmp").exists())

    def test_without_write_report_the_committed_report_is_untouched(self):
        target = self.root / fvr.REPORT
        self.run_it(FakeKlt(envelope(), caught_control()))
        self.assertFalse(target.exists())

    def test_the_text_report_names_the_failed_check(self):
        report = self.run_it(FakeKlt(None, caught_control(), bench_exit=1, stderr="missing tool: iverilog"))
        text = fvr.format_report(report)
        self.assertIn("FAIL", text)
        self.assertIn("functional_verification_bench", text)
        self.assertIn("missing tool: iverilog", text)
        self.assertNotIn(str(self.root), text)


class RequestTests(unittest.TestCase):
    """The committed request names what the runner stages, so a re-run from a
    fresh checkout needs nothing but this runner."""

    def setUp(self):
        self.request = json.loads((REPO_ROOT / fvr.REQUEST).read_text(encoding="utf-8"))
        self.words = len(dgm.bench_stream(dgm.BENCH_STREAM_SEED, fvr.CONFIG.n, fvr.CONFIG.c_rct, fvr.CONFIG.c_live))

    def test_plusargs_and_env_name_the_staged_files(self):
        self.assertEqual(
            self.request["testbench"]["plusargs"],
            [f"+samples={fvr.VECTORS}", f"+count={self.words}", f"+transfers={fvr.TRANSFER_LOG}"],
        )
        env = self.request["env"]
        self.assertEqual(env["TRNG_DIGITAL_COUNT"], str(self.words))
        self.assertEqual(env["TRNG_DIGITAL_TRANSFERS"], fvr.TRANSFER_LOG)
        self.assertEqual(env["TRNG_DIGITAL_DETECT"], fvr.DETECTIONS)
        self.assertEqual(env["TRNG_DIGITAL_C_LIVE"], ",".join(str(cutoff) for cutoff in fvr.CONFIG.c_live))

    def test_the_request_elaborates_the_smoke_bench_s_design_point(self):
        parameters = dict(fvr.CONFIG.parameters) | {"SAMPLE_WORDS": self.words}
        self.assertEqual(self.request["parameters"], parameters)
        self.assertEqual(self.request["hdl_toplevel"], smoke.DIGITAL.top)
        self.assertEqual(self.request["testbench"]["module"], smoke.DIGITAL.module)

    def test_the_control_tree_covers_every_file_the_request_compiles_or_imports(self):
        resolved = {
            (REPO_ROOT / "flow" / source).resolve().relative_to(REPO_ROOT.resolve()).as_posix()
            for source in self.request["sources"]
        }
        search_path = self.request["testbench"]["search_path"][0]
        bench_dir = (REPO_ROOT / "flow" / search_path).resolve().relative_to(REPO_ROOT.resolve())
        resolved.add((bench_dir / f"{self.request['testbench']['module']}.py").as_posix())
        self.assertTrue(resolved <= set(fvr.CONTROL_TREE) | {"rtl/trng_digital.v"}, resolved)


class CommittedReportTests(unittest.TestCase):
    """The envelope the manifest cites passes the check that admits a report
    for writing, in the shape the pinned ``klt`` actually emits."""

    def setUp(self):
        self.report = json.loads((REPO_ROOT / fvr.REPORT).read_text(encoding="utf-8"))

    def test_the_committed_report_lists_each_case_once_under_counts_that_agree(self):
        statuses, problems = fvr.listing(self.report)
        self.assertEqual(problems, [])
        self.assertEqual(statuses, dict.fromkeys(smoke.DIGITAL_CASES, "passed"))
        self.assertTrue(fvr.bench_check(0, self.report, "")["pass"])

    def test_the_committed_report_recounted_is_refused(self):
        cases = len(smoke.DIGITAL_CASES)
        check = fvr.bench_check(0, recounted(self.report, passed_count=cases - 1, failed_count=1), "")
        self.assertFalse(check["pass"], check)
        self.assertIn("failed_count is 1 where the per-test list has 0", check["detail"])


if __name__ == "__main__":
    unittest.main()

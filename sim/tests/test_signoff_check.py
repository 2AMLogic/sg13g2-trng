"""Unit tests for :mod:`harness.signoff_check`, the CI gate over ``klt signoff``.

Run from ``sim/``::

    python3 -m unittest discover -s tests -t .

Standard library only. ``klt`` itself is never run here: every case drives
a fake grader whose exit status and output the test writes, which is the
only way the exit-code contract can be pinned without the pinned install.
CI runs the real pinned CLI through this same code as its own steps.
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from harness import signoff_check

PIN = "git+https://github.com/2AMLogic/klayout-tools@" + "0" * 40
LADDER_ROW = {
    "tier": "T2",
    "id": None,
    "status": "unmet",
    "reason": "tier_not_supported",
}
REJECTION = "klt signoff: block manifest 'evidence' must be a JSON object, got list"


def t1_row(status: str, reason: str | None = None) -> dict:
    return {"tier": "T1", "status": status, "reason": reason}


def report(tier: str | None, t1_rows: list[dict], **overrides) -> dict:
    """A tier report in the pinned CLI's documented shape."""
    out = {
        "schema_version": 1,
        "block": "sg13g2-trng",
        "kind": "mixed-signal",
        "tier": tier,
        "t1_item_count": len(t1_rows),
        "t1_met_count": sum(row["status"] == "met" for row in t1_rows),
        "items": t1_rows + [LADDER_ROW],
    }
    out.update(overrides)
    return out


BELOW_T1 = report(
    None, [t1_row("unmet", "no_evidence"), t1_row("unmet", "no_evidence")]
)
AT_T1 = report("T1", [t1_row("met"), t1_row("met")])
ERROR_ENVELOPE = {
    "schema_version": 1,
    "error": {"command": "signoff", "message": "evidence must be a JSON object"},
}


def completed(
    returncode: int, stdout: object = "", stderr: str = ""
) -> subprocess.CompletedProcess:
    """A grader result; a ``stdout`` that is not a string is serialized as JSON."""
    return subprocess.CompletedProcess(
        [],
        returncode,
        stdout if isinstance(stdout, str) else json.dumps(stdout),
        stderr,
    )


class FakeRun:
    """Stands in for ``subprocess.run`` and records how it was called."""

    def __init__(self, result: subprocess.CompletedProcess | OSError):
        self.result = result
        self.argv: list[str] | None = None
        self.kwargs: dict = {}

    def __call__(self, argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        self.argv, self.kwargs = argv, kwargs
        if isinstance(self.result, OSError):
            raise self.result
        return self.result


class ReportProblemsTest(unittest.TestCase):
    def test_below_t1_report_with_exit_3_is_valid(self):
        self.assertEqual(signoff_check.report_problems(BELOW_T1, 3), [])

    def test_t1_report_with_exit_0_is_valid(self):
        self.assertEqual(signoff_check.report_problems(AT_T1, 0), [])

    def test_not_applicable_counts_as_satisfied(self):
        at_t1 = report("T1", [t1_row("met"), t1_row("not_applicable")])
        self.assertEqual(signoff_check.report_problems(at_t1, 0), [])

    def test_exit_3_with_a_t1_verdict_is_rejected(self):
        problems = signoff_check.report_problems(AT_T1, 3)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("exit 3", problems[0])

    def test_exit_0_with_a_null_tier_is_rejected(self):
        problems = signoff_check.report_problems(BELOW_T1, 0)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("exit 0", problems[0])

    def test_tier_disagreeing_with_its_rows_is_rejected(self):
        for broken in (
            report(None, [t1_row("met"), t1_row("met")]),
            report("T1", [t1_row("met"), t1_row("unmet", "stale_evidence")]),
            report("T1", [t1_row("met"), t1_row("met_by_composition")]),
            report(None, []),
        ):
            with self.subTest(tier=broken["tier"], rows=broken["items"][:-1]):
                self.assertTrue(signoff_check.report_problems(broken, 3))

    def test_t1_row_count_must_match_t1_item_count(self):
        problems = signoff_check.report_problems(
            report(None, [t1_row("unmet", "no_evidence")], t1_item_count=2), 3
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("t1_item_count", problems[0])

    def test_json_booleans_are_not_counts_or_versions(self):
        for field, value in (
            ("schema_version", True),
            ("t1_met_count", False),
            ("t1_item_count", True),
        ):
            with self.subTest(field=field):
                bad = report(None, [t1_row("unmet", "no_evidence")], **{field: value})
                if field == "t1_item_count":
                    bad[field] = True  # equals len(t1) == 1 numerically
                problems = signoff_check.report_problems(bad, 3)
                self.assertTrue(problems, field)

    def test_every_ladder_row_needs_a_valid_status(self):
        for status in ("missing", "bogus", None):
            with self.subTest(status=status):
                bad = report(None, [t1_row("unmet", "no_evidence")])
                row = dict(LADDER_ROW)
                if status == "missing":
                    del row["status"]
                else:
                    row["status"] = status
                bad["items"] = bad["items"][:-1] + [row]
                problems = signoff_check.report_problems(bad, 3)
                self.assertTrue(problems, status)

    def test_error_envelope_is_rejected_whatever_the_exit_status(self):
        for status in (0, 1, 3):
            with self.subTest(status=status):
                problems = signoff_check.report_problems(ERROR_ENVELOPE, status)
                self.assertEqual(len(problems), 1, problems)
                self.assertIn("evidence must be a JSON object", problems[0])

    def test_wrong_shape_is_rejected(self):
        for broken in (
            [],
            "text",
            None,
            {},
            {"schema_version": 1, "kind": "analog", "tier": None, "items": []},
        ):
            with self.subTest(broken=broken):
                self.assertTrue(signoff_check.report_problems(broken, 3))

    def test_wrong_version_or_kind_is_rejected(self):
        unmet = [t1_row("unmet", "no_evidence")]
        self.assertTrue(
            signoff_check.report_problems(report(None, unmet, schema_version=2), 3)
        )
        self.assertTrue(
            signoff_check.report_problems(report(None, unmet, kind="rf"), 3)
        )


class MalformedReportTest(unittest.TestCase):
    def test_missing_or_invalid_verdict_fields_are_rejected(self):
        def without(mutate):
            out = json.loads(json.dumps(BELOW_T1))
            mutate(out)
            return out

        cases = {
            "row tier removed": without(lambda r: r["items"][0].pop("tier")),
            "row status removed": without(lambda r: r["items"][0].pop("status")),
            "unknown row status": without(
                lambda r: r["items"][0].update(status="bogus")
            ),
            "met count inflated": without(lambda r: r.update(t1_met_count=2)),
            "met count removed": without(lambda r: r.pop("t1_met_count")),
            "tier key removed": without(lambda r: r.pop("tier")),
        }
        for name, broken in cases.items():
            with self.subTest(name):
                self.assertTrue(signoff_check.report_problems(broken, 3))


class CheckTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.toolchain = self.write(
            "layout/toolchain.json", json.dumps({"klt_install": PIN})
        )
        self.manifest = self.write(
            "signoff/block-manifest.json",
            json.dumps(
                {"block": "sg13g2-trng", "kind": "mixed-signal", "evidence": {}}
            ),
        )

    def write(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_valid_below_t1_render_passes(self):
        run = FakeRun(completed(3, BELOW_T1))
        self.assertEqual(
            signoff_check.check(self.manifest, self.toolchain, run=run), []
        )
        self.assertEqual(
            run.argv,
            [
                "uvx",
                "--from",
                PIN,
                "klt",
                "signoff",
                "--manifest",
                str(self.manifest),
                "--format",
                "json",
            ],
        )

    def test_valid_t1_render_passes(self):
        run = FakeRun(completed(0, AT_T1))
        self.assertEqual(
            signoff_check.check(self.manifest, self.toolchain, run=run), []
        )

    def test_grader_runs_from_the_repository_root(self):
        run = FakeRun(completed(3, BELOW_T1))
        signoff_check.check(self.manifest, self.toolchain, run=run)
        self.assertEqual(run.kwargs.get("cwd"), signoff_check.REPO_ROOT)

    def test_rejected_manifest_is_a_problem_naming_the_exit_status(self):
        run = FakeRun(completed(1, stderr=REJECTION))
        problems = signoff_check.check(self.manifest, self.toolchain, run=run)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("exit 1", problems[0])
        self.assertIn("must be a JSON object", problems[0])

    def test_usage_error_is_a_problem(self):
        run = FakeRun(completed(2, stderr="klt signoff: usage error"))
        self.assertEqual(
            len(signoff_check.check(self.manifest, self.toolchain, run=run)), 1
        )

    def test_render_exit_without_a_report_is_a_problem(self):
        for status, stdout in (
            (3, ""),
            (0, "not json"),
            (3, ERROR_ENVELOPE),
            (3, [1, 2]),
            (0, {}),
        ):
            with self.subTest(status=status, stdout=stdout):
                run = FakeRun(completed(status, stdout))
                self.assertTrue(
                    signoff_check.check(self.manifest, self.toolchain, run=run)
                )

    def test_render_exit_disagreeing_with_the_tier_is_a_problem(self):
        for status, body in ((3, AT_T1), (0, BELOW_T1)):
            with self.subTest(status=status, tier=body["tier"]):
                run = FakeRun(completed(status, body))
                self.assertTrue(
                    signoff_check.check(self.manifest, self.toolchain, run=run)
                )

    def test_unreadable_pin_is_a_problem_and_nothing_is_run(self):
        unreadable = (
            "{}",
            '{"klt_install": ""}',
            '{"klt_install": "   "}',
            json.dumps({"klt_install": [PIN]}),
            f'{{"klt_install": "{PIN}", "klt_install": "other"}}',
            "{",
        )
        for text in unreadable:
            with self.subTest(toolchain=text):
                run = FakeRun(completed(3, BELOW_T1))
                problems = signoff_check.check(
                    self.manifest, self.write("pin.json", text), run=run
                )
                self.assertEqual(len(problems), 1, problems)
                self.assertIn("klt_install", problems[0])
                self.assertIsNone(run.argv)
        run = FakeRun(completed(3, BELOW_T1))
        problems = signoff_check.check(
            self.manifest, self.root / "missing.json", run=run
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("klt_install", problems[0])
        self.assertIsNone(run.argv)

    def test_missing_grader_is_a_problem(self):
        problems = signoff_check.check(
            self.manifest,
            self.toolchain,
            run=FakeRun(OSError("No such file or directory")),
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("uvx", problems[0])

    def test_expect_rejected_passes_only_on_exit_1_with_no_report(self):
        run = FakeRun(completed(1, stderr=REJECTION))
        self.assertEqual(
            signoff_check.check(
                self.manifest, self.toolchain, expect_rejected=True, run=run
            ),
            [],
        )
        for result in (
            completed(3, BELOW_T1),
            completed(1, BELOW_T1),
            completed(2),
            completed(0, AT_T1),
        ):
            with self.subTest(result=result):
                self.assertTrue(
                    signoff_check.check(
                        self.manifest,
                        self.toolchain,
                        expect_rejected=True,
                        run=FakeRun(result),
                    )
                )


    def test_nonstandard_json_numbers_in_a_report_are_rejected(self):
        body = json.dumps(BELOW_T1).replace('"t1_met_count": 0', '"t1_met_count": NaN')
        self.assertIn("NaN", body)
        problems = signoff_check.check(
            self.manifest, self.toolchain, run=FakeRun(completed(3, body))
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("NaN", problems[0])

    def test_unrelated_exit_1_does_not_satisfy_the_control(self):
        for stderr in (
            "klt signoff: manifest file not found: /nope.json",
            "klt signoff: block manifest is not valid JSON",
            "",
        ):
            with self.subTest(stderr=stderr):
                problems = signoff_check.check(
                    self.manifest,
                    self.toolchain,
                    expect_rejected=True,
                    run=FakeRun(completed(1, stderr=stderr)),
                )
                self.assertEqual(len(problems), 1, problems)

    def test_wrong_field_or_root_array_does_not_satisfy_the_control(self):
        for stderr in (
            "klt signoff: block manifest must be a JSON object, got list",
            "klt signoff: block manifest 'disclosed_evidence' must be a JSON object, got list",
            "klt signoff: manifest file not found: /tmp/array-evidence.json (JSON object)",
        ):
            with self.subTest(stderr=stderr):
                problems = signoff_check.check(
                    self.manifest,
                    self.toolchain,
                    expect_rejected=True,
                    run=FakeRun(completed(1, stderr=stderr)),
                )
                self.assertEqual(len(problems), 1, problems)

    def test_enveloped_evidence_diagnostic_satisfies_the_control(self):
        envelope = json.dumps({"error": {"message": REJECTION}})
        self.assertEqual(
            signoff_check.check(
                self.manifest,
                self.toolchain,
                expect_rejected=True,
                run=FakeRun(completed(1, stderr=envelope)),
            ),
            [],
        )


class CliTest(unittest.TestCase):
    def run_cli(
        self, argv: list[str], result: subprocess.CompletedProcess
    ) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = signoff_check.main(argv, run=FakeRun(result))
        return status, out.getvalue(), err.getvalue()

    def test_valid_render_exits_0_and_summarizes_the_verdict(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        toolchain = Path(tmp.name) / "toolchain.json"
        toolchain.write_text(json.dumps({"klt_install": PIN}))
        argv = [
            "--toolchain",
            str(toolchain),
            "--manifest",
            str(Path(tmp.name) / "block-manifest.json"),
        ]
        status, out, err = self.run_cli(argv, completed(3, BELOW_T1))
        self.assertEqual((status, err), (0, ""), err)
        self.assertIn("exit 3", out)
        self.assertIn("0/2", out)

    def test_relative_manifest_is_resolved_before_the_grader_changes_directory(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        toolchain = Path(tmp.name) / "toolchain.json"
        toolchain.write_text(json.dumps({"klt_install": PIN}))
        run = FakeRun(completed(3, BELOW_T1))
        with contextlib.redirect_stdout(io.StringIO()):
            status = signoff_check.main(
                ["--toolchain", str(toolchain), "--manifest", "rel/m.json"], run=run
            )
        self.assertEqual(status, 0)
        passed = Path(run.argv[run.argv.index("--manifest") + 1])
        self.assertTrue(passed.is_absolute(), passed)

    def test_problem_exits_1_and_goes_to_stderr(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        toolchain = Path(tmp.name) / "toolchain.json"
        toolchain.write_text(json.dumps({"klt_install": PIN}))
        argv = [
            "--toolchain",
            str(toolchain),
            "--manifest",
            str(Path(tmp.name) / "block-manifest.json"),
        ]
        status, _, err = self.run_cli(argv, completed(1, stderr=REJECTION))
        self.assertEqual(status, 1)
        self.assertIn("exit 1", err)


if __name__ == "__main__":
    unittest.main()

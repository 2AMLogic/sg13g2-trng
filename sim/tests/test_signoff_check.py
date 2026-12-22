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
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from harness import signoff_check

PIN = "git+https://github.com/2AMLogic/klayout-tools@" + "0" * 40
LADDER_ROWS = [
    {"tier": tier, "id": None, "status": "unmet", "reason": "tier_not_supported"}
    for tier in ("T2", "T3", "T4")
]
LADDER_ROW = LADDER_ROWS[0]
REJECTION = "klt signoff: block manifest 'evidence' must be a JSON object, got list"


def t1_row(
    status: str,
    reason: str | None = None,
    id: int | None = None,
    partition: str | None = None,
) -> dict:
    return {
        "tier": "T1",
        "id": id,
        "partition": partition,
        "status": status,
        "reason": reason,
    }


def report(tier: str | None, t1_rows: list[dict], **overrides) -> dict:
    """A tier report in the pinned CLI's documented shape.

    A row without an ``id`` is numbered in order and put in the analog
    partition; ``unmet_reason_counts`` is derived from the rows the way the
    grader derives it, and ``t1_not_applicable_count`` is present only when
    some row is ``not_applicable``.
    """
    t1_rows = [
        {**row, "id": row["id"] or n, "partition": row["partition"] or "analog"}
        for n, row in enumerate(t1_rows, start=1)
    ]
    out = {
        "schema_version": 1,
        "block": "sg13g2-trng",
        "kind": "mixed-signal",
        "tier": tier,
        "t1_item_count": len(t1_rows),
        "t1_met_count": sum(row["status"] == "met" for row in t1_rows),
        "items": t1_rows + [dict(row) for row in LADDER_ROWS],
    }
    not_applicable = sum(row["status"] == "not_applicable" for row in t1_rows)
    if not_applicable:
        out["t1_not_applicable_count"] = not_applicable
    reasons = signoff_check.unmet_reason_counts(t1_rows)
    if reasons:
        out["unmet_reason_counts"] = reasons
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
        at_t1 = report(
            "T1", [t1_row("met"), t1_row("not_applicable", None, 6, "digital")]
        )
        self.assertEqual(signoff_check.report_problems(at_t1, 0), [])

    def test_digital_block_item_6_not_applicable_is_valid(self):
        at_t1 = report("T1", [t1_row("not_applicable", None, 6)], kind="digital")
        at_t1["items"][0]["partition"] = None
        self.assertEqual(signoff_check.report_problems(at_t1, 0), [])

    def test_not_applicable_is_refused_outside_digital_item_6(self):
        for name, row in {
            "analog item 6": t1_row("not_applicable", None, 6, "analog"),
            "digital item 5": t1_row("not_applicable", None, 5, "digital"),
            "no id": t1_row("not_applicable", None, None, "digital"),
        }.items():
            with self.subTest(name):
                bad = report("T1", [row])
                bad["items"][0].update(id=row["id"], partition=row["partition"])
                self.assertTrue(signoff_check.report_problems(bad, 0), name)

    def test_all_rows_not_applicable_does_not_reach_t1(self):
        rows = [t1_row("not_applicable", None, n, "analog") for n in range(1, 23)]
        bad = report("T1", rows)
        problems = signoff_check.report_problems(bad, 0)
        self.assertTrue(problems)
        self.assertIn("not_applicable", " ".join(problems))

    def test_not_applicable_count_must_match_the_rows(self):
        good = report(
            "T1", [t1_row("met"), t1_row("not_applicable", None, 6, "digital")]
        )
        for value in (0, 2, True, "1"):
            with self.subTest(value=value):
                good["t1_not_applicable_count"] = value
                self.assertTrue(signoff_check.report_problems(good, 0))
        del good["t1_not_applicable_count"]
        self.assertTrue(signoff_check.report_problems(good, 0))

    def test_met_by_composition_is_only_for_items_3_and_4_and_never_t1(self):
        composed = report(
            None,
            [t1_row("met_by_composition", None, 3), t1_row("met", None, 1)],
            t1_composed_count=1,
        )
        composed["items"][0]["reason"] = "composed_from_sub_blocks_only"
        self.assertEqual(signoff_check.report_problems(composed, 3), [])
        bad_item = report(None, [t1_row("met_by_composition", None, 5)])
        self.assertTrue(signoff_check.report_problems(bad_item, 3))
        claimed_t1 = report("T1", [t1_row("met_by_composition", None, 4)])
        self.assertTrue(signoff_check.report_problems(claimed_t1, 0))

    def test_ladder_rows_must_be_the_three_unsupported_rungs(self):
        base = report(None, [t1_row("unmet", "no_evidence")])
        t1_only = base["items"][:1]
        renamed = [dict(row) for row in LADDER_ROWS]
        renamed[0]["tier"] = "T5"
        as_met = [dict(row) for row in LADDER_ROWS]
        as_met[1].update(status="met", reason=None)
        wrong_reason = [dict(row) for row in LADDER_ROWS]
        wrong_reason[2]["reason"] = "no_evidence"
        with_id = [dict(row) for row in LADDER_ROWS]
        with_id[0]["id"] = 1
        for name, ladder in {
            "removed": [],
            "only T2": LADDER_ROWS[:1],
            "duplicated": LADDER_ROWS + LADDER_ROWS[:1],
            "T2 renamed T5": renamed,
            "a rung met": as_met,
            "wrong reason": wrong_reason,
            "id set": with_id,
        }.items():
            with self.subTest(name):
                bad = dict(base, items=t1_only + ladder)
                self.assertTrue(signoff_check.report_problems(bad, 3), name)
        for status in ("T2", "T3", "T4"):
            with self.subTest(met=status):
                bad = report(None, [t1_row("unmet", "no_evidence")])
                for row in bad["items"]:
                    if row["tier"] == status:
                        row.update(status="met", reason=None)
                self.assertTrue(signoff_check.report_problems(bad, 3))

    def test_reason_counts_must_match_the_unmet_rows(self):
        rows = [t1_row("unmet", "no_evidence"), t1_row("unmet", "stale_evidence")]
        for name, value in {
            "inflated": {"no_evidence": 999, "stale_evidence": 1},
            "missing reason": {"no_evidence": 2},
            "extra reason": {"no_evidence": 1, "stale_evidence": 1, "bogus": 1},
            "non-integer": {"no_evidence": "1", "stale_evidence": True},
            "empty list": [],
            "nonempty list": ["no_evidence"],
            "null": None,
            "empty map": {},
        }.items():
            with self.subTest(name):
                bad = report(None, rows, unmet_reason_counts=value)
                self.assertTrue(signoff_check.report_problems(bad, 3), name)
        absent = report(None, rows)
        del absent["unmet_reason_counts"]
        self.assertTrue(signoff_check.report_problems(absent, 3))
        met_only = report("T1", [t1_row("met")], unmet_reason_counts={"no_evidence": 1})
        self.assertTrue(signoff_check.report_problems(met_only, 0))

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


BOUNDARY = {"analog": "the rings", "digital": "from the synchronizers on"}


def declared_report(boundary=BOUNDARY, *, rows_carry=True, **overrides) -> dict:
    """A report rendered from a manifest that declares ``boundary``.

    ``klt signoff --manifest`` echoes the declaration at the top level and on
    every T1 row of a declared partition -- one analog and one digital row
    here; ``None`` omits the top-level echo.
    """
    out = report(
        None,
        [
            t1_row("unmet", "no_evidence", partition="analog"),
            t1_row("unmet", "no_evidence", partition="digital"),
        ],
    )
    if boundary is not None:
        out["partition_boundary"] = dict(boundary)
    if rows_carry:
        for row in out["items"]:
            if row["tier"] == "T1" and row["partition"] in BOUNDARY:
                row["partition_boundary"] = BOUNDARY[row["partition"]]
    out.update(overrides)
    return out


def credited_report() -> dict:
    """A declared-boundary report whose digital row is credited: item 5
    ``met`` at ``items[1]``, beside an unmet analog row."""
    out = report(
        None,
        [
            t1_row("unmet", "no_evidence", partition="analog"),
            t1_row("met", id=5, partition="digital"),
        ],
        partition_boundary=dict(BOUNDARY),
    )
    for row in out["items"][:2]:
        row["partition_boundary"] = BOUNDARY[row["partition"]]
    return out


# Ways a grader could stop saying which partition the credited row covers.
UNLABELLED = {
    "partition and boundary dropped": lambda row: (
        row.pop("partition"),
        row.pop("partition_boundary"),
    ),
    "partition dropped, boundary kept": lambda row: row.pop("partition"),
    "partition null": lambda row: row.update(partition=None),
    "a partition the block does not have": lambda row: row.update(partition="mixed"),
    "a partition that is not a name": lambda row: row.update(partition=["digital"]),
}


class PartitionBoundaryTest(unittest.TestCase):
    """The report must carry the boundary the manifest declares, where the
    grader documents echoing it."""

    def test_undeclared_manifest_is_not_checked(self):
        manifest = {"block": "b", "kind": "mixed-signal", "evidence": {}}
        for rendered in (BELOW_T1, declared_report()):
            with self.subTest(rendered=bool(rendered.get("partition_boundary"))):
                self.assertEqual(
                    signoff_check.boundary_problems(manifest, rendered), []
                )

    def test_declared_boundary_must_be_echoed_at_the_top_level(self):
        problems = signoff_check.boundary_problems(
            {"partition_boundary": BOUNDARY}, declared_report(boundary=None)
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("partition_boundary", problems[0])

    def test_an_altered_declaration_is_not_a_rendering_of_the_manifest(self):
        altered = declared_report()
        altered["partition_boundary"]["digital"] = "something else"
        problems = signoff_check.boundary_problems(
            {"partition_boundary": BOUNDARY}, altered
        )
        self.assertEqual(len(problems), 1, problems)

    def test_every_t1_row_of_a_declared_partition_carries_its_side(self):
        problems = signoff_check.boundary_problems(
            {"partition_boundary": BOUNDARY}, declared_report(rows_carry=False)
        )
        self.assertEqual(len(problems), 2, problems)
        for problem in problems:
            self.assertIn("items[", problem)
        altered = declared_report()
        altered["items"][1]["partition_boundary"] = BOUNDARY["analog"]
        problems = signoff_check.boundary_problems(
            {"partition_boundary": BOUNDARY}, altered
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("digital", problems[0])

    def test_a_well_formed_rendering_has_no_boundary_problem(self):
        for rendered in (declared_report(), credited_report()):
            with self.subTest(met=rendered["t1_met_count"]):
                self.assertEqual(
                    signoff_check.boundary_problems(
                        {"partition_boundary": BOUNDARY}, rendered
                    ),
                    [],
                )

    def test_a_t1_row_that_names_no_valid_partition_is_a_problem(self):
        """A credited row the grader stops labelling is refused, not skipped:
        with its partition gone, nothing says which silicon it covers."""
        for name, unlabel in UNLABELLED.items():
            with self.subTest(name=name):
                rendered = credited_report()
                unlabel(rendered["items"][1])
                # The report is still well formed on its own counts and tier.
                self.assertEqual(signoff_check.report_problems(rendered, 3), [])
                problems = signoff_check.boundary_problems(
                    {"partition_boundary": BOUNDARY}, rendered
                )
                self.assertEqual(len(problems), 1, problems)
                self.assertIn("items[1] (5) partition ", problems[0])
                self.assertIn("is not one of analog, digital", problems[0])

    def test_a_ladder_row_needs_no_partition(self):
        rendered = credited_report()
        self.assertTrue(
            all("partition" not in row for row in rendered["items"][2:]),
            rendered["items"][2:],
        )
        rendered["items"].append("not a row")
        self.assertEqual(
            signoff_check.boundary_problems(
                {"partition_boundary": BOUNDARY}, rendered
            ),
            [],
        )

    def test_a_row_of_an_undeclared_partition_carries_no_boundary(self):
        """The grader accepts a declaration of one side only; a row of the
        other side then carries nothing, and must still name its partition."""
        analog_only = {"analog": BOUNDARY["analog"]}
        manifest = {"partition_boundary": analog_only}
        rendered = declared_report(boundary=analog_only)
        del rendered["items"][1]["partition_boundary"]
        self.assertEqual(signoff_check.boundary_problems(manifest, rendered), [])
        invented = declared_report(boundary=analog_only)
        problems = signoff_check.boundary_problems(manifest, invented)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("items[1]", problems[0])
        self.assertIn("declares none for that partition", problems[0])
        del rendered["items"][1]["partition"]
        problems = signoff_check.boundary_problems(manifest, rendered)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("is not one of analog, digital", problems[0])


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

    def test_render_that_drops_the_declared_boundary_is_a_problem(self):
        self.write(
            "signoff/block-manifest.json",
            json.dumps(
                {
                    "block": "sg13g2-trng",
                    "kind": "mixed-signal",
                    "partition_boundary": BOUNDARY,
                    "evidence": {},
                }
            ),
        )
        run = FakeRun(completed(3, BELOW_T1))
        problems = signoff_check.check(self.manifest, self.toolchain, run=run)
        self.assertEqual(len(problems), 3, problems)
        for problem in problems:
            self.assertIn("partition_boundary", problem)

    def test_render_that_echoes_the_declared_boundary_passes(self):
        self.write(
            "signoff/block-manifest.json",
            json.dumps(
                {
                    "block": "sg13g2-trng",
                    "kind": "mixed-signal",
                    "partition_boundary": BOUNDARY,
                    "evidence": {},
                }
            ),
        )
        run = FakeRun(completed(3, declared_report()))
        self.assertEqual(
            signoff_check.check(self.manifest, self.toolchain, run=run), []
        )

    def test_render_with_a_credited_row_that_lost_its_partition_is_a_problem(self):
        self.write(
            "signoff/block-manifest.json",
            json.dumps(
                {
                    "block": "sg13g2-trng",
                    "kind": "mixed-signal",
                    "partition_boundary": BOUNDARY,
                    "evidence": {},
                }
            ),
        )
        run = FakeRun(completed(3, credited_report()))
        self.assertEqual(
            signoff_check.check(self.manifest, self.toolchain, run=run), []
        )
        for name, unlabel in UNLABELLED.items():
            with self.subTest(name=name):
                rendered = credited_report()
                unlabel(rendered["items"][1])
                run = FakeRun(completed(3, rendered))
                problems = signoff_check.check(self.manifest, self.toolchain, run=run)
                self.assertEqual(len(problems), 1, problems)
                self.assertIn("items[1] (5) partition ", problems[0])

    def test_render_of_a_manifest_the_gate_cannot_read_back_is_a_problem(self):
        self.manifest.unlink()
        run = FakeRun(completed(3, BELOW_T1))
        problems = signoff_check.check(self.manifest, self.toolchain, run=run)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("cannot read", problems[0])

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
        manifest = Path(tmp.name) / "block-manifest.json"
        manifest.write_text(json.dumps({"kind": "mixed-signal", "evidence": {}}))
        argv = ["--toolchain", str(toolchain), "--manifest", str(manifest)]
        status, out, err = self.run_cli(argv, completed(3, BELOW_T1))
        self.assertEqual((status, err), (0, ""), err)
        self.assertIn("exit 3", out)
        self.assertIn("0/2", out)

    def test_verdict_names_the_rendered_partition_boundary(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        toolchain = Path(tmp.name) / "toolchain.json"
        toolchain.write_text(json.dumps({"klt_install": PIN}))
        manifest = Path(tmp.name) / "block-manifest.json"
        manifest.write_text(
            json.dumps(
                {"kind": "mixed-signal", "partition_boundary": BOUNDARY, "evidence": {}}
            )
        )
        argv = ["--toolchain", str(toolchain), "--manifest", str(manifest)]
        status, out, err = self.run_cli(argv, completed(3, declared_report()))
        self.assertEqual((status, err), (0, ""), err)
        self.assertIn("partition boundary: analog, digital", out)

    def test_relative_manifest_is_resolved_before_the_grader_changes_directory(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        toolchain = Path(tmp.name) / "toolchain.json"
        toolchain.write_text(json.dumps({"klt_install": PIN}))
        (Path(tmp.name) / "rel").mkdir()
        (Path(tmp.name) / "rel" / "m.json").write_text(
            json.dumps({"kind": "mixed-signal", "evidence": {}})
        )
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        run = FakeRun(completed(3, BELOW_T1))
        with contextlib.redirect_stdout(io.StringIO()):
            status = signoff_check.main(
                ["--toolchain", str(toolchain), "--manifest", "rel/m.json"], run=run
            )
        self.assertEqual(status, 0)
        passed = Path(run.argv[run.argv.index("--manifest") + 1])
        self.assertTrue(passed.is_absolute(), passed)
        self.assertEqual(passed, Path(tmp.name) / "rel" / "m.json")

    def test_problem_exits_1_and_goes_to_stderr(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        toolchain = Path(tmp.name) / "toolchain.json"
        toolchain.write_text(json.dumps({"klt_install": PIN}))
        manifest = Path(tmp.name) / "block-manifest.json"
        manifest.write_text(json.dumps({"kind": "mixed-signal", "evidence": {}}))
        argv = ["--toolchain", str(toolchain), "--manifest", str(manifest)]
        status, _, err = self.run_cli(argv, completed(1, stderr=REJECTION))
        self.assertEqual(status, 1)
        self.assertIn("exit 1", err)


if __name__ == "__main__":
    unittest.main()

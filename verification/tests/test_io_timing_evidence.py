#!/usr/bin/env python3
"""The committed input/output timing record under ``flow/par/io/`` (issue #128).

Judges the committed reports with ``flow/par/io_timing.py --check`` (no
``klt``, OpenROAD or PDK) and pins each refusal against a mutated copy.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location("par_io_timing", ROOT / "flow/par/io_timing.py")
io_timing = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(io_timing)


class CommittedRecordTests(unittest.TestCase):
    def test_committed_record_is_clean(self) -> None:
        self.assertEqual(io_timing.record_problems(ROOT), [])


class NegativeControlTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        shutil.copytree(ROOT / io_timing.IO, self.root / io_timing.IO, ignore=shutil.ignore_patterns(".klt"))
        for rel in (io_timing.DEF, io_timing.SPEF, io_timing.NETLIST, "layout/toolchain.json"):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / rel, self.root / rel)

    def assertRefused(self, needle: str) -> None:
        problems = io_timing.record_problems(self.root)
        self.assertTrue(any(needle in p for p in problems), problems)

    def edit(self, name: str, change) -> None:
        """Mutate one committed file and re-bind its hash, so that the refusal
        comes from the check and not from the hash."""
        path = self.root / io_timing.IO / name
        data = json.loads(path.read_text())
        change(data)
        path.write_text(json.dumps(data))
        summary = self.root / io_timing.SUMMARY
        record = json.loads(summary.read_text())
        if name != summary.name:
            record["sha256"][name] = io_timing.sha256(path)
            summary.write_text(json.dumps(record))

    def test_the_copy_is_clean(self) -> None:
        self.assertEqual(io_timing.record_problems(self.root), [])

    def test_changed_layout_is_stale(self) -> None:
        with (self.root / io_timing.SPEF).open("a") as handle:
            handle.write("\n")
        self.assertRefused("not timed on the committed SPEF")

    def test_port_missing_from_the_coverage_is_rejected(self) -> None:
        with (self.root / io_timing.NETLIST).open("a") as handle:
            handle.write(" input extra_pin;\n")
        self.assertRefused("coverage: netlist ports differ")

    def test_dropped_constraint_is_rejected(self) -> None:
        self.edit("request-budget.json", lambda d: d["constraints"]["input_delays"].pop("enable"))
        self.assertRefused("budget: request differs")

    def test_untimed_port_is_rejected(self) -> None:
        def cut(report: dict) -> None:
            report["corners"][0]["port_paths"]["fault"]["setup"].update(status="no_paths", slack_ns=None)

        self.edit("budget.json", cut)
        self.assertRefused("fault has no setup path")

    def test_incomplete_annotation_is_rejected(self) -> None:
        self.edit("internal.json", lambda d: d["corners"][2]["spef_annotation"].update(annotation_complete=False))
        self.assertRefused("SPEF annotation incomplete")

    def test_overstated_window_is_rejected(self) -> None:
        self.edit("summary.json", lambda d: d["host_register_window"].update(earliest_change_ns=0.0))
        self.assertRefused("edge-inside: request differs")

    def test_window_that_bounds_nothing_is_rejected(self) -> None:
        def quiet(report: dict) -> None:
            for corner in report["corners"]:
                corner["hold_violation_count"] = 0

        self.edit("edge-outside.json", quiet)
        self.assertRefused("no hold violation past the earliest bound")


if __name__ == "__main__":
    unittest.main()

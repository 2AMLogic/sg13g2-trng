#!/usr/bin/env python3
"""The committed switching-activity power record under ``flow/par/power/`` (issue #132).

Judges the committed record with ``flow/par/power_activity.py --check`` (no
``klt``, OpenROAD, Icarus or PDK) and pins each refusal against a mutated copy.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location("par_power_activity", ROOT / "flow/par/power_activity.py")
power_activity = importlib.util.module_from_spec(_spec)
sys.modules["par_power_activity"] = power_activity  # the dataclasses need their module registered
_spec.loader.exec_module(power_activity)


class CommittedRecordTests(unittest.TestCase):
    def test_committed_record_is_clean(self) -> None:
        self.assertEqual(power_activity.record_problems(ROOT), [])


class NegativeControlTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.power = self.root / power_activity.POWER
        shutil.copytree(ROOT / power_activity.POWER, self.power, ignore=shutil.ignore_patterns(".klt"))
        for rel in power_activity.INPUTS:
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / rel, self.root / rel)

    def assertRefused(self, needle: str) -> None:
        problems = power_activity.record_problems(self.root)
        self.assertTrue(any(needle in p for p in problems), problems)

    def edit(self, name: str, change) -> None:
        """Mutate one committed file and re-bind its hash, so that the refusal
        comes from the check and not from the hash."""
        path = self.power / name
        data = json.loads(path.read_text())
        change(data)
        path.write_text(json.dumps(data))
        if name != power_activity.SUMMARY:
            summary = json.loads((self.power / power_activity.SUMMARY).read_text())
            summary["sha256"][name] = power_activity.sha256(path)
            (self.power / power_activity.SUMMARY).write_text(json.dumps(summary))

    def test_the_copy_is_clean(self) -> None:
        self.assertEqual(power_activity.record_problems(self.root), [])

    def test_changed_route_is_stale(self) -> None:
        with (self.root / power_activity.SPEF).open("a") as handle:
            handle.write("\n")
        self.assertRefused("changed since the run")

    def test_changed_bench_is_stale(self) -> None:
        with (self.root / power_activity.BENCH).open("a") as handle:
            handle.write("\n")
        self.assertRefused("changed since the run")

    def test_a_changed_toggle_count_does_not_reach_the_engine(self) -> None:
        # The activity file is rebound, so the hash agrees; the request the
        # engine answered no longer follows from it, and neither do the outputs.
        def bump(activity: dict) -> None:
            activity["nets"]["raw_s"][0] += 2  # the SPEF net the engine switches
            activity["nets"]["raw_bit"][0] += 2  # the port bit reported below

        self.edit("activity-nominal.json", bump)
        self.assertRefused("sta-nominal: request differs from the activity files")
        self.assertRefused("summary: outputs does not follow from the reports")
        self.assertRefused("summary: hand_switching does not follow from the reports")

    def test_a_window_the_reports_do_not_show_is_refused(self) -> None:
        self.edit("summary.json", lambda d: d["window"].update(start_edge=1024))
        self.assertRefused("summary: window does not follow from the reports")

    def rebuild_summary(self) -> None:
        """Recompute the summary's derived blocks from the mutated files."""
        summary = json.loads((self.power / power_activity.SUMMARY).read_text())
        reports = {name: json.loads((self.power / f"sta-{name}.json").read_text()) for name in power_activity.STA_RUNS}
        activity = {run: json.loads((self.power / f"activity-{run}.json").read_text()) for run in ("nominal", "quiescent")}
        liberty = {(cell, pin): v[0] for cell, pins in summary["liberty"]["pins"].items() for pin, v in pins.items()}
        netlist = power_activity.parse_netlist((self.root / power_activity.NETLIST).read_text(), liberty)
        caps = power_activity.spef_nets((self.root / power_activity.SPEF).read_text())
        eligible = [n for n in caps if n not in power_activity.POWER_NETS]
        summary.update(power_activity.summarize_from_record(summary, reports, activity["nominal"], activity["quiescent"], netlist, eligible, caps))
        (self.power / power_activity.SUMMARY).write_text(json.dumps(summary))

    def test_a_window_not_at_the_first_word_is_refused_even_with_a_rebuilt_summary(self) -> None:
        # Every file the window touches moves one edge later; only the model
        # knows the first word lands on edge 1204.
        period = power_activity.PERIOD_NS

        def shift(data: dict) -> None:
            data["window"].update(start_edge=data["window"]["start_edge"] + 1, start_ns=data["window"]["start_ns"] + period, end_ns=data["window"]["end_ns"] + period)

        for name in ("activity-nominal.json", "activity-quiescent.json"):
            self.edit(name, shift)
        self.edit("request-sim-quiescent.json", lambda d: d["testbench"]["plusargs"].__setitem__(-1, "+window_start=1205"))
        self.rebuild_summary()
        self.assertEqual(power_activity.record_problems(self.root)[:1], ["window: not opened at the model's first accepted word, or the words differ from the model's"])

    def test_a_short_window_is_refused(self) -> None:
        def shorten(summary: dict) -> None:
            summary["window"]["cycles"] = 1023

        self.edit(power_activity.SUMMARY, shorten)
        self.assertRefused("summary: window does not follow from the reports")

    def test_a_withdrawn_consumer_is_refused(self) -> None:
        self.edit("activity-nominal.json", lambda d: d["handshake"].update(ready_low_edges=1))
        self.assertRefused("summary: window does not follow from the reports")

    def test_a_control_that_did_not_move_is_refused(self) -> None:
        def flatten(summary: dict) -> None:
            summary["controls"]["quiescent"].update(observed="not lower")

        self.edit(power_activity.SUMMARY, flatten)
        self.assertRefused("summary: controls does not follow from the reports")

    def test_the_engines_pin_overrides_must_be_the_request(self) -> None:
        def drop(report: dict) -> None:
            report["corners"][0]["power_basis"]["pin_overrides"]["pins"].pop()
            report["corners"][0]["power_basis"]["pin_overrides"]["count"] -= 1

        self.edit("sta-nominal.json", drop)
        self.assertRefused("sta-nominal: the engine's pin overrides differ from the request")

    def test_a_switching_figure_the_hand_sum_did_not_see_is_refused(self) -> None:
        def stray(summary: dict) -> None:
            summary["power"]["nominal"]["switching_mw"] *= 2

        self.edit(power_activity.SUMMARY, stray)
        self.assertRefused("summary: controls does not follow from the reports")
        self.assertRefused("summary: hand_switching does not follow from the reports")

    def test_a_default_activity_nominal_run_is_refused(self) -> None:
        shutil.copyfile(self.power / "sta-default.json", self.power / "sta-nominal.json")
        summary = json.loads((self.power / power_activity.SUMMARY).read_text())
        summary["sha256"]["sta-nominal.json"] = power_activity.sha256(self.power / "sta-nominal.json")
        (self.power / power_activity.SUMMARY).write_text(json.dumps(summary))
        self.assertRefused("sta-nominal: power basis")
        self.assertRefused("sta-nominal: the engine's pin overrides differ from the request")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""The committed input/output timing record under ``flow/par/io/`` (issue #128).

Judges the committed reports with ``flow/par/io_timing.py --check`` (no
``klt``, OpenROAD or PDK) and pins each refusal against a mutated copy.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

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
        self.io = self.root / io_timing.IO
        shutil.copytree(ROOT / io_timing.IO, self.io, ignore=shutil.ignore_patterns(".klt"))
        for rel in (io_timing.DEF, io_timing.SPEF, io_timing.NETLIST, "layout/toolchain.json"):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / rel, self.root / rel)

    def assertRefused(self, needle: str) -> None:
        problems = io_timing.record_problems(self.root)
        self.assertTrue(any(needle in p for p in problems), problems)

    def edit(self, name: str, change) -> None:
        """Mutate one committed file and re-bind its hash, so that the refusal
        comes from the check and not from the hash."""
        path = self.io / name
        data = json.loads(path.read_text())
        change(data)
        path.write_text(json.dumps(data))
        summary = self.io / io_timing.SUMMARY
        record = json.loads(summary.read_text())
        if name != summary.name:
            record["sha256"][name] = io_timing.sha256(path)
            summary.write_text(json.dumps(record))

    def rebuild_summary(self) -> None:
        summary = json.loads((self.io / io_timing.SUMMARY).read_text())
        reports = {
            name: json.loads((self.io / f"{name}.json").read_text())
            for name in io_timing.all_requests(summary["host_register_window"])
        }
        io_timing.write_summary(reports, self.io)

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

    def test_reported_clock_period_must_match_request(self) -> None:
        self.edit("budget.json", lambda d: d["clock_targets"]["clocks"][0].update(period_ns=100.0))
        self.assertRefused("budget: reported clock target/period differs")

    def test_reported_clock_target_must_match_even_for_partial_probe(self) -> None:
        self.edit("probe-in.json", lambda d: d["clock_targets"]["clocks"][0].update(port="enable"))
        self.assertRefused("probe-in: reported clock target/period differs")

    def test_budget_endpoints_must_be_constrained(self) -> None:
        internal = json.loads((self.io / "internal.json").read_text())
        self.edit("budget.json", lambda d: d["corners"][0].update(
            constraint_completeness=internal["corners"][0]["constraint_completeness"],
        ))
        self.rebuild_summary()
        self.assertRefused("budget typ_1p20V_25C: endpoint constraint coverage incomplete")

    def test_control_checks_endpoint_count_even_if_status_is_complete(self) -> None:
        self.edit("control.json", lambda d: d["corners"][0]["constraint_completeness"][
            "unconstrained_endpoints"
        ].update(count=1))
        self.assertRefused("control fast_1p32V_m40C: endpoint constraint coverage incomplete")

    def test_control_registers_must_be_clocked(self) -> None:
        self.edit("control.json", lambda d: d["corners"][0]["constraint_completeness"][
            "unclocked_registers"
        ].update(count=1))
        self.assertRefused("control fast_1p32V_m40C: register clock coverage incomplete")

    def test_missing_feedthrough_fails_even_with_rebuilt_summary(self) -> None:
        shutil.copyfile(self.io / "thru-data_ready.json", self.io / "thru-enable.json")
        self.rebuild_summary()
        self.assertRefused("setup feed-through enable -> data_valid disagrees with probe")
        self.assertRefused("hold feed-through enable -> raw_valid disagrees with probe")

    def test_feedthrough_from_the_wrong_input_is_rejected(self) -> None:
        swapped = json.loads((self.io / "thru-clear_fault.json").read_text())
        self.edit("thru-enable.json", lambda d: d.update(swapped))
        self.assertRefused("thru-enable: unexpected input clear_fault -> data_valid")

    def test_feedthrough_delay_must_agree_with_budget_slack(self) -> None:
        def alter(report: dict) -> None:
            output = report["corners"][0]["port_paths"]["data_valid"]
            output["setup"]["slack_ns"] += 0.1

        self.edit("thru-clear_fault.json", alter)
        self.rebuild_summary()
        self.assertRefused("setup feed-through clear_fault -> data_valid disagrees with probe")

    def test_overstated_window_is_rejected(self) -> None:
        self.edit("summary.json", lambda d: d["host_register_window"].update(earliest_change_ns=0.0))
        self.assertRefused("edge-inside: request differs")

    def test_window_that_bounds_nothing_is_rejected(self) -> None:
        def quiet(report: dict) -> None:
            for corner in report["corners"]:
                corner["hold_violation_count"] = 0

        self.edit("edge-outside.json", quiet)
        self.assertRefused("no hold violation past the earliest bound")

    def snapshot(self) -> dict[str, bytes]:
        return {path.name: path.read_bytes() for path in self.io.glob("*.json")}

    def fixture_sta(self, args, *, cwd, **kwargs) -> subprocess.CompletedProcess:
        self.assertEqual(args[4], "sta")
        request_path = cwd / args[5]
        self.assertNotEqual(request_path.parent, self.io)
        request = json.loads(request_path.read_text())
        self.assertEqual((request_path.parent / request["def"]).resolve(), self.root / io_timing.DEF)
        self.assertEqual((request_path.parent / request["spef"]).resolve(), self.root / io_timing.SPEF)
        fixture = ROOT / io_timing.IO / request_path.name.removeprefix("request-")
        return subprocess.CompletedProcess(args, 0, stdout=fixture.read_text())

    def run_with_sta(self, sta) -> None:
        with (
            mock.patch.dict(os.environ, {"PDK_ROOT": str(self.root / "test-pdk")}),
            mock.patch.object(io_timing.subprocess, "run", side_effect=sta),
            redirect_stderr(io.StringIO()),
        ):
            io_timing.run(self.root)

    def test_failed_sta_keeps_last_record_and_unrelated_json(self) -> None:
        (self.io / "unrelated.json").write_text("{}\n")
        before = self.snapshot()
        with self.assertRaisesRegex(SystemExit, "klt sta exited 3"):
            self.run_with_sta(lambda args, **kw: subprocess.CompletedProcess(args, 3, stdout=""))
        self.assertEqual(self.snapshot(), before)

    def test_failed_validation_keeps_last_record(self) -> None:
        before = self.snapshot()

        def wrong_clock(args, **kwargs) -> subprocess.CompletedProcess:
            result = self.fixture_sta(args, **kwargs)
            if Path(args[5]).name == "request-budget.json":
                report = json.loads(result.stdout)
                report["clock_targets"]["clocks"][0]["period_ns"] = 100.0
                result.stdout = json.dumps(report)
            return result

        with self.assertRaisesRegex(SystemExit, "budget: reported clock target/period differs"):
            self.run_with_sta(wrong_clock)
        self.assertEqual(self.snapshot(), before)

    def test_successful_run_publishes_only_generated_files(self) -> None:
        unrelated = self.io / "unrelated.json"
        unrelated.write_text("{}\n")
        (self.io / "budget.json").write_text("{}\n")
        self.run_with_sta(self.fixture_sta)
        self.assertEqual(io_timing.record_problems(self.root), [])
        self.assertEqual(unrelated.read_text(), "{}\n")
        summary = json.loads((self.io / io_timing.SUMMARY).read_text())
        self.assertNotIn(unrelated.name, summary["sha256"])

    def test_publication_error_restores_previous_files(self) -> None:
        self.edit("budget.json", lambda d: d.update(still_the_previous_report=True))
        before = self.snapshot()
        replace = Path.replace

        def fail_on_control(source: Path, target: Path) -> Path:
            if source.name == "control.json" and source.parent.name.startswith(".io-"):
                raise OSError("test publication failure")
            return replace(source, target)

        with mock.patch.object(Path, "replace", fail_on_control):
            with self.assertRaisesRegex(OSError, "test publication failure"):
                self.run_with_sta(self.fixture_sta)
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()

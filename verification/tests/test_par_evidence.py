#!/usr/bin/env python3
"""The committed place-and-route record under ``flow/par/`` (issue #80).

Runs ``flow/par/check_record.py`` over the committed files (no ``klt``,
OpenROAD or PDK) and pins each refusal against a mutated copy of the tree.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location("par_check_record", ROOT / "flow/par/check_record.py")
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


class CommittedRecordTests(unittest.TestCase):
    def test_committed_record_is_clean(self) -> None:
        self.assertEqual(check.record_problems(ROOT), [])


class NegativeControlTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        files = json.loads((ROOT / "flow/par/record.json").read_text())["sha256"]
        others = (
            "flow/par/record.json",
            "flow/synthesize-report.json",
            "layout/toolchain.json",
            "sim/toolchain.json",
            check.RTL_TOP,
        )
        for rel in (*files, *others):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / rel, self.root / rel)

    def assertRefused(self, needle: str) -> None:
        problems = check.record_problems(self.root)
        self.assertTrue(any(needle in p for p in problems), problems)

    def edit(self, rel: str, change) -> None:
        data = json.loads((self.root / rel).read_text())
        change(data)
        (self.root / rel).write_text(json.dumps(data))
        # Re-bind, so the refusal comes from the gate and not from the hash.
        check.write_record(self.root)

    def test_the_copy_is_clean(self) -> None:
        self.assertEqual(check.record_problems(self.root), [])

    def test_changed_netlist_is_stale(self) -> None:
        with (self.root / check.NETLIST).open("a") as handle:
            handle.write("// edited\n")
        self.assertRefused(f"{check.NETLIST} has changed since the run")

    def test_changed_netlist_is_stale_even_if_rebound(self) -> None:
        with (self.root / check.NETLIST).open("a") as handle:
            handle.write("// edited\n")
        check.write_record(self.root)
        self.assertRefused("par: provenance.input.content_hash")

    def test_changed_layout_is_stale_even_if_rebound(self) -> None:
        with (self.root / check.GDS).open("ab") as handle:
            handle.write(b"\0\0")
        check.write_record(self.root)
        for report in ("extract", "erc", "drc"):
            self.assertRefused(f"{report}: provenance.input.content_hash")

    def test_route_without_power_block_is_rejected(self) -> None:
        # The real response of the request with no power block, offered as the record.
        shutil.copyfile(self.root / "flow/par/control-nopower.json", self.root / "flow/par/par.json")
        check.write_record(self.root)
        self.assertRefused("par: power.pdn")

    def test_nopower_request_differs_only_by_the_power_block(self) -> None:
        with_power = json.loads((ROOT / "flow/par/request-par.json").read_text())
        without = json.loads((ROOT / "flow/par/request-par-nopower.json").read_text())
        del with_power["power"], with_power["outputs"], without["outputs"]
        self.assertEqual(with_power, without)

    def test_lvs_power_mismatch_is_rejected_when_signals_match(self) -> None:
        self.edit("flow/par/lvs.json", lambda d: d["power_connectivity"].update(status="mismatch"))
        self.assertRefused("lvs: power_connectivity.status")

    def test_unchecked_tie_is_rejected(self) -> None:
        self.edit(
            "flow/par/erc.json",
            lambda d: d["erc_coverage"]["checked"].remove('erc.missing_tie:["psub_vss"]'),
        )
        self.assertRefused("psub_vss")

    def test_split_supply_is_rejected(self) -> None:
        self.edit("flow/par/erc.json", lambda d: d["nets"][0].update(matched_islands=2))
        self.assertRefused("matched_islands")

    def test_missing_corner_is_rejected(self) -> None:
        self.edit("flow/par/sta.json", lambda d: d["corners"].pop())
        self.assertRefused("sta: corners")


if __name__ == "__main__":
    unittest.main()

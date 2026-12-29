"""The committed native-deck DRC records under ``flow/par/drc-native/`` (issue #131).

Tool-free: no ``klt``, KLayout or PDK.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location("drc_native", ROOT / "flow/par/drc_native.py")
drc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(drc)


class CommittedRecordTests(unittest.TestCase):
    def test_committed_records_are_consistent(self) -> None:
        self.assertEqual(drc.record_problems(ROOT), [])

    def test_stale_partial_or_unreconciled_record_is_refused(self) -> None:
        mutations = {
            "record is for another GDS": lambda r: r["input"].update(sha256="0" * 64),
            "run failed or partial": lambda r: r.update(completed=False),
            "marker counts do not reconcile": lambda r: r.update(violation_count=1),
            "control did not pass": lambda r: r["control"].update(passed=False),
        }
        for expected, mutate in mutations.items():
            with self.subTest(expected), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                shutil.copytree(ROOT / "flow/par/drc-native", root / "flow/par/drc-native")
                (root / drc.GDS).parent.mkdir(parents=True)
                shutil.copy(ROOT / drc.GDS, root / drc.GDS)
                path = root / "flow/par/drc-native/main.json"
                record = json.loads(path.read_text())
                mutate(record)
                path.write_text(json.dumps(record))
                self.assertIn(f"main: {expected}", drc.record_problems(root))


class ClassificationTests(unittest.TestCase):
    def test_statuses(self) -> None:
        table = drc.classify(
            rules={"M1.a", "M1.b", "MIM.c", "Seal.l", "X.a"},
            declared={"M1.a", "M1.b", "MIM.c", "Y.a"},
            executed={"m1.a", "m1.b", "mim.c", "seal.l", "x.a"},
            counts={"M1.b": 2},
            layers={"mim_drw": 0, "edgeseal_drw": 0, "edgeseal_bound": 0},
        )
        self.assertEqual(
            {rule: entry["status"] for rule, entry in table.items()},
            {
                "M1.a": "zero_markers",
                "M1.b": "markers",
                "MIM.c": "inapplicable",
                "Seal.l": "inapplicable",
                "X.a": "no_execution_evidence",
                "Y.a": "no_execution_evidence",
            },
        )

    def test_marker_location_cell_and_attribution(self) -> None:
        item = "<item><category>'M1.b'</category><cell>{}</cell><values><value>{}</value></values></item>"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.lyrdb"
            path.write_text(
                "<report-database><items>"
                + item.format("sg13g2_inv_1", "edge-pair: (1,0;1,1)|(1.1,1;1.1,0)")
                + item.format("trng_digital", "polygon: (-1,2;3,4.5)")
                + "</items></report-database>"
            )
            first, second = drc.markers(path)
        self.assertEqual(first["bbox_um"], [1.0, 0.0, 1.1, 1.0])
        self.assertEqual(first["attribution"], "standard_cell_library")
        self.assertEqual(second["bbox_um"], [-1.0, 2.0, 3.0, 4.5])
        self.assertEqual(second["attribution"], "unresolved")


if __name__ == "__main__":
    unittest.main()

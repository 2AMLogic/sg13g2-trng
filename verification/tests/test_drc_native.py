"""The committed native-deck DRC records under ``flow/par/drc-native/`` (issue #131).

Tool-free: no ``klt``, KLayout or PDK.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location("drc_native", ROOT / "flow/par/drc_native.py")
drc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(drc)


class CommittedRecordTests(unittest.TestCase):
    def test_committed_records_are_consistent(self) -> None:
        self.assertEqual(drc.record_problems(ROOT), [])

    def test_stale_partial_or_unreconciled_record_is_refused(self) -> None:
        cases = [
            ("record is for another GDS", lambda r: r["input"].update(sha256="0" * 64)),
            ("run failed or partial", lambda r: r.update(completed=False)),
            ("marker counts do not reconcile", lambda r: r.update(violation_count=1)),
            ("control did not pass", lambda r: r["control"].update(passed=False)),
            ("deck hashes differ from the pin", lambda r: r.update(
                loaded_files_sha256={r["deck_file"]: r["loaded_files_sha256"][r["deck_file"]]}
            )),
            ("summary differs from rules", lambda r: r["summary"].update(inapplicable=0)),
            ("attribution differs from markers", lambda r: r["attribution"].update(fill=1)),
            ("control did not pass", lambda r: r["control"]["fault"].update(target_markers=0, target_bboxes_um=[])),
            ("control did not pass", lambda r: r["control"]["fault"].update(target_bboxes_um=[[50, 50, 51, 51]])),
            ("control did not pass", lambda r: r["control"]["clean"].update(rule_executed=False)),
            ("marker counts do not reconcile", lambda r: r["rules"]["M1.b"].update(markers=3)),
            ("marker counts do not reconcile", lambda r: r["rules"]["M1.b"].update(status="markers")),
        ]
        for expected, mutate in cases:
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


class AttemptTests(unittest.TestCase):
    def setUp(self) -> None:
        stderr = patch("sys.stderr")
        stderr.start()
        self.addCleanup(stderr.stop)

    def test_failed_attempt_replaces_both_successes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.object(drc, "pdk_problems", return_value=[]):
            out = Path(tmp) / "records"
            argv = ["--out", str(out), "--pdk-dir", tmp]
            for stage in ("launch", "draw fault"):
                with self.subTest(stage):
                    shutil.copytree(drc.OUT, out, dirs_exist_ok=True)
                    if stage == "launch":
                        result = drc.main([*argv, "--klt", str(out / "missing")])
                    else:
                        baseline = {"log": "", "problems": []}
                        with patch.object(drc, "run_deck", return_value=baseline):
                            result = drc.main([*argv, "--klt", "/bin/false"])
                    self.assertEqual(result, 1)
                    for deck in ("main", "maximal"):
                        record = json.loads((out / f"{deck}.json").read_text())
                        self.assertFalse(record["completed"])
                        self.assertIn("routed layout" if stage == "launch" else stage, record["problems"][0])

    def test_invalid_databases_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.lyrdb"
            for xml in ("<report-database>", "<report-database/>", "<other><items/></other>"):
                with self.subTest(xml):
                    path.write_text(xml)
                    with self.assertRaises((drc.ET.ParseError, ValueError)):
                        drc.markers(path)

    def test_zero_count_requires_a_readable_database_and_uses_pin(self) -> None:
        commands = []
        pin = drc.load_pin()

        def simulate(command, **kwargs):
            commands.append(command)
            scratch = Path(command[command.index("--keep-deck-artifacts") + 1])
            (scratch / "deck-stdout.log").write_text("completed in 1 seconds")
            path = command[command.index("--deck-file") + 1]
            deck = next(d for d in pin["decks"].values() if path.endswith(d["file"]))
            report = {
                "violation_count": 0,
                "provenance": {
                    "input": {"content_hash": "sha256:" + drc.sha256(Path(command[-1]))},
                    "deck": {"content_hash": "sha256:" + pin["pdk"]["files"][deck["file"]]},
                    "klayout_version": pin["klayout_version"],
                },
            }
            return subprocess.CompletedProcess(command, 0, json.dumps(report), "")

        with tempfile.TemporaryDirectory() as tmp, patch.object(drc, "pdk_problems", return_value=[]):
            with patch.object(subprocess, "run", side_effect=simulate):
                self.assertEqual(drc.main(["--out", tmp, "--pdk-dir", tmp]), 1)
            install = json.loads((ROOT / "layout/toolchain.json").read_text())["klt_install"]
            self.assertEqual(commands[0][:4], ["uvx", "--from", install, "klt"])
            for deck in ("main", "maximal"):
                record = json.loads((Path(tmp) / f"{deck}.json").read_text())
                self.assertFalse(record["completed"])
                self.assertIn("report.lyrdb", record["problems"][0])


class ClassificationTests(unittest.TestCase):
    def test_generated_buried_layer_on_routed_gds(self) -> None:
        for deck, rule in (("main", "NBL.b"), ("maximal", "NBL.a")):
            record = json.loads((drc.OUT / f"{deck}.json").read_text())
            self.assertEqual(record["input"]["sha256"], drc.sha256(ROOT / drc.GDS))
            self.assertEqual(record["rules"][rule]["status"], "zero_markers")
            self.assertIsNone(drc.inapplicable_layers(rule, {"nbulay_drw": 0, "nwell_drw": 1}))
            self.assertTrue(drc.inapplicable_layers(rule, {"nbulay_drw": 0, "nwell_drw": 0}))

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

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
from types import SimpleNamespace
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
            ("control did not pass", lambda r: r["control"]["fault"].update(shapes=r["control"]["clean"]["shapes"])),
            ("control did not pass", lambda r: r["control"]["fault"].update(
                gds_sha256=r["control"]["clean"]["gds_sha256"]
            )),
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

    def test_changed_fixture_recipe_invalidates_old_control(self) -> None:
        control = drc.CONTROLS["main"]
        fault = [control["fault"][0], ((8, 0), (1.12, 0, 2.12, 1))]
        with patch.dict(drc.CONTROLS, main=control | {"fault": fault}):
            self.assertIn("main: control did not pass", drc.record_problems(ROOT))

    def test_check_uses_selected_output_and_repository_pin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch("sys.stdout"):
            out = Path(tmp)
            argv = ["--check", "--out", str(out)]
            for name in drc.DECKS:
                shutil.copy(drc.OUT / f"{name}.json", out)
            self.assertEqual(drc.main(argv), 0)
            path = out / "maximal.json"
            record = json.loads(path.read_text())
            record["logged_rule_counts"] = {"LU.a": 1}
            path.write_text(json.dumps(record))
            self.assertIn("maximal: logged rule counts differ from markers", drc.record_problems(ROOT, out=out))
            path.write_text(json.dumps({"completed": False, "problems": ["routed layout: failed"]}))
            self.assertEqual(drc.main(argv), 1)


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

    def test_both_decks_check_one_snapshot_and_refuse_changed_source(self) -> None:
        for replace_source in (False, True):
            with self.subTest(replace_source=replace_source):
                self.assert_snapshot_result(replace_source)

    def assert_snapshot_result(self, replace_source: bool) -> None:
        controls = {name: json.loads((drc.OUT / f"{name}.json").read_text())["control"] for name in drc.DECKS}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / drc.RECORDS).mkdir(parents=True)
            shutil.copy(drc.OUT / "pin.json", root / drc.RECORDS)
            source = root / drc.GDS
            source.parent.mkdir(parents=True)
            source.write_bytes(b"original routed GDS")
            digest = drc.sha256(source)
            out = root / "results"
            inputs = []

            def run_deck(args, pin, name, layout, layout_hash):
                inputs.append((layout, layout_hash, drc.sha256(layout)))
                return {"report": {"violation_count": 0}, "log": "info: nwell_drw has 1 polygons",
                        "logged_rules": {"NBL.a": 0} if name == "maximal" else {"NBL.b": None},
                        "markers": [], "problems": [], "exit_code": 0}

            def run_control(args, pin, name):
                self.assertEqual(drc.record_problems(root, out=out), [f"{out}: native DRC attempt is in progress"])
                for pending in drc.DECKS:
                    self.assertFalse(json.loads((out / f"{pending}.json").read_text())["completed"])
                if replace_source and name == "main":
                    replacement = source.with_suffix(".new")
                    replacement.write_bytes(b"replacement GDS")
                    replacement.replace(source)
                return controls[name]

            with (
                patch.object(drc, "ROOT", root),
                patch.object(drc, "pdk_problems", return_value=[]),
                patch.object(drc, "run_deck", side_effect=run_deck),
                patch.object(drc, "run_control", side_effect=run_control),
                patch("sys.stdout"),
            ):
                self.assertEqual(drc.main(["--out", str(out), "--pdk-dir", tmp, "--klt", "klt"]), int(replace_source))
            self.assertEqual(len(inputs), 2)
            self.assertEqual(inputs[0], inputs[1])
            snapshot, reported_hash, actual_hash = inputs[0]
            self.assertNotEqual(snapshot, source)
            self.assertEqual((reported_hash, actual_hash), (digest, digest))
            for name in drc.DECKS:
                record = json.loads((out / f"{name}.json").read_text())
                self.assertEqual(record["completed"], not replace_source)
                if replace_source:
                    self.assertIn("source GDS changed during DRC", record["problems"][0])
                else:
                    self.assertEqual(record["input"]["sha256"], digest)

    def test_decks_read_a_verified_copy_of_the_pdk(self) -> None:
        pin = drc.load_pin()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "pdk"
            files = {}
            for deck in pin["decks"].values():
                path = source / deck["file"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(deck["file"])
                files[deck["file"]] = drc.sha256(path)
            rule_data = "libs.tech/klayout/tech/drc/rule_decks/sg13g2_tech_default.json"
            (source / rule_data).write_text("original")
            files[rule_data] = drc.sha256(source / rule_data)
            fake = pin | {"pdk": pin["pdk"] | {"files": files}}
            gds = root / drc.GDS
            gds.parent.mkdir(parents=True)
            gds.write_bytes(b"GDS")
            seen = []

            def collect_decks(args, pin, snapshot, input_hash):
                (source / rule_data).write_text("changed after verification")
                seen.append((args.pdk_dir, drc.sha256(args.pdk_dir / rule_data)))
                return {}

            staging = root / "staging"
            staging.mkdir()
            args = SimpleNamespace(klt=["klt"], pdk_dir=source)
            with patch.object(drc, "ROOT", root), patch.object(drc, "collect_decks", side_effect=collect_decks):
                self.assertEqual(drc.collect_records(args, fake, staging), {})
                self.assertNotEqual(seen[0][0], source)
                self.assertEqual(seen[0][1], files[rule_data])
                # A source that already differs from the pin is refused.
                refused = root / "refused"
                refused.mkdir()
                records = drc.collect_records(args, fake, refused)
            self.assertEqual(len(seen), 1)
            for record in records.values():
                self.assertIn(f"PDK file differs from the pin: {rule_data}", record["problems"][0])

    def test_maximal_report_reconciles_repeated_log_entries(self) -> None:
        pin = drc.load_pin()
        deck = pin["decks"]["maximal"]
        layout = ROOT / drc.GDS
        digest = drc.sha256(layout)
        marker = "<item><category>'LU.a'</category><cell>trng_digital</cell></item>"

        def simulate(command, **kwargs):
            scratch = Path(command[command.index("--keep-deck-artifacts") + 1])
            (scratch / "deck-stdout.log").write_text(
                "Rule LU.a: 1 error(s)\nRule LU.a: 1 error(s)\nRule LU.a: 0 error(s)\ncompleted in 1 seconds\n"
            )
            (scratch / "report.lyrdb").write_text(
                f"<report-database><items>{marker * item_count}</items></report-database>"
            )
            report = {
                "violation_count": item_count,
                "provenance": {
                    "input": {"content_hash": "sha256:" + digest},
                    "deck": {"content_hash": "sha256:" + pin["pdk"]["files"][deck["file"]]},
                    "klayout_version": pin["klayout_version"],
                },
            }
            return subprocess.CompletedProcess(command, 0, json.dumps(report), "")

        args = SimpleNamespace(klt=["klt"], pdk_dir=Path("/fake-pdk"))
        with patch.object(subprocess, "run", side_effect=simulate):
            for item_count in (0, 1, 2):
                with self.subTest(item_count=item_count):
                    run = drc.run_deck(args, pin, "maximal", layout, digest)
                    self.assertEqual(run["logged_rules"], {"LU.a": 2})
                    if item_count == 2:
                        self.assertEqual(run["problems"], [])
                    else:
                        self.assertEqual(run["problems"], [
                            f"LU.a: deck log counts 2, report database has {item_count} items"
                        ])


class ClassificationTests(unittest.TestCase):
    def test_generated_buried_layer_on_routed_gds(self) -> None:
        for deck, rule in (("main", "NBL.b"), ("maximal", "NBL.a")):
            record = json.loads((drc.OUT / f"{deck}.json").read_text())
            self.assertEqual(record["input"]["sha256"], drc.sha256(ROOT / drc.GDS))
            self.assertEqual(record["rules"][rule]["status"], "zero_markers")
            self.assertIsNone(drc.inapplicable_layers(rule, {"nbulay_drw": 0, "nwell_drw": 1}))
            self.assertTrue(drc.inapplicable_layers(rule, {"nbulay_drw": 0, "nwell_drw": 0}))

    def test_rules_reading_other_geometry_are_not_excluded(self) -> None:
        # Each can report a marker while the layers once cited for it are empty.
        layers = dict.fromkeys(
            ["polyres_drw", "res_drw", "edgeseal_drw", "edgeseal_bound", "trans_drw",
             "passiv_drw", "dfpad_drw", "gatpoly_filler", "recog_diode", "nbulay_drw"], 0
        )
        for rule in ("Rppd.a", "Rhi.a", "Seal.e", "npnG2.b", "Pad.m", "GFil.i", "Sdiod.a", "nmosi.d"):
            with self.subTest(rule):
                self.assertIsNone(drc.inapplicable_layers(rule, layers))
        for deck in drc.DECKS:
            rules = json.loads((drc.OUT / f"{deck}.json").read_text())["rules"]
            for name, row in rules.items():
                if row["status"] == "inapplicable":
                    layers = dict.fromkeys(row["empty_layers"], 0)
                    self.assertEqual(drc.inapplicable_layers(name, layers), row["empty_layers"], name)

    def test_statuses(self) -> None:
        table = drc.classify(
            rules={"M1.a", "M1.b", "MIM.c", "Sal.a", "X.a"},
            declared={"M1.a", "M1.b", "MIM.c", "Y.a"},
            executed={"m1.a", "m1.b", "mim.c", "sal.a", "x.a"},
            counts={"M1.b": 2},
            layers={"mim_drw": 0, "salblock_drw": 0},
        )
        self.assertEqual(
            {rule: entry["status"] for rule, entry in table.items()},
            {
                "M1.a": "zero_markers",
                "M1.b": "markers",
                "MIM.c": "inapplicable",
                "Sal.a": "inapplicable",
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

#!/usr/bin/env python3
"""Run the IHP PDK's own main and maximal DRC decks on the routed digital block.

    python3 flow/par/drc_native.py --pdk-dir <IHP-Open-PDK>/ihp-sg13g2
    python3 flow/par/drc_native.py --check        # no tools; CI runs this

This is supplemental to the curated-deck result in ``par/drc.json``. The pin
(``drc-native/pin.json``), the fail-closed provenance checks and the
fault/twin control design are reused from 2AMLogic/sg13g2-io-ring
``layout/run_native_drc.py`` at 9bae00d4c35913a830b4d331e20c3a365b30772c.
Block-specific adaptations: two decks only (no antenna, no density); top cell
``trng_digital``; each rule is classified from the deck's own log and report
categories instead of from that repo's table of I/O-ring rules; markers are
attributed by cell; controls are drawn under the block's top-cell name.

One record per deck is written to ``drc-native/<deck>.json``. ``completed``
is false, with ``problems``, when a run failed or was partial; the command
then exits 1. Markers are not a failure of the command: they are the result.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "flow/par/drc-native"
GDS = "flow/par/route/trng_digital.gds"
TOP = "trng_digital"
SCHEMA = "sg13g2-trng/native-drc/1"

# A fault and its twin per deck. ``expect_um`` is where the marker must be.
CONTROLS = {
    "main": {
        "rule": "M1.b",
        "planted_fault": "two Metal1 squares 0.10 um apart (minimum space 0.18 um); twin 0.50 um",
        "expect_um": [1.0, 0.0, 1.1, 1.0],
        "fault": [((8, 0), (0, 0, 1, 1)), ((8, 0), (1.1, 0, 2.1, 1))],
        "clean": [((8, 0), (0, 0, 1, 1)), ((8, 0), (1.5, 0, 2.5, 1))],
    },
    # The latch-up fixture of the sibling's controls.json.
    "maximal": {
        "rule": "LU.a",
        "planted_fault": "p+ Activ in an NWell with no n+ tie; twin adds a tie with contact and Metal1",
        "expect_um": [15, 5, 25, 15],
        "fault": [((31, 0), (0, 0, 60, 20)), ((14, 0), (14.8, 4.8, 25.2, 15.2)), ((1, 0), (15, 5, 25, 15))],
        "clean": [
            ((31, 0), (0, 0, 60, 20)),
            ((14, 0), (14.8, 4.8, 25.2, 15.2)),
            ((1, 0), (15, 5, 25, 15)),
            ((1, 0), (30, 5, 40, 15)),
            ((6, 0), (34.92, 9.92, 35.08, 10.08)),
            ((8, 0), (29.5, 4.5, 40.5, 15.5)),
        ],
    },
}

_METALS = [f"metal{n}" for n in range(1, 6)] + ["topmetal1", "topmetal2"]
# Rule-name pattern -> layers (main-deck log names) the rule family constrains.
# A rule is "inapplicable" when every one is empty in the block. Coarse on
# purpose: a family not listed stays "zero_markers", which is not proof that
# the block draws the geometry the rule reads.
FAMILIES = [
    (r"MIM\.", ["mim_drw"]),
    (r"PWB\.", ["pwell_block"]),
    (r"NBL\.", ["nbulay_drw"]),
    (r"NBLB\.", ["nbulay_block"]),
    (r"TGO\.", ["thickgateox_drw"]),
    (r"AFil\.", ["activ_filler"]),
    (r"GFil\.", ["gatpoly_filler"]),
    *[(rf"M{n}Fil\.", [f"metal{n}_filler"]) for n in range(1, 6)],
    (r"TM1Fil\.", ["topmetal1_filler"]),
    (r"TM2Fil\.", ["topmetal2_filler"]),
    (r"Pas\.", ["passiv_drw"]),
    (r"Pad\.", ["passiv_drw", "dfpad_drw"]),
    (r"(?i:padb)\.", ["passiv_sbump", "dfpad_sbump"]),
    (r"(?i:padc)\.", ["passiv_pillar", "dfpad_pillar"]),
    (r"(?i:seal)\.", ["edgeseal_drw", "edgeseal_bound"]),
    (r"LBE\.", ["lbe_drw"]),
    (r"Sal\.", ["salblock_drw"]),
    (r"(Rsil|Rppd|Rhi)\.", ["polyres_drw", "res_drw"]),
    (r"Sdiod\.", ["recog_diode"]),
    (r"EXTB\.", ["extblock_drw"]),
    (r"nSDB\.", ["nsd_block"]),
    (r"(npn13G2|npnG2)", ["trans_drw"]),
    (r"nmosi\.", ["nbulay_drw"]),
    (r".*\.(dig|digibnd)$", ["digibnd_drw"]),
    (r".*\.SRAM$", ["sram_drw"]),
    (r"Slt\.(a|b|e|e1|f|g|h\d)(\.|_|$)", [f"{m}_slit" for m in _METALS]),
    (r"Pin\.a$", ["activ_pin"]),
    (r"Pin\.b$", ["gatpoly_pin"]),
]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inapplicable_layers(rule: str, layers: dict[str, int]) -> list[str] | None:
    """The empty layers that make ``rule`` vacuous on this layout, else None."""
    geometry = re.fullmatch(r"(.+)_(Offgrid|Acute|Angle45|Angle90)", rule)
    wanted = [geometry[1]] if geometry else next(
        (names for pattern, names in FAMILIES if re.match(pattern, rule)), []
    )
    if wanted and all(layers.get(name) == 0 for name in wanted):
        return wanted
    return None


def executed_rules(deck: str, log: str) -> set[str]:
    """Lower-cased names of the rules the deck's log says it ran."""
    pattern = r"Executing rule (\S+)" if deck == "main" else r"(?m)^Rule (\S+): \d+ error"
    return {name.lower() for name in re.findall(pattern, log)}


def classify(rules: set[str], declared: set[str], executed: set[str], counts: dict, layers: dict) -> dict:
    """One status per rule id (ids from the report categories and the log)."""
    declared_low = {r.lower() for r in declared}
    named = {r.lower(): r for r in rules}
    named.update({r.lower(): r for r in declared})
    table = {}
    for low, rule in sorted(named.items(), key=lambda item: item[1]):
        count = counts.get(rule, 0)
        empty = inapplicable_layers(rule, layers)
        if count:
            table[rule] = {"status": "markers", "markers": count}
        elif empty:
            table[rule] = {"status": "inapplicable", "markers": 0, "empty_layers": empty}
        elif low in declared_low and low in executed:
            table[rule] = {"status": "zero_markers", "markers": 0}
        else:
            why = "logged, no report category" if low in executed else "report category, no log line"
            table[rule] = {"status": "no_execution_evidence", "markers": 0, "why": why}
    return table


def attribute(cell: str) -> str:
    base = cell.split(":")[0]
    if base.startswith("sg13g2_"):
        return "standard_cell_library"
    if base.upper().startswith("VIA"):
        return "router_or_pdn"
    # Top-cell geometry: route, PDN, or an interaction between abutted cells.
    return "unresolved"


def markers(lyrdb: Path) -> list[dict]:
    """Each report item with its cell, shapes and bounding box (cell-local um)."""
    found = []
    for item in ET.parse(lyrdb).getroot().iter("item"):
        cell = (item.findtext("cell") or "").strip()
        values = [v.text or "" for v in item.iter("value")]
        points = [
            (float(x), float(y))
            for text in values
            for x, y in re.findall(r"(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)", text)
        ]
        bbox = None
        if points:
            xs, ys = zip(*points)
            bbox = [min(xs), min(ys), max(xs), max(ys)]
        found.append(
            {
                "rule": (item.findtext("category") or "").strip().strip("'"),
                "cell": cell,
                "bbox_um": bbox,
                "shapes": values,
                "attribution": attribute(cell),
            }
        )
    return found


def overlaps(a: list | None, b: list) -> bool:
    return bool(a) and a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def load_pin() -> dict:
    return json.loads((OUT / "pin.json").read_text())


def pdk_problems(pdk: Path, pin: dict) -> list[str]:
    problems = []
    for rel, digest in pin["pdk"]["files"].items():
        if not (pdk / rel).is_file():
            problems.append(f"PDK file missing: {rel}")
        elif sha256(pdk / rel) != digest:
            problems.append(f"PDK file differs from the pin: {rel}")
    main = pdk / pin["decks"]["main"]["file"]
    if main.is_file():
        for include in re.findall(r"(?m)^\s*# %include (\S+)", main.read_text()):
            rel = os.path.relpath(main.parent / include, pdk)
            if rel not in pin["pdk"]["files"]:
                problems.append(f"deck include not pinned: {rel}")
    return problems


def run_deck(args, pin: dict, name: str, layout: Path) -> dict:
    """``klt drc --engine klayout`` on one layout; returns report, log, markers, problems."""
    deck = pin["decks"][name]
    path = args.pdk_dir / deck["file"]
    with tempfile.TemporaryDirectory(prefix="drc-native-") as scratch:
        argv = [args.klt, "drc", "--engine", "klayout", "--backend", "local",
                "--deck-file", str(path), "--top", TOP, "--timeout-s", "1800",
                "--expect-deck-hash", "sha256:" + pin["pdk"]["files"][deck["file"]],
                "--keep-deck-artifacts", scratch, "--format", "json"]
        for key, value in deck["vars"].items():
            argv += ["--deck-var", f"{key}={value}"]
        run = subprocess.run([*argv, str(layout)], capture_output=True, text=True)
        log_file = Path(scratch) / "deck-stdout.log"
        lyrdb = Path(scratch) / "report.lyrdb"
        log = log_file.read_text(errors="replace") if log_file.is_file() else ""
        items = markers(lyrdb) if lyrdb.is_file() else []
    try:
        report = json.loads(run.stdout)
    except ValueError:
        report = None
    problems = []
    if run.returncode not in (0, 3, 4) or report is None:
        lines = run.stderr.strip().splitlines()
        problems.append(f"klt exited {run.returncode}: {lines[-1] if lines else 'no output'}")
        report = report or {}
    provenance = report.get("provenance", {})
    if not problems:
        expected = {
            "deck": "sha256:" + pin["pdk"]["files"][deck["file"]],
            "input": "sha256:" + sha256(layout),
            "klayout_version": pin["klayout_version"],
        }
        got = {
            "deck": provenance.get("deck", {}).get("content_hash"),
            "input": provenance.get("input", {}).get("content_hash"),
            "klayout_version": provenance.get("klayout_version"),
        }
        problems += [f"{k}: report has {got[k]}, expected {v}" for k, v in expected.items() if got[k] != v]
        if "engine_deck_errors" in report:
            problems.append("klt tolerated deck errors: partial run")
        if not re.search(r"completed in [\d.]+ seconds", log):
            problems.append("deck log has no completion line: partial run")
        if len(items) != report.get("violation_count"):
            problems.append(f"report database has {len(items)} items, klt counts {report.get('violation_count')}")
    return {"report": report, "log": log, "markers": items, "problems": problems, "exit_code": run.returncode}


def draw(args, shapes: list, target: Path) -> None:
    params = {"dbu_um": 0.001, "shapes": [{"layer": list(l), "rect_um": list(r)} for l, r in shapes]}
    source = target.with_suffix(".json")
    source.write_text(json.dumps(params))
    subprocess.run(
        [args.klt, "draw", "--params", str(source), "--cell-name", TOP, "-o", str(target), "--format", "json"],
        check=True, capture_output=True,
    )


def run_control(args, pin: dict, name: str) -> dict:
    control = CONTROLS[name]
    sides = {}
    with tempfile.TemporaryDirectory(prefix="drc-native-control-") as scratch:
        for side in ("fault", "clean"):
            gds = Path(scratch) / f"{side}.gds"
            draw(args, control[side], gds)
            run = run_deck(args, pin, name, gds)
            hits = [m for m in run["markers"] if m["rule"] == control["rule"]]
            sides[side] = {
                "shapes": [{"layer": list(l), "rect_um": list(r)} for l, r in control[side]],
                "gds_sha256": sha256(gds),
                "rule_executed": control["rule"].lower() in executed_rules(name, run["log"]),
                "target_markers": len(hits),
                "target_bboxes_um": [m["bbox_um"] for m in hits],
                "problems": run["problems"],
            }
    fault, clean = sides["fault"], sides["clean"]
    passed = (
        not fault["problems"] and not clean["problems"] and clean["rule_executed"]
        and clean["target_markers"] == 0
        and any(overlaps(b, control["expect_um"]) for b in fault["target_bboxes_um"])
    )
    return {k: control[k] for k in ("rule", "planted_fault", "expect_um")} | sides | {"passed": passed}


def layer_counts(main_log: str) -> dict[str, int]:
    return {name: int(n) for name, n in re.findall(r": (\S+) has (\d+) polygons", main_log)}


def deck_record(pin: dict, name: str, run: dict, control: dict, layers: dict, args) -> dict:
    report, deck = run["report"], pin["decks"][name]
    problems = list(run["problems"])
    if not control["passed"]:
        problems.append("planted-violation control did not pass")
    counts = report.get("rule_counts", {})
    declared = set(report.get("coverage", {}).get("rule_categories", []))
    logged = re.findall(r"Executing rule (\S+)", run["log"]) if name == "main" else re.findall(
        r"(?m)^Rule (\S+): \d+ error", run["log"])
    executed = executed_rules(name, run["log"])
    rules = classify(set(logged), declared, executed, counts, layers) if not run["problems"] else {}
    provenance = report.get("provenance", {})
    loaded = dict(pin["pdk"]["files"])
    if name == "maximal":  # a single self-contained file
        loaded = {deck["file"]: loaded[deck["file"]]}
    else:
        loaded.pop(pin["decks"]["maximal"]["file"])
    statuses = [r["status"] for r in rules.values()]
    attribution = {key: 0 for key in ("standard_cell_library", "router_or_pdn", "fill", "unresolved")}
    for marker in run["markers"]:
        attribution[marker["attribution"]] += 1
    return {
        "schema": SCHEMA,
        "deck": name,
        "completed": not problems,
        "problems": problems,
        "input": {"path": GDS, "sha256": sha256(ROOT / GDS), "top": TOP},
        "pdk": {"name": pin["pdk"]["name"], "release": pin["pdk"]["release"], "commit": pin["pdk"]["commit"]},
        "deck_file": deck["file"],
        "loaded_files_sha256": loaded,
        "klt_deck_tree": provenance.get("deck", {}).get("tree"),
        "switches": provenance.get("deck", {}).get("options", deck["vars"]),
        "klayout_version": provenance.get("klayout_version"),
        "klt_version": provenance.get("klt_version"),
        "klt_status": report.get("status"),
        "exit_code": run["exit_code"],
        "violation_count": report.get("violation_count"),
        "rule_counts": counts,
        "summary": {s: statuses.count(s) for s in ("zero_markers", "markers", "inapplicable", "no_execution_evidence")},
        "attribution": attribution,
        "markers": run["markers"],
        "rules": rules,
        "control": control,
    }


def record_problems(root: Path = ROOT) -> list[str]:
    """Tool-free check of the committed records against the pin and the GDS."""
    directory = root / "flow/par/drc-native"
    pin = json.loads((directory / "pin.json").read_text())
    problems = []
    for name, deck in pin["decks"].items():
        path = directory / f"{name}.json"
        if not path.is_file():
            problems.append(f"{name}: no record")
            continue
        record = json.loads(path.read_text())
        counted = sum(record["rule_counts"].values())
        checks = {
            "run failed or partial": record["completed"] and not record["problems"],
            "record is for another GDS": record["input"]["sha256"] == sha256(root / GDS),
            "PDK commit is not the pinned one": record["pdk"]["commit"] == pin["pdk"]["commit"],
            "deck hashes differ from the pin": bool(record["loaded_files_sha256"]) and all(
                pin["pdk"]["files"].get(k) == v for k, v in record["loaded_files_sha256"].items()
            ) and deck["file"] in record["loaded_files_sha256"],
            "switches differ from the pin": record["switches"] == deck["vars"],
            "KLayout version differs from the pin": record["klayout_version"] == pin["klayout_version"],
            "marker counts do not reconcile": counted == record["violation_count"]
            == len(record["markers"]) == sum(record["attribution"].values()),
            "no rules classified": bool(record["rules"]),
            "control did not pass": record["control"]["passed"],
        }
        problems += [f"{name}: {what}" for what, ok in checks.items() if not ok]
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pdk-dir", help="ihp-sg13g2 directory (default: $SG13G2_PDK_PATH, else $PDK_ROOT/ihp-sg13g2)")
    parser.add_argument("--klt", default="klt")
    parser.add_argument("--out", type=Path, default=OUT, help="where to write the records")
    parser.add_argument("--check", action="store_true", help="judge the committed records; run no tools")
    args = parser.parse_args(argv)
    if args.check:
        problems = record_problems()
        print("\n".join(problems) or "native DRC records: consistent")
        return 1 if problems else 0
    directory = args.pdk_dir or os.environ.get("SG13G2_PDK_PATH")
    if not directory and os.environ.get("PDK_ROOT"):
        directory = os.path.join(os.environ["PDK_ROOT"], "ihp-sg13g2")
    if not directory:
        parser.error("no PDK: pass --pdk-dir or set SG13G2_PDK_PATH")
    args.pdk_dir = Path(directory).resolve()
    pin = load_pin()
    problems = pdk_problems(args.pdk_dir, pin)
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    runs = {name: run_deck(args, pin, name, ROOT / GDS) for name in pin["decks"]}
    layers = layer_counts(runs["main"]["log"])
    args.out.mkdir(parents=True, exist_ok=True)
    failed = False
    for name, run in runs.items():
        record = deck_record(pin, name, run, run_control(args, pin, name), layers, args)
        (args.out / f"{name}.json").write_text(json.dumps(record, indent=1) + "\n")
        failed |= not record["completed"]
        print(f"{name}: completed={record['completed']} markers={record['violation_count']} "
              f"{record['summary']} control={record['control']['passed']}")
        for problem in record["problems"]:
            print(f"  {problem}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

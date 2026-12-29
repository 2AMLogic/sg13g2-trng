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
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RECORDS = "flow/par/drc-native"
OUT = ROOT / RECORDS
GDS = "flow/par/route/trng_digital.gds"
TOP = "trng_digital"
SCHEMA = "sg13g2-trng/native-drc/1"
DECKS = ("main", "maximal")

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
# Full rule id -> layers (main-deck log names). A rule is "inapplicable" when
# every one is empty in the block. A row is allowed only where the pinned decks'
# expression for each listed id cannot yield a marker with those layers empty.
# Rules that read derived or other-datatype geometry (pads, seal ring, resistors,
# bipolars, Schottky, isolated NMOS, nofill) are deliberately absent: they stay
# "zero_markers", which is not proof that the block draws what they read.
_SLIT_METAL = r"(M[1-5]|TM[12])"
FAMILIES = [
    (r"MIM\.([a-h]|gR)", ["mim_drw"]),
    (r"PWB\.(a|b|c|e|e1|f|f1)", ["pwell_block"]),
    # Both decks OR drawn nBuLay with geometry generated from NWell.
    (r"NBL\.[a-f]", ["nbulay_drw", "nwell_drw"]),
    (r"NBLB\.[a-d]", ["nbulay_block"]),
    (r"TGO\.[a-f]", ["thickgateox_drw"]),
    (r"AFil\.(a|a1|b|c|c1|d|e|i|j)", ["activ_filler"]),
    # GFil.g and GFil.i read other layers.
    (r"GFil\.(a|b|c|d|e|f|j)", ["gatpoly_filler"]),
    *[(rf"M{n}Fil\.(a1|a2|b|c|d)", [f"metal{n}_filler"]) for n in range(1, 6)],
    *[(rf"TM{n}Fil\.(a|a1|b|c|d)", [f"topmetal{n}_filler"]) for n in (1, 2)],
    (r"Pas\.[abc]", ["passiv_drw"]),
    (r"LBE\.(a|b|b1|b2|c|d|f|h|e\.Passiv|e\.dfPad)", ["lbe_drw"]),
    (r"Sal\.[a-e]", ["salblock_drw"]),
    (r"EXTB\.[abc]", ["extblock_drw"]),
    (r"nSDB\.(a|b|c|e)", ["nsd_block"]),
    (r"Cnt\.c\.digibnd|NW\.f1\.digibnd|NW\.(c1|d1|e1)\.dig", ["digibnd_drw"]),
    (r"Cnt\.c\.SRAM", ["sram_drw"]),
    (rf"Slt\.((a|b|e|f|g)\.{_SLIT_METAL}|e1_{_SLIT_METAL}|h[1-4](\.M[1-5])?)", [f"{m}_slit" for m in _METALS]),
    (r"Pin\.a", ["activ_pin"]),
    (r"Pin\.b", ["gatpoly_pin"]),
]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inapplicable_layers(rule: str, layers: dict[str, int]) -> list[str] | None:
    """The empty layers that make ``rule`` vacuous on this layout, else None."""
    geometry = re.fullmatch(r"(.+)_(Offgrid|Acute|Angle45|Angle90)", rule)
    wanted = [geometry[1]] if geometry else next(
        (names for pattern, names in FAMILIES if re.fullmatch(pattern, rule)), []
    )
    if wanted and all(layers.get(name) == 0 for name in wanted):
        return wanted
    return None


def logged_rules(deck: str, log: str) -> dict[str, int | None]:
    """Rules the deck logged, with counts when the deck supplies them."""
    if deck == "main":
        return dict.fromkeys(re.findall(r"Executing rule (\S+)", log))
    counts = Counter()
    # Each maximal-deck output call logs its hierarchical item count. Several
    # calls can append items to the same report category.
    for name, count in re.findall(r"(?m)^Rule (\S+): (\d+) error\(s\)$", log):
        counts[name] += int(count)
    return dict(counts)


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
    database = ET.parse(lyrdb).getroot()
    if database.tag != "report-database" or database.find("items") is None:
        raise ValueError("invalid report database")
    for item in database.iter("item"):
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
    return bool(a) and len(a) == 4 and a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def load_pin(root: Path = ROOT) -> dict:
    return json.loads((root / RECORDS / "pin.json").read_text())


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


def run_deck(args, pin: dict, name: str, layout: Path, layout_hash: str) -> dict:
    """``klt drc --engine klayout`` on one layout; returns report, log, markers, problems."""
    deck = pin["decks"][name]
    path = args.pdk_dir / deck["file"]
    with tempfile.TemporaryDirectory(prefix="drc-native-") as scratch:
        argv = [*args.klt, "drc", "--engine", "klayout", "--backend", "local",
                "--deck-file", str(path), "--top", TOP, "--timeout-s", "1800",
                "--expect-deck-hash", "sha256:" + pin["pdk"]["files"][deck["file"]],
                "--keep-deck-artifacts", scratch, "--format", "json"]
        for key, value in deck["vars"].items():
            argv += ["--deck-var", f"{key}={value}"]
        run = subprocess.run([*argv, str(layout)], capture_output=True, text=True, check=False)
        log_file = Path(scratch) / "deck-stdout.log"
        lyrdb = Path(scratch) / "report.lyrdb"
        log = log_file.read_text(errors="replace") if log_file.is_file() else ""
        problems = []
        try:
            items = markers(lyrdb)
        except (OSError, ET.ParseError, ValueError) as exc:
            problems.append(f"cannot read report.lyrdb: {exc}")
            items = []
    try:
        report = json.loads(run.stdout)
    except ValueError:
        report = None
    if run.returncode not in (0, 3, 4) or not isinstance(report, dict):
        lines = run.stderr.strip().splitlines()
        problems.append(f"klt exited {run.returncode}: {lines[-1] if lines else 'no output'}")
        report = {}
    provenance = report.get("provenance", {})
    logged = logged_rules(name, log)
    if not problems:
        expected = {
            "deck": "sha256:" + pin["pdk"]["files"][deck["file"]],
            "input": "sha256:" + layout_hash,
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
        if not logged:
            problems.append("deck log has no rule results: partial run")
        if len(items) != report.get("violation_count"):
            problems.append(f"report database has {len(items)} items, klt counts {report.get('violation_count')}")
        if name == "maximal":
            observed = Counter(marker["rule"] for marker in items)
            for rule in sorted(logged.keys() | observed.keys()):
                count = logged.get(rule, 0)
                if observed[rule] != count:
                    problems.append(f"{rule}: deck log counts {count}, report database has {observed[rule]} items")
    return {"report": report, "log": log, "logged_rules": logged, "markers": items,
            "problems": problems, "exit_code": run.returncode}


def fixture_shapes(recipe: list) -> list[dict]:
    return [{"layer": list(layer), "rect_um": list(rect)} for layer, rect in recipe]


def draw(args, shapes: list, target: Path) -> None:
    params = {"dbu_um": 0.001, "shapes": shapes}
    source = target.with_suffix(".json")
    source.write_text(json.dumps(params))
    subprocess.run(
        [*args.klt, "draw", "--params", str(source), "--cell-name", TOP, "-o", str(target), "--format", "json"],
        check=True, capture_output=True,
    )


def run_control(args, pin: dict, name: str) -> dict:
    control = CONTROLS[name]
    sides = {}
    with tempfile.TemporaryDirectory(prefix="drc-native-control-") as scratch:
        for side in ("fault", "clean"):
            gds = Path(scratch) / f"{side}.gds"
            shapes = fixture_shapes(control[side])
            try:
                draw(args, shapes, gds)
            except (OSError, subprocess.SubprocessError) as exc:
                raise ValueError(f"draw {side}: {exc}") from exc
            digest = sha256(gds)
            run = run_deck(args, pin, name, gds, digest)
            logged = {rule.lower(): count for rule, count in run["logged_rules"].items()}
            hits = [m for m in run["markers"] if m["rule"] == control["rule"]]
            sides[side] = {
                "shapes": shapes,
                "gds_sha256": digest,
                "rule_executed": control["rule"].lower() in logged,
                "target_markers": len(hits),
                "target_bboxes_um": [m["bbox_um"] for m in hits],
                "problems": run["problems"],
            }
            if name == "maximal":
                sides[side]["logged_target_markers"] = logged.get(control["rule"].lower())
    result = {k: control[k] for k in ("rule", "planted_fault", "expect_um")} | sides
    result["passed"] = control_passed(name, result)
    return result


def control_passed(name: str, result: dict) -> bool:
    control = CONTROLS[name]
    if any(result[key] != control[key] for key in ("rule", "planted_fault", "expect_um")):
        return False
    fault, clean = result["fault"], result["clean"]
    if fault["shapes"] == clean["shapes"] or fault["gds_sha256"] == clean["gds_sha256"]:
        return False
    for side in ("fault", "clean"):
        observed = result[side]
        if observed["shapes"] != fixture_shapes(control[side]):
            return False
        if observed["problems"] or not observed["rule_executed"]:
            return False
        boxes = observed.get("target_bboxes_um")
        if not isinstance(boxes, list) or observed.get("target_markers") != len(boxes):
            return False
        if name == "maximal" and observed.get("logged_target_markers") != len(boxes):
            return False
    return clean["target_markers"] == 0 and any(
        overlaps(box, control["expect_um"]) for box in fault["target_bboxes_um"]
    )


def layer_counts(main_log: str) -> dict[str, int]:
    return {name: int(n) for name, n in re.findall(r": (\S+) has (\d+) polygons", main_log)}


def loaded_files(pin: dict, name: str) -> dict:
    deck = pin["decks"][name]
    loaded = dict(pin["pdk"]["files"])
    if name == "maximal":  # a single self-contained file
        loaded = {deck["file"]: loaded[deck["file"]]}
    else:
        loaded.pop(pin["decks"]["maximal"]["file"])
    return loaded


def summary(rules: dict) -> dict:
    statuses = Counter(r["status"] for r in rules.values())
    return {s: statuses[s] for s in ("zero_markers", "markers", "inapplicable", "no_execution_evidence")}


def attribution(markers: list) -> dict:
    counts = Counter(attribute(marker["cell"]) for marker in markers)
    return {key: counts[key] for key in ("standard_cell_library", "router_or_pdn", "fill", "unresolved")}


def deck_record(pin: dict, name: str, run: dict, control: dict, layers: dict, input_hash: str) -> dict:
    report, deck = run["report"], pin["decks"][name]
    problems = []
    if not control["passed"]:
        problems.append("planted-violation control did not pass")
        for side in ("fault", "clean"):
            problems.extend(f"{side}: {problem}" for problem in control[side]["problems"])
    counts = report.get("rule_counts", {})
    declared = set(report.get("coverage", {}).get("rule_categories", []))
    logged = run["logged_rules"]
    executed = {rule.lower() for rule in logged}
    rules = classify(set(logged), declared, executed, counts, layers)
    if not rules:
        problems.append("classification: no rules in report or log")
    provenance = report.get("provenance", {})
    record = {
        "schema": SCHEMA,
        "deck": name,
        "completed": not problems,
        "problems": problems,
        "input": {"path": GDS, "sha256": input_hash, "top": TOP},
        "pdk": {"name": pin["pdk"]["name"], "release": pin["pdk"]["release"], "commit": pin["pdk"]["commit"]},
        "deck_file": deck["file"],
        "loaded_files_sha256": loaded_files(pin, name),
        "klt_deck_tree": provenance.get("deck", {}).get("tree"),
        "switches": provenance.get("deck", {}).get("options", deck["vars"]),
        "klayout_version": provenance.get("klayout_version"),
        "klt_version": provenance.get("klt_version"),
        "klt_status": report.get("status"),
        "exit_code": run["exit_code"],
        "violation_count": report.get("violation_count"),
        "rule_counts": counts,
        "summary": summary(rules),
        "attribution": attribution(run["markers"]),
        "markers": run["markers"],
        "rules": rules,
        "control": control,
    }
    if name == "maximal":
        record["logged_rule_counts"] = {rule: count for rule, count in logged.items() if count}
    return record


@contextmanager
def record_lock(directory: Path, mode: int):
    """Keep reads and writes of the two records on the same attempt."""
    fd = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def record_problems(root: Path = ROOT, *, out: Path | None = None) -> list[str]:
    """Tool-free check of the selected records against the repository pin and GDS."""
    directory = root / RECORDS if out is None else out
    try:
        with record_lock(directory, fcntl.LOCK_SH):
            return check_records(directory, load_pin(root), sha256(root / GDS))
    except BlockingIOError:
        return [f"{directory}: native DRC attempt is in progress"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return [f"{directory}: records unreadable: {exc}"]


def check_records(directory: Path, pin: dict, input_hash: str) -> list[str]:
    problems = []
    for name, deck in pin["decks"].items():
        path = directory / f"{name}.json"
        if not path.is_file():
            problems.append(f"{name}: no record")
            continue
        record = json.loads(path.read_text())
        if not record.get("completed") or record.get("problems"):
            problems.append(f"{name}: run failed or partial")
            continue
        counts = Counter(marker["rule"] for marker in record["markers"])
        rules = record["rules"]
        checks = {
            "record is for another GDS": record["input"]["sha256"] == input_hash,
            "PDK commit is not the pinned one": record["pdk"]["commit"] == pin["pdk"]["commit"],
            "deck hashes differ from the pin": record["loaded_files_sha256"] == loaded_files(pin, name),
            "switches differ from the pin": record["switches"] == deck["vars"],
            "KLayout version differs from the pin": record["klayout_version"] == pin["klayout_version"],
            "marker counts do not reconcile": (
                len(record["markers"]) == record["violation_count"]
                and dict(counts) == record["rule_counts"]
                and counts.keys() <= rules.keys()
                and all(
                    row["markers"] == counts[rule] and (row["status"] == "markers") == bool(counts[rule])
                    for rule, row in rules.items()
                )
            ),
            "attribution differs from markers": (
                record["attribution"] == attribution(record["markers"])
                and all(m["attribution"] == attribute(m["cell"]) for m in record["markers"])
            ),
            "no rules classified": bool(rules),
            "summary differs from rules": record["summary"] == summary(rules)
            and sum(record["summary"].values()) == len(rules),
            "control did not pass": record["control"]["passed"] and control_passed(name, record["control"]),
        }
        if name == "maximal":
            checks["logged rule counts differ from markers"] = record.get("logged_rule_counts") == dict(counts)
        problems += [f"{name}: {what}" for what, ok in checks.items() if not ok]
    return problems


def failed_record(name: str, problems: list[str]) -> dict:
    return {"schema": SCHEMA, "deck": name, "completed": False, "problems": problems}


def publish_records(out: Path, staging: Path, records: dict) -> None:
    for name, record in records.items():
        (staging / f"{name}.json").write_text(json.dumps(record, indent=1) + "\n")
    for name in records:
        (staging / f"{name}.json").replace(out / f"{name}.json")


def collect_decks(args, pin: dict, snapshot: Path, input_hash: str) -> dict:
    records = {}
    layers = {}
    # The maximal deck shares the main deck's input layer inventory.
    for name in DECKS:
        stage = "routed layout"
        try:
            run = run_deck(args, pin, name, snapshot, input_hash)
            if run["problems"]:
                raise ValueError("; ".join(run["problems"]))
            if name == "main":
                layers = layer_counts(run["log"])
            stage = "control"
            control = run_control(args, pin, name)
            stage = "classification"
            if not layers:
                raise ValueError("main deck layer counts unavailable")
            records[name] = deck_record(pin, name, run, control, layers, input_hash)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as exc:
            records[name] = failed_record(name, [f"{stage}: {exc}"])
    return records


def snapshot_pdk(source: Path, pin: dict, target: Path) -> None:
    """Copy the pinned files (those present) to ``target``, read-only, same layout."""
    for rel in pin["pdk"]["files"]:
        if (source / rel).is_file():
            (target / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / rel, target / rel)
            (target / rel).chmod(0o400)


def collect_records(args, pin: dict, staging: Path) -> dict:
    stage = "PDK snapshot"
    try:
        # Verify and run a copy: the source PDK may change during the run. It
        # lives outside ``staging`` because klt reads the deck's enclosing git
        # repository, if any, as the deck's release.
        with tempfile.TemporaryDirectory(prefix="drc-native-pdk-") as scratch:
            pdk = Path(scratch).resolve()
            snapshot_pdk(args.pdk_dir, pin, pdk)
            problems = pdk_problems(pdk, pin)
            if problems:
                return {name: failed_record(name, [f"PDK: {p}" for p in problems]) for name in DECKS}
            args = argparse.Namespace(**{**vars(args), "pdk_dir": pdk})
            stage = "input snapshot"
            source = ROOT / GDS
            snapshot = staging / source.name
            shutil.copyfile(source, snapshot)
            snapshot.chmod(0o400)
            input_hash = sha256(snapshot)
            records = collect_decks(args, pin, snapshot, input_hash)
            stage = "input verification"
            if pdk_problems(pdk, pin):
                raise ValueError("PDK snapshot changed during DRC")
            if sha256(snapshot) != input_hash:
                raise ValueError("routed GDS snapshot changed during DRC")
            if sha256(source) != input_hash:
                raise ValueError("source GDS changed during DRC")
    except (OSError, ValueError) as exc:
        return {name: failed_record(name, [f"{stage}: {exc}"]) for name in DECKS}
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pdk-dir", help="ihp-sg13g2 directory (default: $SG13G2_PDK_PATH, else $PDK_ROOT/ihp-sg13g2)")
    parser.add_argument("--klt", help="override the repository-pinned klt with this executable")
    parser.add_argument("--out", type=Path, default=OUT, help="where to write or check the records")
    parser.add_argument("--check", action="store_true", help="validate the selected records; run no tools")
    args = parser.parse_args(argv)
    if args.check:
        problems = record_problems(ROOT, out=args.out)
        print("\n".join(problems) or "native DRC records: consistent")
        return 1 if problems else 0
    directory = args.pdk_dir or os.environ.get("SG13G2_PDK_PATH")
    if not directory and os.environ.get("PDK_ROOT"):
        directory = os.path.join(os.environ["PDK_ROOT"], "ihp-sg13g2")
    if not directory:
        parser.error("no PDK: pass --pdk-dir or set SG13G2_PDK_PATH")
    args.pdk_dir = Path(directory).resolve()
    if args.klt:
        args.klt = [args.klt]
    else:
        install = json.loads((ROOT / "layout/toolchain.json").read_text())["klt_install"]
        args.klt = ["uvx", "--from", install, "klt"]
    pin = load_pin(ROOT)
    args.out.mkdir(parents=True, exist_ok=True)
    try:
        with record_lock(args.out, fcntl.LOCK_EX), tempfile.TemporaryDirectory(dir=args.out) as scratch:
            staging = Path(scratch).resolve()
            # Invalidate both previous successes before launching either deck.
            pending = {name: failed_record(name, ["attempt started, deck pending"]) for name in DECKS}
            publish_records(args.out, staging, pending)
            records = collect_records(args, pin, staging)
            publish_records(args.out, staging, records)
    except BlockingIOError:
        print(f"{args.out}: native DRC attempt is in progress", file=sys.stderr)
        return 1
    for name, record in records.items():
        if "summary" in record:
            print(f"{name}: completed={record['completed']} markers={record['violation_count']} "
                  f"{record['summary']} control={record['control']['passed']}")
        for problem in record["problems"]:
            print(f"{name}: {problem}", file=sys.stderr)
    return 0 if all(record["completed"] for record in records.values()) else 1


if __name__ == "__main__":
    sys.exit(main())

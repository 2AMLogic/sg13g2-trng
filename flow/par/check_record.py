#!/usr/bin/env python3
"""Judge the committed place-and-route record under ``flow/par/`` (issue #80).

Pure Python over committed files, so it runs on a cold checkout with no
``klt``, OpenROAD or PDK::

    python3 flow/par/check_record.py

It refuses a record whose inputs or artifacts have changed (every SHA-256 in
``record.json``, and every hash each report states about its own input), a
route with no power grid, an LVS that does not match on signals *and* power,
an ERC that did not check both ties or found more than one island per supply,
a DRC that is not clean, and an STA that does not give setup and hold at the
three corners. Timing violations are reported, not judged. Every check
returns problem strings (empty means clean), so
``verification/tests/test_par_evidence.py`` can pin each refusal.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOP = "trng_digital"
CORNERS = ("typ_1p20V_25C", "slow_1p08V_125C", "fast_1p32V_m40C")

NETLIST = "flow/trng_digital_synth.v"
ROUTE = "flow/par/route"
DEF = f"{ROUTE}/{TOP}.def"
GDS = f"{ROUTE}/{TOP}.gds"
AS_BUILT = f"{ROUTE}/{TOP}.v"
SPEF = f"{ROUTE}/{TOP}_route.spef"
GATE = f"{ROUTE}/{TOP}.gate.spice"

INPUTS = (
    NETLIST,
    "flow/par/request-par.json",
    "flow/par/request-par-nopower.json",
    "flow/par/request-sta.json",
    "flow/par/request-lvs.json",
    "flow/par/erc-spec.json",
)
ARTIFACTS = (DEF, GDS, AS_BUILT, SPEF, GATE)
REPORTS = ("par", "sta", "extract", "lvs", "erc", "drc", "control-nopower", "control-erc-notie")

RTL_TOP = "rtl/trng_digital.v"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parameters(root: Path) -> dict[str, int]:
    """``N`` and ``K`` as synthesized: the RTL default unless overridden."""
    rtl = (root / RTL_TOP).read_text(encoding="utf-8")
    overrides = _load(root, "flow/synthesize-report.json")["parameters"]
    out = {}
    for name in ("N", "K"):
        default = re.search(rf"parameter\s+integer\s+{name}\s*=\s*(\d+)", rtl)
        out[name] = int(overrides.get(name, default.group(1)))
    return out


def _load(root: Path, rel: str) -> dict:
    return json.loads((root / rel).read_text(encoding="utf-8"))


def _report(root: Path, name: str) -> dict:
    return _load(root, f"flow/par/{name}.json")


def _get(obj: object, dotted: str) -> object:
    for key in dotted.split("."):
        if not isinstance(obj, dict) or key not in obj:
            return "<absent>"
        obj = obj[key]
    return obj


def _expect(problems: list[str], name: str, report: dict, field: str, want: object) -> None:
    got = _get(report, field)
    if got != want or type(got) is not type(want):
        problems.append(f"{name}: {field} is {got!r}, expected {want!r}")


def power_problems(par: dict) -> list[str]:
    """The first of the three power reads: the place-and-route response."""
    problems: list[str] = []
    for field, want in (
        ("status", "ok"),
        ("stage_reached", "route"),
        ("power.pdn", True),
        ("power.tapless", True),
        ("power.tapcell_master", None),
        ("power.power_net", "VDD"),
        ("power.ground_net", "VSS"),
        ("power.placed.status", "complete"),
    ):
        _expect(problems, "par", par, field, want)
    return problems


def lvs_problems(lvs: dict) -> list[str]:
    problems: list[str] = []
    _expect(problems, "lvs", lvs, "status", "match")
    _expect(problems, "lvs", lvs, "power_connectivity.status", "match")
    _expect(problems, "lvs", lvs, "reference_conversion.form", "gate-level-verilog")
    _expect(problems, "lvs", lvs, "error_count", 0)
    return problems


def erc_problems(erc: dict) -> list[str]:
    problems: list[str] = []
    _expect(problems, "erc", erc, "erc_status", "clean")
    _expect(problems, "erc", erc, "erc_finding_count", 0)
    _expect(problems, "erc", erc, "erc_coverage.skipped", [])
    checked = _get(erc, "erc_coverage.checked")
    for item in (
        'erc.missing_tie:["nwell_vdd"]',
        'erc.missing_tie:["psub_vss"]',
        'erc.net_connectivity:["VDD"]',
        'erc.net_connectivity:["VSS"]',
        "erc.supply_short",
    ):
        if not isinstance(checked, list) or item not in checked:
            problems.append(f"erc: coverage does not list {item} as checked")
    nets = {n.get("name"): n for n in erc.get("nets", [])}
    for supply in ("VDD", "VSS"):
        _expect(problems, f"erc {supply}", nets.get(supply, {}), "matched_islands", 1)
    return problems


def drc_problems(drc: dict) -> list[str]:
    problems: list[str] = []
    _expect(problems, "drc", drc, "status", "clean")
    _expect(problems, "drc", drc, "violation_count", 0)
    if not _get(drc, "coverage.rules_checked") or _get(drc, "coverage.rules_checked") == "<absent>":
        problems.append("drc: no rule coverage")
    return problems


def sta_problems(sta: dict) -> list[str]:
    problems: list[str] = []
    for field, want in (
        ("status", "ok"),
        ("geometry_source", "routed"),
        ("clock_mode", "propagated"),
        ("clock_targets.clocks", [{"port": "clk", "period_ns": 125.0}]),
    ):
        _expect(problems, "sta", sta, field, want)
    corners = sta.get("corners", [])
    if [c.get("corner") for c in corners] != list(CORNERS):
        problems.append(f"sta: corners are not {list(CORNERS)}")
    for c in corners:
        name = f"sta {c.get('corner')}"
        _expect(problems, name, c, "timing_status", "constrained")
        _expect(problems, name, c, "spef_annotation.annotation_complete", True)
        for field in ("worst_slack_ns", "worst_hold_slack_ns"):
            value = c.get(field)
            if not isinstance(value, float | int) or not math.isfinite(value) or abs(value) > 1e30:
                problems.append(f"{name}: {field} is not a measurement: {value!r}")
        for field in ("setup_violation_count", "hold_violation_count"):
            if not isinstance(c.get(field), int):
                problems.append(f"{name}: {field} is not reported")
    return problems


def binding_problems(root: Path) -> list[str]:
    """Freshness: every report describes the bytes committed now."""
    record = _load(root, "flow/par/record.json")
    problems: list[str] = []
    files = record.get("sha256", {})
    wanted = (*INPUTS, *ARTIFACTS, *(f"flow/par/{n}.json" for n in REPORTS))
    for rel in wanted:
        if rel not in files:
            problems.append(f"record: {rel} is not bound")
        elif not (root / rel).is_file() or sha256_file(root / rel) != files[rel]:
            problems.append(f"record: {rel} has changed since the run")
    if problems:
        return problems

    pin = _load(root, "layout/toolchain.json")["klt_last_verified_commit"]
    pdk = _load(root, "sim/toolchain.json")["pdk_version"]
    reports = {name: _report(root, name) for name in REPORTS}
    for name, report in reports.items():
        _expect(problems, name, report, "provenance.klt_git_commit", pin)
    _expect(problems, "par", reports["par"], "provenance.pdk.version", f"fetched:{pdk}")

    def sha(rel: str) -> str:
        return f"sha256:{files[rel]}"

    for name, field, rel in (
        ("par", "provenance.input.content_hash", NETLIST),
        ("control-nopower", "provenance.input.content_hash", NETLIST),
        ("sta", "provenance.input.content_hash", DEF),
        ("sta", "spef_content_hash", SPEF),
        ("extract", "provenance.input.content_hash", GDS),
        ("erc", "provenance.input.content_hash", GDS),
        ("erc", "provenance.spec.content_hash", "flow/par/erc-spec.json"),
        ("drc", "provenance.input.content_hash", GDS),
    ):
        _expect(problems, name, reports[name], field, sha(rel))
    _expect(problems, "extract", reports["extract"], "netlist_sha256", files[GATE])
    _expect(problems, "lvs", reports["lvs"], "environment.layout_sha256", files[GATE])
    _expect(problems, "lvs", reports["lvs"], "environment.reference_sha256", files[AS_BUILT])

    synth = _load(root, "flow/synthesize-report.json")
    if synth.get("netlist_sha256") != files[NETLIST]:
        problems.append("record: the routed netlist is not the recorded synthesis netlist")
    if record.get("parameters") != parameters(root):
        problems.append(f"record: parameters are {record.get('parameters')!r}")
    return problems


def record_problems(root: Path = ROOT) -> list[str]:
    try:
        problems = binding_problems(root)
        problems += power_problems(_report(root, "par"))
        problems += lvs_problems(_report(root, "lvs"))
        problems += erc_problems(_report(root, "erc"))
        problems += drc_problems(_report(root, "drc"))
        problems += sta_problems(_report(root, "sta"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return [f"record unreadable: {type(exc).__name__}: {exc}"]
    # Negative controls: each must be refused by the gate it targets.
    if not power_problems(_report(root, "control-nopower")):
        problems.append("control: the route with no power block passes the power gate")
    notie = _report(root, "control-erc-notie")
    if not any(f.get("rule") == "erc.missing_tie" for f in notie.get("erc_findings", [])):
        problems.append("control: the unsatisfiable tie declaration raised no missing_tie")
    return problems


def write_record(root: Path = ROOT) -> None:
    """Bind the current inputs, artifacts and reports (run.py, after a run)."""
    par = _report(root, "par")
    record = {
        "schema": "trng.par_record/1",
        "top": TOP,
        "parameters": parameters(root),
        "tools": {
            "klt": par["provenance"]["klt_version"],
            "klt_git_commit": par["provenance"]["klt_git_commit"],
            "openroad": par["engine_version"],
            "klayout": par["provenance"]["klayout_version"],
        },
        "pdk": {
            "name": par["provenance"]["pdk"]["name"],
            "version": par["provenance"]["pdk"]["version"],
            "install_sha256": par["provenance"]["pdk"]["install"]["sha256"],
        },
        "sha256": {
            rel: sha256_file(root / rel)
            for rel in (*INPUTS, *ARTIFACTS, *(f"flow/par/{n}.json" for n in REPORTS))
        },
    }
    (root / "flow" / "par" / "record.json").write_text(json.dumps(record, indent=2) + "\n")


def main(argv: list[str] | None = None) -> int:
    problems = record_problems()
    for problem in problems:
        print(problem)
    print(f"flow/par record: {'FAIL' if problems else 'ok'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

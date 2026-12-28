#!/usr/bin/env python3
"""Run the digital bench on the routed netlist with annotated delays (T1 item 7).

One command, from the repository root (PDK ``ihp-sg13g2`` 0.3.0, an
``openroad`` and an Icarus >= 13.0 on ``PATH``; a few minutes)::

    python3 flow/par/sdf_sim.py                  # run, write nothing committed
    python3 flow/par/sdf_sim.py --write-record   # and record a passing run

It takes ``klt`` from the pin (``layout/toolchain.json``) through ``uvx`` and

* writes one SDF per corner from the committed DEF and SPEF
  (``request-sdf.json``, ``klt sta``);
* runs ``klt functional-verification`` on ``route/trng_digital.v`` at the
  slow (``max``) and fast (``min``) corners (``request-sdf-sim-*.json``) and
  requires each of the applicable cases to pass with the SDF annotated;
* runs the negative control: the slow request on a copy of the SDF in which
  every ``IOPATH`` delay is 50 ns, which must fail.  A bench that passes it
  is not timing the cells.

The cases the netlist's parameter set cannot drive
(``digital_cases.inapplicable``) are deselected by the requests' ``testcase``
list and recorded with their reasons.  The bench's clock is 125 ns
(``trng_digital_bench.v``, ``CLK_NS``).

Without ``--write-record`` the runs read the fresh SDF files from ``.klt/``
and nothing outside it is touched.  With it, the two SDF files under
``route/`` are replaced before the runs (a report names the SDF it read), and
after every check passed the STA response ``sdf-sta.json``, the two reports
``sdf-sim-slow.json`` and ``sdf-sim-fast.json`` and ``sdf-record.json`` are
written.  A failing ``--write-record`` run leaves the new SDF files in place,
where the record's hashes refuse them.
Exit 0 when every check passed, 1 otherwise.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path

PAR = Path(__file__).resolve().parent
REPO_ROOT = PAR.parents[1]
sys.path[:0] = [str(REPO_ROOT / "verification"), str(REPO_ROOT / "sim")]

import functional_verification as fv  # noqa: E402
import gate_level  # noqa: E402
import smoke  # noqa: E402

NETLIST = "flow/par/route/trng_digital.v"
STA_REQUEST = "flow/par/request-sdf.json"
STA_REPORT = "flow/par/sdf-sta.json"
RECORD = "flow/par/sdf-record.json"
SCHEMA = "sg13g2-trng.sdf_sim/1"
#: What the SDF is written from.
DESIGN_INPUTS = ("flow/par/route/trng_digital.def", "flow/par/route/trng_digital_route.spef")
#: What decides a verdict and is not in a report's ``environment.sources``:
#: the bench module, the models it is checked against and this runner.
BENCH_INPUTS = (
    "flow/par/sdf_sim.py",
    "verification/conditioner_model.py",
    "verification/digital/digital_cases.py",
    "verification/digital/test_digital.py",
    "verification/digital/trng_digital_bench.v",
    "verification/digital_model.py",
    "verification/health_model.py",
)
WORK = PAR / ".klt" / "sdf-sim"
#: Per run: the Liberty corner of its SDF and the triplet member Icarus takes.
CORNERS = {"slow": ("slow_1p08V_125C", "max"), "fast": ("fast_1p32V_m40C", "min")}
CONTROL_DELAY_NS = 50
#: An ``IOPATH`` entry's from/to ports, then its delay triplets.
IOPATH = re.compile(r"(\(IOPATH\s+(?:\([^()]*\)|\S+)\s+\S+)((?:\s+\([^()]*\))+)")


def sim_request(name: str) -> str:
    return f"flow/par/request-sdf-sim-{name}.json"


def report_path(name: str) -> str:
    return f"flow/par/sdf-sim-{name}.json"


def sdf_path(corner: str) -> str:
    return f"flow/par/route/trng_digital.{corner}.sdf"


def sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def corrupt_delays(text: str) -> tuple[str, int]:
    """``text`` with every ``IOPATH`` delay replaced by the control's, and the
    number of entries replaced."""
    value = f" ({CONTROL_DELAY_NS}.000:{CONTROL_DELAY_NS}.000:{CONTROL_DELAY_NS}.000)"
    return IOPATH.subn(lambda m: m.group(1) + value * m.group(2).count("("), text)


def applicable_cases() -> tuple[list[str], dict[str, str]]:
    inapplicable = gate_level.inapplicable_cases(gate_level.netlist_config())
    return sorted(smoke.DIGITAL_CASES - inapplicable.keys()), inapplicable


def run_check(name: str, exit_status: int, report: dict | None, stderr: str) -> dict:
    """A corner passes when ``klt`` exited 0 on a report that lists exactly
    the applicable cases, all passed, with the SDF annotated."""
    cases, _ = applicable_cases()
    problems = []
    if exit_status != 0 or report is None or "tests" not in report:
        detail = f"exit {exit_status}: {stderr[-fv.STDERR_TAIL:] or (report or {}).get('error')}"
        return {"name": f"sdf_{name}", "pass": False, "detail": detail}
    listed = sorted((test.get("name"), test.get("status")) for test in report["tests"])
    if listed != [(case, "passed") for case in cases]:
        problems.append(f"tests {listed}, expected each of {cases} passed")
    if report.get("status") != "pass":
        problems.append(f"status {report.get('status')!r}")
    sdf = (report.get("environment") or {}).get("sdf") or {}
    if sdf.get("annotated") is not True:
        problems.append(f"environment.sdf.annotated is {sdf.get('annotated')!r}")
    return {
        "name": f"sdf_{name}",
        "pass": not problems,
        "detail": "; ".join(problems) or f"{len(cases)}/{len(cases)} applicable cases passed, SDF annotated",
    }


def control_check(exit_status: int, report: dict | None, entries: int, stderr: str) -> dict:
    """The control is caught when the simulation ran and failed cases."""
    failed = sorted(t["name"] for t in (report or {}).get("tests", []) if t.get("status") == "failed")
    ok = entries > 0 and exit_status == fv.EXIT_FAILED_TESTS and bool(failed)
    detail = f"{entries} IOPATH entries set to {CONTROL_DELAY_NS} ns; exit {exit_status}; {len(failed)} cases failed"
    if not ok:
        detail += f": NOT caught: {stderr[-fv.STDERR_TAIL:]}"
    return {"name": "sdf_negative_control", "pass": ok, "detail": detail, "failed": failed}


def klt_sim(pin: str, request: str, out: Path, *extra: str) -> tuple[int, dict | None, str]:
    """``klt functional-verification`` with a fresh vector file in ``out``,
    the simulator's working directory."""
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    smoke.write_digital_vectors(out / fv.VECTORS, smoke.DIGITAL_CONFIGS["digital"])
    argv = fv.klt_argv(pin, "functional-verification", request, "-o", str(out), "--format", "json", *extra)
    return fv.run_klt(argv, REPO_ROOT, fv.subprocess.run)


def write_request(source: str, sdf: Path, out: Path) -> str:
    """A copy of the committed request ``source`` in ``out`` that annotates
    ``sdf``.  Run it with ``--base-dir`` at ``PAR``."""
    request = json.loads((REPO_ROOT / source).read_text(encoding="utf-8"))
    request["options"]["sdf"]["file"] = str(sdf)
    out.mkdir(parents=True, exist_ok=True)
    path = out / "request.json"
    path.write_text(json.dumps(request, indent=2), encoding="utf-8")
    return str(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--write-record", action="store_true", help="record a passing run")
    args = parser.parse_args(argv)

    pin = fv.klt_install()
    variant, _ = gate_level.resolve_pdk()
    os.environ["PDK_ROOT"] = str(variant.parent)

    code, sta, stderr = fv.run_klt(
        fv.klt_argv(pin, "sta", STA_REQUEST, "--format", "json"), REPO_ROOT, fv.subprocess.run
    )
    if code != 0 or not sta or sta.get("status") != "ok":
        print(f"FAIL  klt sta exit {code}: {stderr[-fv.STDERR_TAIL:]}")
        return 1
    written = {c["corner"]: REPO_ROOT / c["sdf"]["path"] for c in sta["corners"]}
    expected = {corner for corner, _ in CORNERS.values()}
    if set(written) != expected:
        print(f"FAIL  klt sta wrote corners {sorted(written)}, expected {sorted(expected)}")
        return 1
    if args.write_record:
        for corner, path in written.items():
            shutil.copy(path, REPO_ROOT / sdf_path(corner))

    checks, reports = [], {}
    for name, (corner, _) in CORNERS.items():
        if args.write_record:
            code, report, stderr = klt_sim(pin, sim_request(name), WORK / name)
        else:
            request = write_request(sim_request(name), written[corner], WORK / f"{name}-request")
            code, report, stderr = klt_sim(pin, request, WORK / name, "--base-dir", str(PAR))
        reports[name] = report
        checks.append(run_check(name, code, report, stderr))

    control = WORK.parent / "sdf-control"
    shutil.rmtree(control, ignore_errors=True)
    control.mkdir(parents=True)
    text, entries = corrupt_delays(written[CORNERS["slow"][0]].read_text(encoding="utf-8"))
    (control / "corrupt.sdf").write_text(text, encoding="utf-8")
    request = write_request(sim_request("slow"), control / "corrupt.sdf", control)
    code, report, stderr = klt_sim(pin, request, control / "out", "--base-dir", str(PAR))
    checks.append(control_check(code, report, entries, stderr))

    for check in checks:
        print(f"  {'PASS' if check['pass'] else 'FAIL'}  {check['name']}: {check['detail']}")
    ok = all(check["pass"] for check in checks)
    if ok and args.write_record:
        fv.write_envelope(sta, REPO_ROOT / STA_REPORT)
        for name, report in reports.items():
            fv.write_envelope(report, REPO_ROOT / report_path(name))
        bound = [NETLIST, STA_REQUEST, STA_REPORT, *DESIGN_INPUTS, *BENCH_INPUTS]
        bound += [sim_request(name) for name in CORNERS] + [report_path(name) for name in CORNERS]
        bound += [sdf_path(corner) for corner, _ in CORNERS.values()]
        record = {
            "schema": SCHEMA,
            "klt_install": pin,
            "bound_files": {rel: sha256(REPO_ROOT / rel) for rel in sorted(bound)},
            "cases": applicable_cases()[0],
            "not_applicable": applicable_cases()[1],
            "checks": checks,
        }
        fv.write_envelope(record, REPO_ROOT / RECORD)
    print(f"RESULT: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

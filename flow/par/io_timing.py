#!/usr/bin/env python3
"""Input and output timing of the routed ``trng_digital`` (issue #128).

From the repository root (PDK ``ihp-sg13g2`` 0.3.0 and ``openroad`` on
``PATH``; a few minutes)::

    python3 flow/par/io_timing.py              # run and rewrite flow/par/io/
    python3 flow/par/io_timing.py --check      # no tools: judge the record

Every run is a ``klt sta`` request on the committed routed DEF and SPEF with a
propagated 125 ns clock, at the pinned ``klt`` (``layout/toolchain.json``).
Times are in ns after the rising edge at the ``clk`` port.

============ ===============================================================
run          what it applies
============ ===============================================================
internal     no I/O delay: register-to-register checks only
budget       the assumed budgets below on every synchronous port
probe-in     every synchronous input at 0, outputs free: register limits
probe-out    every output budget 0, inputs free: clock-to-output
thru-<port>  one input alone, to find and time its input-to-output paths
edge-*       the derived register limits applied, and 0.01 ns beyond them
control      the budgets with every input min arrival set to 0, fast corner
============ ===============================================================

The limits come from the probes, never from the budgets: a path's slack moves
one for one with the arrival applied to its port, so with arrival 0 the latest
safe arrival is the setup slack and the earliest safe change is minus the hold
slack. The ``edge-*`` runs check that reading. Standard library only.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PAR = "flow/par"
IO = f"{PAR}/io"
DEF = f"{PAR}/route/trng_digital.def"
SPEF = f"{PAR}/route/trng_digital_route.spef"
NETLIST = f"{PAR}/route/trng_digital.v"
SUMMARY = "summary.json"
CORNERS = ("typ_1p20V_25C", "slow_1p08V_125C", "fast_1p32V_m40C")
FAST = "fast_1p32V_m40C"
PERIOD_NS = 125.0
CLOCK = "clk"

#: Asynchronous inputs cut from timing, with the reason.
ASYNC = {
    "rst_n": "asynchronous reset (flop RESET_B pins); no clk relation is "
    "specified, so recovery and removal are not checked",
}
#: Inputs a host drives, and inputs the analog partition drives.
HOST_IN = ("enable", "clear_fault", "test_req", "data_ready")
PARTITION_IN = ("raw_in", "ring_in[0]", "ring_in[1]", "ring_in[2]")
INPUTS = HOST_IN + PARTITION_IN
OUTPUTS = (
    "raw_bit",
    "raw_valid",
    *(f"data[{i}]" for i in range(32)),
    "data_valid",
    "fault",
    *(f"fault_src[{i}]" for i in range(3)),
    *(f"trip_count[{i}]" for i in range(16)),
)

# ASSUMED budgets: spec/target-spec.md states loads and slew, no arrival time.
#: Earliest change of a synchronous input: whoever launches it on the same
#: edge takes at least 1 ns (clock-to-output plus wire) to move the pin.
IN_MIN_NS = 1.0
#: Latest arrival: 60 % of the period, which admits a launch on the falling
#: edge (62.5 ns) with 12.5 ns of driver logic and wire after it.
IN_MAX_NS = 75.0
#: What the receiver of an output needs before the next edge: 30 % of the
#: period. It leaves 87.5 ns for this block, beyond IN_MAX_NS so that an
#: input-to-output path still has room.
OUT_EXT_SETUP_NS = 37.5
#: Earliest change of an output: not before the edge that the receiver
#: captures on (a same-edge receiver with zero hold need and zero skew).
OUT_MIN_NS = 0.0

EDGE_NS = 0.01
#: Far enough out that the probed kind of path is the worst one.
THRU_IN_NS = 50.0
# OpenROAD prints slack to five decimals. Allow for rounding in both
# reports and in the delay derived from a probe.
SLACK_TOL_NS = 3e-5
BASE = {
    "clock_port": CLOCK,
    "clock_period_ns": PERIOD_NS,
    "propagated_clock": True,
    "input_transition_ns": 0.75,
    "output_load_pf": 0.05,
}


def _in(ports, min_ns, max_ns) -> dict:
    return {p: {"min_ns": min_ns, "max_ns": max_ns} for p in ports}


def _out(ext_setup_ns: float, earliest_ns: float) -> dict:
    # set_output_delay -max is the external setup need; -min is minus the
    # earliest time the output may change.
    return {p: {"min_ns": -earliest_ns if earliest_ns else 0.0, "max_ns": ext_setup_ns} for p in OUTPUTS}


def request(constraints: dict, corners=CORNERS) -> dict:
    cons = dict(BASE, **constraints)
    if "input_delays" in cons:
        cons["false_path_from"] = list(ASYNC)
    return {
        "schema": "klt.sta.request/1",
        "def": "../route/trng_digital.def",
        "spef": "../route/trng_digital_route.spef",
        "hdl_toplevel": "trng_digital",
        "pdk": {"cell_library": "sg13g2_stdcell", "corners": list(corners)},
        "constraints": cons,
    }


def budget_constraints(in_min: float) -> dict:
    return {
        "input_delays": _in(INPUTS, in_min, IN_MAX_NS),
        "output_delays": _out(OUT_EXT_SETUP_NS, OUT_MIN_NS),
        "report_ports": [*INPUTS, *OUTPUTS],
        "report_path_stages": True,
        "max_violating_endpoints": 300,
    }


def first_requests() -> dict[str, dict]:
    out = {
        "internal": request({"report_path_stages": True}),
        "budget": request(budget_constraints(IN_MIN_NS)),
        "control": request(budget_constraints(0.0), corners=(FAST,)),
        "probe-in": request({"input_delays": _in(INPUTS, 0.0, 0.0), "report_ports": list(INPUTS)}),
        "probe-out": request({"output_delays": _out(0.0, 0.0), "report_ports": list(OUTPUTS)}),
    }
    for port in INPUTS:
        out[f"thru-{slug(port)}"] = request({
            "input_delays": _in((port,), -THRU_IN_NS, THRU_IN_NS),
            "output_delays": _out(0.0, 0.0),
            "report_ports": list(OUTPUTS),
        })
    return out


def edge_requests(earliest: float, latest: float) -> dict[str, dict]:
    """The register limits applied (outputs free), and just past them."""
    extra = {"report_path_stages": True, "max_violating_endpoints": 300}
    return {
        name: request(dict(extra, input_delays=_in(INPUTS, lo, hi)))
        for name, lo, hi in (
            ("edge-inside", round(earliest + EDGE_NS, 3), round(latest - EDGE_NS, 3)),
            ("edge-outside", round(earliest - EDGE_NS, 3), round(latest + EDGE_NS, 3)),
        )
    }


def slug(port: str) -> str:
    return re.sub(r"\[(\d+)\]", r"_\1", port)


# --- reading the reports ----------------------------------------------------


def corner_map(report: dict) -> dict[str, dict]:
    return {c["corner"]: c for c in report["corners"]}


def _path(corner: dict, port: str, side: str) -> dict:
    rec = corner["port_paths"][port][side]
    if rec["status"] not in ("ok", "no_paths"):
        raise ValueError(f"{corner['corner']} {port} {side}: {rec['status']}: {rec['reason']}")
    return rec


def _r(value: float) -> float:
    return round(value, 5) + 0.0


def _opt(value: float | None, fn) -> float | None:
    return None if value is None else _r(fn(value))


def register_limits(probe_in: dict) -> dict:
    out = {}
    for name, corner in corner_map(probe_in).items():
        ports = {}
        for port in INPUTS:
            setup, hold = _path(corner, port, "setup"), _path(corner, port, "hold")
            ports[port] = {
                "earliest_change_ns": _r(-hold["slack_ns"]),
                "hold_endpoint": hold["endpoint"],
                "latest_arrival_ns": _r(setup["slack_ns"]),
                "setup_endpoint": setup["endpoint"],
            }
        early = max(INPUTS, key=lambda p: ports[p]["earliest_change_ns"])
        late = min(INPUTS, key=lambda p: ports[p]["latest_arrival_ns"])
        out[name] = {
            "earliest_change_ns": ports[early]["earliest_change_ns"],
            "earliest_limited_by": f"{early} -> {ports[early]['hold_endpoint']}",
            "latest_arrival_ns": ports[late]["latest_arrival_ns"],
            "latest_limited_by": f"{late} -> {ports[late]['setup_endpoint']}",
            "ports": ports,
        }
    return out


def clock_to_output(probe_out: dict) -> dict:
    """Register-launched output change window per port and corner."""
    out = {}
    for name, corner in corner_map(probe_out).items():
        ports = {}
        for port in OUTPUTS:
            setup, hold = _path(corner, port, "setup"), _path(corner, port, "hold")
            # null: no register launches onto this port (a pure feed-through).
            ports[port] = {
                "min_ns": _opt(hold["slack_ns"], lambda v: v),
                "min_from": hold["startpoint"],
                "max_ns": _opt(setup["slack_ns"], lambda v: PERIOD_NS - v),
                "max_from": setup["startpoint"],
            }
        out[name] = ports
    return out


def input_to_output(thru: dict[str, dict]) -> dict:
    """Combinational delay of every input-to-output path, per corner."""
    out: dict[str, dict] = {name: {} for name in CORNERS}
    for port, report in thru.items():
        for name, corner in corner_map(report).items():
            for output in OUTPUTS:
                setup, hold = _path(corner, output, "setup"), _path(corner, output, "hold")
                for path in (setup, hold):
                    source = path["startpoint"]
                    if source in INPUTS and source != port:
                        raise ValueError(f"{name} thru-{slug(port)}: unexpected input {source} -> {output}")
                pair = {}
                if setup["startpoint"] == port:
                    pair["max_ns"] = _r(PERIOD_NS - setup["slack_ns"] - THRU_IN_NS)
                if hold["startpoint"] == port:
                    pair["min_ns"] = _r(hold["slack_ns"] + THRU_IN_NS)
                if pair:
                    if len(pair) != 2:
                        raise ValueError(f"{name} {port} -> {output}: one side only: {pair}")
                    out[name][f"{port} -> {output}"] = pair
    return out


def violations(report: dict) -> dict:
    return {
        name: {
            "setup_wns_ns": c["worst_slack_ns"],
            "hold_wns_ns": c["worst_hold_slack_ns"],
            "setup_violations": c["setup_violation_count"],
            "hold_violations": c["hold_violation_count"],
        }
        for name, c in corner_map(report).items()
    }


def port_slacks(report: dict) -> dict:
    return {
        name: {
            port: {side + "_slack_ns": _path(c, port, side).get("slack_ns") for side in ("setup", "hold")}
            for port in c["port_paths"]
        }
        for name, c in corner_map(report).items()
    }


def host_window(limits: dict) -> dict:
    earliest = max(CORNERS, key=lambda c: limits[c]["earliest_change_ns"])
    latest = min(CORNERS, key=lambda c: limits[c]["latest_arrival_ns"])
    return {
        "earliest_change_ns": limits[earliest]["earliest_change_ns"],
        "earliest_corner": earliest,
        "earliest_limited_by": limits[earliest]["earliest_limited_by"],
        "latest_arrival_ns": limits[latest]["latest_arrival_ns"],
        "latest_corner": latest,
        "latest_limited_by": limits[latest]["latest_limited_by"],
    }


def summarize(reports: dict[str, dict]) -> dict:
    limits = register_limits(reports["probe-in"])
    thru = input_to_output({p: reports[f"thru-{slug(p)}"] for p in INPUTS})
    return {
        "schema": "trng.io_timing/1",
        "period_ns": PERIOD_NS,
        "assumed_budgets_ns": {
            "input_min_arrival": IN_MIN_NS,
            "input_max_arrival": IN_MAX_NS,
            "output_external_setup": OUT_EXT_SETUP_NS,
            "output_latest_change": PERIOD_NS - OUT_EXT_SETUP_NS,
            "output_earliest_change": OUT_MIN_NS,
        },
        "coverage": {
            "clock": [CLOCK],
            "asynchronous_excluded": ASYNC,
            "host_inputs": list(HOST_IN),
            "partition_inputs": list(PARTITION_IN),
            "outputs": list(OUTPUTS),
        },
        "host_register_window": host_window(limits),
        "register_limits": limits,
        "clock_to_output": clock_to_output(reports["probe-out"]),
        "input_to_output": thru,
        "results": {n: violations(reports[n]) for n in ("internal", "budget", "control", "edge-inside", "edge-outside")},
        "port_slacks": {n: port_slacks(reports[n]) for n in ("budget", "control")},
    }


# --- judging the committed record -------------------------------------------


def sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def netlist_ports(root: Path) -> dict[str, str]:
    """``{port bit: direction}`` of the routed netlist's top."""
    text = (root / NETLIST).read_text(encoding="utf-8")
    ports = {}
    for direction, msb, lsb, name in re.findall(
        r"^\s*(input|output)\s+(?:\[(\d+):(\d+)\]\s+)?(\w+);", text, re.M
    ):
        if msb:
            for i in range(int(lsb), int(msb) + 1):
                ports[f"{name}[{i}]"] = direction
        else:
            ports[name] = direction
    return ports


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def all_requests(summary_window: dict) -> dict[str, dict]:
    w = summary_window
    return {**first_requests(), **edge_requests(w["earliest_change_ns"], w["latest_arrival_ns"])}


def budget_port_problems(name: str, reports: dict, constraints: dict, thru: dict) -> list[str]:
    """Reapply I/O delays to all probe paths and compare the worst path at each port."""
    problems: list[str] = []
    probe_in = corner_map(reports["probe-in"])
    probe_out = corner_map(reports["probe-out"])
    for corner, measured in corner_map(reports[name]).items():
        for side, bound, sign in (("setup", "max_ns", -1), ("hold", "min_ns", 1)):
            # A later arrival consumes setup slack and adds hold slack.
            input_delay = {p: d[bound] for p, d in constraints["input_delays"].items()}
            output_delay = {p: d[bound] for p, d in constraints["output_delays"].items()}
            candidates = {p: [] for p in (*INPUTS, *OUTPUTS)}
            for ports, probe, delay in (
                (INPUTS, probe_in[corner], input_delay),
                (OUTPUTS, probe_out[corner], output_delay),
            ):
                for port in ports:
                    path = _path(probe, port, side)
                    if path["status"] == "ok":
                        candidates[port].append(path["slack_ns"] + sign * delay[port])

            # The feed-through slack competes with register slack at both ends.
            feedthrough = {}
            for pair, delays in thru[corner].items():
                source, sink = pair.split(" -> ")
                base = PERIOD_NS - delays[bound] if side == "setup" else delays[bound]
                slack = base + sign * (input_delay[source] + output_delay[sink])
                feedthrough[source, sink] = slack
                candidates[source].append(slack)
                candidates[sink].append(slack)

            for port, slacks in candidates.items():
                path = _path(measured, port, side)
                label = f"{name} {corner}: {port}"
                if path["status"] != "ok":
                    problems.append(f"{label} has no {side} path")
                    continue
                start, end = path["startpoint"], path["endpoint"]
                actual = path["slack_ns"]
                if start in INPUTS and end in OUTPUTS:
                    expected = feedthrough.get((start, end))
                    if expected is None or not math.isclose(actual, expected, abs_tol=SLACK_TOL_NS, rel_tol=0):
                        problems.append(f"{label}: {side} feed-through {start} -> {end} disagrees with probe")
                        continue
                expected = min(slacks, default=None)
                if expected is None or not math.isclose(actual, expected, abs_tol=SLACK_TOL_NS, rel_tol=0):
                    problems.append(f"{label}: {side} slack {actual} disagrees with probe slack {expected}")
    return problems


@contextmanager
def record_lock(io: Path, mode: int):
    """Serialize publication with other writers and readers of the record."""
    fd = os.open(io, os.O_RDONLY)
    try:
        fcntl.flock(fd, mode)
        yield
    finally:
        os.close(fd)


def record_problems(root: Path = ROOT, *, io: Path | None = None) -> list[str]:
    io = root / IO if io is None else io
    try:
        with record_lock(io, fcntl.LOCK_SH):
            return _record_problems(root, io)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [f"record unreadable: {type(exc).__name__}: {exc}"]


def _record_problems(root: Path, io: Path) -> list[str]:
    problems: list[str] = []
    summary = _load(io / SUMMARY)
    wanted = all_requests(summary["host_register_window"])
    ports = netlist_ports(root)
    listed = {CLOCK: "input", **{p: "input" for p in (*ASYNC, *INPUTS)}, **{p: "output" for p in OUTPUTS}}
    if ports != listed:
        problems.append(f"coverage: netlist ports differ: {sorted(set(ports.items()) ^ set(listed.items()))}")
    pin = _load(root / "layout/toolchain.json")["klt_last_verified_commit"]
    def_hash, spef_hash = sha256(root / DEF), sha256(root / SPEF)
    reports = {}
    for name, want in wanted.items():
        if _load(io / f"request-{name}.json") != want:
            problems.append(f"{name}: request differs from io_timing.py")
        r = reports[name] = _load(io / f"{name}.json")
        if summary["sha256"].get(f"{name}.json") != sha256(io / f"{name}.json"):
            problems.append(f"{name}: report has changed since the run")
        if summary["sha256"].get(f"request-{name}.json") != sha256(io / f"request-{name}.json"):
            problems.append(f"{name}: request has changed since the run")
        if r["provenance"]["input"]["content_hash"] != def_hash:
            problems.append(f"{name}: not timed on the committed DEF")
        if r["spef_content_hash"] != spef_hash:
            problems.append(f"{name}: not timed on the committed SPEF")
        if r["provenance"]["klt_git_commit"] != pin:
            problems.append(f"{name}: not run with the pinned klt")
        if r["status"] != "ok" or r["clock_mode"] != "propagated":
            problems.append(f"{name}: status/clock mode")
        clock = want["constraints"]
        if r["clock_targets"]["clocks"] != [{"port": clock["clock_port"], "period_ns": clock["clock_period_ns"]}]:
            problems.append(f"{name}: reported clock target/period differs from request")
        if [c["corner"] for c in r["corners"]] != want["pdk"]["corners"]:
            problems.append(f"{name}: corners")
        for c in r["corners"]:
            label = f"{name} {c['corner']}"
            if c["spef_annotation"]["annotation_complete"] is not True:
                problems.append(f"{label}: SPEF annotation incomplete")
            coverage = c["constraint_completeness"]
            unclocked = coverage["unclocked_registers"]
            if unclocked["status"] != "ok" or unclocked["count"] != 0:
                problems.append(f"{label}: register clock coverage incomplete")
            if name in ("budget", "control"):
                endpoints = coverage["unconstrained_endpoints"]
                if coverage["status"] != "complete" or endpoints["status"] != "ok" or endpoints["count"] != 0:
                    problems.append(f"{label}: endpoint constraint coverage incomplete")
    if problems:
        return problems

    fresh = summarize(reports)
    for key, value in fresh.items():
        if summary.get(key) != value:
            problems.append(f"summary: {key} does not follow from the reports")
    for name in ("budget", "control"):
        problems.extend(budget_port_problems(name, reports, wanted[name]["constraints"], fresh["input_to_output"]))

    inside, outside = fresh["results"]["edge-inside"], fresh["results"]["edge-outside"]
    window = fresh["host_register_window"]
    if any(v["setup_violations"] or v["hold_violations"] for v in inside.values()):
        problems.append("edge: the derived window itself violates")
    if not outside[window["earliest_corner"]]["hold_violations"]:
        problems.append("edge: no hold violation past the earliest bound")
    if not outside[window["latest_corner"]]["setup_violations"]:
        problems.append("edge: no setup violation past the latest bound")
    return problems


# --- running -----------------------------------------------------------------


def run(root: Path = ROOT) -> None:
    pin = _load(root / "layout/toolchain.json")["klt_install"]
    env = dict(os.environ)

    def klt(args: list[str]) -> str:
        print("+ klt", " ".join(args), file=sys.stderr, flush=True)
        done = subprocess.run(
            ["uvx", "--from", pin, "klt", *args], cwd=root, env=env, stdout=subprocess.PIPE, text=True
        )
        if done.returncode != 0:
            sys.stderr.write(done.stdout[-4000:])
            raise SystemExit(f"klt {args[0]} exited {done.returncode}")
        return done.stdout

    if not env.get("PDK_ROOT"):
        env["PDK_ROOT"] = json.loads(klt(["pdk", "find", "--pdk", "ihp-sg13g2", "--format", "json"]))["root"]

    reports: dict[str, dict] = {}

    def sta(staged: Path, name: str, req: dict) -> None:
        req_path = staged / f"request-{name}.json"
        req_path.write_text(json.dumps(req, indent=2) + "\n")
        text = klt(["sta", str(req_path.relative_to(root)), "--format", "json"])
        # Host paths only: repository paths become repo-relative.
        text = text.replace(str(root) + "/", "").replace(env["PDK_ROOT"], "$PDK_ROOT")
        reports[name] = json.loads(text)
        (staged / f"{name}.json").write_text(text if text.endswith("\n") else text + "\n")

    # Use a sibling of io/ so the request's ../route paths still resolve.
    with tempfile.TemporaryDirectory(dir=root / PAR, prefix=".io-") as temp:
        staged = Path(temp)
        for name, req in first_requests().items():
            sta(staged, name, req)
        window = host_window(register_limits(reports["probe-in"]))
        for name, req in edge_requests(window["earliest_change_ns"], window["latest_arrival_ns"]).items():
            sta(staged, name, req)

        files = write_summary(reports, staged)
        problems = record_problems(root, io=staged)
        if problems:
            raise SystemExit("New I/O timing record failed validation:\n" + "\n".join(problems))
        publish(staged, root / IO, files)


def write_summary(reports: dict[str, dict], io: Path) -> list[str]:
    summary = summarize(reports)
    files = sorted(f"{prefix}{name}.json" for name in reports for prefix in ("", "request-"))
    summary["sha256"] = {name: sha256(io / name) for name in files}
    (io / SUMMARY).write_text(json.dumps(summary, indent=1) + "\n")
    return [*files, SUMMARY]


def publish(staged: Path, io: Path, files: list[str]) -> None:
    """Replace the generated files and restore the previous ones on error."""
    io.mkdir(exist_ok=True)
    previous = staged / "previous"
    previous.mkdir()
    with record_lock(io, fcntl.LOCK_EX):
        backed_up = set()
        for name in files:
            target = io / name
            if target.exists() or target.is_symlink():
                os.link(target, previous / name, follow_symlinks=False)
                backed_up.add(name)

        try:
            for name in files:
                (staged / name).replace(io / name)
        except BaseException:
            for name in reversed(files):
                # A file still in staging never replaced its destination.
                if (staged / name).exists():
                    continue
                if name in backed_up:
                    (previous / name).replace(io / name)
                else:
                    (io / name).unlink()
            raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="judge the committed record; no tools")
    if not parser.parse_args(argv).check:
        run()
    problems = record_problems()
    for problem in problems:
        print(problem)
    print(f"flow/par/io record: {'FAIL' if problems else 'ok'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

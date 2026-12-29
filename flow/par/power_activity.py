#!/usr/bin/env python3
"""Power of the routed ``trng_digital`` from simulated switching activity (issue #132).

From the repository root (PDK ``ihp-sg13g2`` 0.3.0, an ``openroad`` and an
Icarus 13.0 on ``PATH``; a few minutes)::

    python3 flow/par/power_activity.py            # run and rewrite flow/par/power/
    python3 flow/par/power_activity.py --check    # no tools: judge the record
    python3 flow/par/power_activity.py --stage    # write the generated inputs for replay

Nominal digital-only characterization at the committed bench parameters
(``N = 3``, ``K = 4``, ``C_LIVE = 1076`` per ring): no whole-block ``PWR``
verdict (``flow/README.md``, "Power from simulated switching activity").

1. ``klt functional-verification`` runs ``flow/par/power_activity_bench.v``
   on ``route/trng_digital.v`` with the committed slow-corner SDF annotated
   (``bench.dut``), fed the first 4096 samples of the digital bench's vector
   stream with ``data_ready`` high. A monitor generated from the netlist
   counts every toggle of every net of the DUT over ``WINDOW_CYCLES`` clock
   edges from the edge that accepts the first conditioned word, and samples
   every net once per cycle. The words the DUT transfers are checked against
   the normative model.
2. ``klt sta`` times the committed routed DEF and SPEF at
   ``typ_1p20V_25C`` with a 125 ns clock and 50 fF on every output, with the
   per-pin activity of every matched net (``constraints.power_activity_pins``):
   the simulation's toggles per cycle and duty on every pin of the net.
3. Controls on the same route, loads and Liberty: the quiescent stimulus
   (enable low, inputs low, the same window edges) must switch less; the
   nominal activity at twice the clock rate must switch more; the engine's
   default activity is reported for reference; zeroing the activity on the
   clock tree's pins must change nothing (the engine takes a clock net's
   activity from the clock, which the simulation confirms).

The per-run switching power is also summed by hand from the same toggles,
the SPEF capacitances and the Liberty pin capacitances, as a check that the
engine ingested the activity. Standard library only.
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "verification"), str(ROOT / "sim")]

import digital_model as dm  # noqa: E402
import functional_verification as fv  # noqa: E402
import gate_level  # noqa: E402

PAR = "flow/par"
POWER = f"{PAR}/power"
#: ``--stage``'s replay directory. It and each run's ``.power-*`` directory
#: sit beside ``power/``, so a request's relative paths resolve from either.
REPLAY = f"{PAR}/.power-replay"
DEF = f"{PAR}/route/trng_digital.def"
SPEF = f"{PAR}/route/trng_digital_route.spef"
NETLIST = f"{PAR}/route/trng_digital.v"
SDF = f"{PAR}/route/trng_digital.slow_1p08V_125C.sdf"
BENCH = f"{PAR}/power_activity_bench.v"
DIGITAL_BENCH = "verification/digital/trng_digital_bench.v"
MONITOR = "activity_monitor.v"
LIBERTY = "libs.ref/sg13g2_stdcell/lib/sg13g2_stdcell_typ_1p20V_25C.lib"
SUMMARY = "summary.json"
SCHEMA = "trng.power_activity/1"
NETS_SCHEMA = "trng.power_activity_nets/1"
#: The PWR row's digital deck, and the committed request's clock and loads.
CORNER = "typ_1p20V_25C"
PERIOD_NS = 125.0
OUTPUT_LOAD_PF = 0.05
INPUT_TRANSITION_NS = 0.75
SDF_CORNER = "slow_1p08V_125C"
SDF_TRIPLET = "max"
#: Window and stimulus (``power_activity_bench.v``): the clock starts low,
#: the reset is released at the fourth falling edge, and the next rising
#: edge, edge 0, is the first enabled sample.
WINDOW_CYCLES = 2048
SAMPLES = 4096
EDGE0_NS = 62.5 + 4 * PERIOD_NS
#: How often the monitor samples each net per cycle, for its duty.
SAMPLES_PER_CYCLE = 2
N, K, W, C_RCT, C_APT, C_LIVE = 3, 4, 1024, 87, 828, (1076, 1076, 1076)
#: The power runs: the activity capture each reads (``None``: the engine's
#: own default) and its clock period in ns.
STA_RUNS = {
    "nominal": ("nominal", PERIOD_NS),
    "quiescent": ("quiescent", PERIOD_NS),
    "clock2x": ("nominal", PERIOD_NS / 2),
    "default": (None, PERIOD_NS),
    "clockzero": ("nominal", PERIOD_NS),
}
#: What the Liberty deck says about the supply (``nom_voltage``).
VDD_V = 1.2
#: Attempts at a power run whose report names no engine: ``klt`` gives
#: ``openroad -version`` five seconds, which a loaded host can exceed.
STA_ATTEMPTS = 8
#: Switching power summed by hand must land within this fraction of the engine's.
HAND_TOLERANCE = 0.03
PASS_MARKER = "POWER_ACTIVITY_PASS"
FAIL_MARKER = "POWER_ACTIVITY_FAIL"
POWER_NETS = ("VDD", "VSS")
#: Repository files the record binds: a change to any of them is a new record.
INPUTS = (
    DEF,
    SPEF,
    NETLIST,
    SDF,
    BENCH,
    DIGITAL_BENCH,
    "verification/digital_model.py",
    "verification/functional_verification.py",
    "verification/gate_level.py",
    "layout/toolchain.json",
    "flow/par/power_activity.py",
)

OUTPUTS = (
    "raw_bit",
    "raw_valid",
    *(f"data[{i}]" for i in range(32)),
    "data_valid",
    "fault",
    *(f"fault_src[{i}]" for i in range(3)),
    *(f"trip_count[{i}]" for i in range(16)),
)


# --- the routed netlist -------------------------------------------------------


@dataclass
class Net:
    """One net bit of the routed netlist as the DEF and SPEF name it."""

    name: str  # ``live_run[0][3]``, ``u_conditioner/net105``
    ref: str  # the Verilog reference below ``bench.dut``
    pins: list[str] = field(default_factory=list)  # ``instance/PIN``, netlist order
    driver: str | None = None  # the output pin driving it, if any
    source: str = ""  # where the monitor reads it: the driving pin, or the net
    port: str | None = None  # the top-level port bit on it, if any
    direction: str | None = None  # of that port
    clock: bool = False


@dataclass
class Netlist:
    nets: dict[str, Net]
    cells: dict[str, str]  # instance -> cell type
    aliases: dict[str, str]  # ``assign a = b``: a is the net b
    instances: dict[str, list[tuple[str, str]]]  # instance -> [(pin, net)]


def _tokens(text: str):
    """Verilog tokens: ``(id, name)`` plain or escaped, ``(idx, n)`` and ``(c, c)``."""
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
        elif c == "\\":
            j = i + 1
            while j < n and not text[j].isspace():
                j += 1
            yield ("id", text[i + 1 : j])
            i = j
        elif c.isalpha() or c == "_":
            j = i
            while j < n and (text[j].isalnum() or text[j] in "_$"):
                j += 1
            yield ("id", text[i:j])
            i = j
        elif c == "[":
            j = text.index("]", i)
            yield ("idx", text[i + 1 : j])
            i = j + 1
        elif text.startswith("//", i):
            i = text.index("\n", i)
        else:
            yield (c, c)
            i += 1


def verilog_ref(name: str, bit: int | None = None) -> str:
    """The Verilog reference to the net bit ``name``[``bit``]: an escaped
    identifier keeps its terminating space before a bit-select."""
    select = f"[{bit}]" if bit is not None else ""
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", name):
        return name + select
    return "\\" + name + " " + select


def _bits(msb: int | None, lsb: int | None) -> list[int | None]:
    if msb is None:
        return [None]
    return list(range(lsb, msb + 1)) if msb >= lsb else list(range(msb, lsb + 1))


def parse_netlist(text: str, liberty: dict[tuple[str, str], str]) -> Netlist:
    """Every net bit the netlist names, its pins, its driver and the clock
    tree. ``liberty`` maps ``(cell, pin)`` to the pin's direction."""
    tokens = list(_tokens(text))
    stop = tokens.index((";", ";"))  # the module header's port list
    nets: dict[str, Net] = {}
    cells: dict[str, str] = {}
    aliases: dict[str, str] = {}
    instances: dict[str, list[tuple[str, str]]] = {}

    def net(name: str, bit: int | None) -> Net:
        key = name + (f"[{bit}]" if bit is not None else "")
        return nets.setdefault(key, Net(key, verilog_ref(name, bit)))

    def net_expr(toks, at):
        bit = int(toks[at + 1][1]) if toks[at + 1][0] == "idx" else None
        return net(toks[at][1], bit)

    at = stop + 1
    while at < len(tokens):
        end = next((i for i in range(at, len(tokens)) if tokens[i] == (";", ";")), len(tokens))
        toks = tokens[at:end]
        at = end + 1
        if not toks or toks[0][0] != "id":
            continue
        word = toks[0][1]
        if word in ("input", "output", "inout", "wire", "reg"):
            msb = lsb = None
            k = 1
            if k < len(toks) and toks[k][0] == "idx":
                msb, lsb = (int(v) for v in toks[k][1].split(":"))
                k += 1
            while k < len(toks) and toks[k][0] == "id":
                for bit in _bits(msb, lsb):
                    n = net(toks[k][1], bit)
                    if word != "wire":
                        n.port, n.direction = n.name, word
                k += 2  # the name and its comma
        elif word == "assign":
            if len(toks) == 4 and toks[2] == ("=", "="):
                aliases[toks[1][1]] = toks[3][1]
        elif len(toks) >= 5 and toks[2] == ("(", "("):
            cell, instance = word, toks[1][1]
            cells[instance] = cell
            k = 3
            while k < len(toks) and toks[k] == (".", "."):
                if toks[k + 2] != ("(", "("):
                    break
                pin = toks[k + 1][1]
                n = net_expr(toks, k + 3)
                n.pins.append(f"{instance}/{pin}")
                instances.setdefault(instance, []).append((pin, n.name))
                if liberty.get((cell, pin)) == "output":
                    n.driver = f"{instance}/{pin}"
                    # Read a net at its driver: under ``iverilog -ginterconnect``
                    # a net that also feeds a top-level port is a buffer, not a
                    # signal, and reading it by name aborts vvp 13.0.
                    n.source = verilog_ref(instance) + "." + pin
                k = next((i for i in range(k + 4, len(toks)) if toks[i][0] == "."), len(toks))
    for n in nets.values():
        n.source = n.source or n.ref
    # ``assign raw_valid = enable``: one DEF net carrying two ports.
    for alias, target in aliases.items():
        if alias in nets and target in nets:
            nets[target].port = nets[target].port or nets[alias].port
            nets[target].direction = nets[target].direction or nets[alias].direction
    # The clock tree: ``clk`` and every net a buffer or inverter whose every
    # input is on a clock net drives (a flop's clock pin does not pass it on).
    if "clk" in nets:
        nets["clk"].clock = True
        frontier = ["clk"]
        while frontier:
            for pin in nets[frontier.pop()].pins:
                instance, port = pin.rsplit("/", 1)
                inputs = [net for pin, net in instances.get(instance, []) if liberty.get((cells[instance], pin)) == "input"]
                if inputs and all(nets[net].clock for net in inputs):
                    for n in nets.values():
                        if n.driver is not None and not n.clock and n.driver.rsplit("/", 1)[0] == instance:
                            n.clock = True
                            frontier.append(n.name)
    return Netlist(nets, cells, aliases, instances)


def liberty_pins(text: str) -> dict[tuple[str, str], list]:
    """``{(cell, pin): [direction, capacitance_pf, max_capacitance_pf]}`` from
    a Liberty deck: the scalar ``capacitance``, and the largest of it and of
    the rise and fall capacitances and their ranges, which is the load the
    engine switches."""
    pins: dict[tuple[str, str], list] = {}
    cell = pin = None
    for line in text.splitlines():
        if line.startswith("  cell ("):
            cell, pin = line[8 : line.index(")")].strip(), None
        elif line.startswith("    pin (") and cell:
            pin = line[9 : line.index(")")].strip()
            pins[cell, pin] = ["input", None, 0.0]
        elif line.startswith("  }") or line.startswith("}"):
            cell = pin = None
        elif line.startswith("    }"):
            pin = None
        elif pin is not None:
            values = pins[cell, pin]
            m = re.match(r'      direction\s*:\s*"(\w+)"', line)
            if m:
                values[0] = m.group(1)
            m = re.match(r"      capacitance\s*:\s*([0-9.eE+-]+)\s*;", line)
            if m and values[1] is None:
                values[1] = float(m.group(1))
            m = re.match(r"      (?:rise|fall)_capacitance(?:_range\s*\([^,]+,|\s*:)\s*([0-9.eE+-]+)", line)
            if m:
                values[2] = max(values[2], float(m.group(1)))
    for values in pins.values():
        if values[1] is not None:
            values[2] = max(values[2], values[1])
    return pins


def spef_nets(text: str) -> dict[str, float]:
    """``{net: total capacitance_fF}`` of every ``*D_NET`` of a SPEF."""
    out = {}
    for name, cap in re.findall(r"^\*D_NET\s+(\S+)\s+([0-9.]+)", text, re.M):
        out[name.replace("\\[", "[").replace("\\]", "]")] = float(cap)
    return out


def watched_nets(netlist: Netlist) -> list[Net]:
    """The net bits the monitor watches, by name: every bit an instance
    pin, a port or an assign touches."""
    return [net for _, net in sorted(netlist.nets.items()) if net.pins or net.port]


# --- the activity monitor ----------------------------------------------------


def monitor_source(nets: list[Net]) -> str:
    """The Verilog module that counts toggles and samples every ``bench.dut``
    net while ``window`` is high and writes them when ``done`` rises."""
    lines = [
        "// Generated by flow/par/power_activity.py from flow/par/route/trng_digital.v.",
        "`timescale 1ns/1ps",
        "`default_nettype none",
        "",
        "module trng_digital_activity_monitor (",
        "    output reg         written,",
        "    output reg  [31:0] x_samples,",
        "    input  wire        window,",
        "    input  wire        done",
        ");",
        f"    localparam integer NETS = {len(nets)};",
        "",
        "    reg [31:0] toggles [0:NETS-1];",
        "    reg [31:0] highs   [0:NETS-1];",
        "    integer    k, fd;",
        "    reg [1023:0] path;",
        "",
        "    initial begin",
        "        written = 1'b0; x_samples = 32'd0; fd = 0;",
        "        for (k = 0; k < NETS; k = k + 1) begin toggles[k] = 32'd0; highs[k] = 32'd0; end",
        "        if ($value$plusargs(\"activity=%s\", path)) fd = $fopen(path, \"w\");",
        "    end",
        "",
        "    always @(posedge done) begin",
        "        #1;",
        "        for (k = 0; k < NETS; k = k + 1)",
        "            $fdisplay(fd, \"%0d %0d %0d\", k, toggles[k], highs[k]);",
        "        if (fd != 0) $fclose(fd);",
        "        written <= 1'b1;",
        "    end",
        "",
    ]
    # ``x_samples`` only ever grows: it counts every unknown (X or Z) read in
    # the window, at its opening, on any change and at every sample, so a net
    # that recovers before the window closes still fails the run.
    unknown = [f"(bench.dut.{n.source} !== 1'b0 && bench.dut.{n.source} !== 1'b1)" for n in nets]
    for i, net in enumerate(nets):
        lines.append(f"    always @(bench.dut.{net.source}) if (window) begin")
        lines.append(f"        toggles[{i}] <= toggles[{i}] + 32'd1;")
        lines.append(f"        if {unknown[i]} x_samples = x_samples + 32'd1;")
        lines.append("    end")
    lines += ["", "    // A net already unknown as the window opens.", "    always @(posedge window) begin"]
    lines += [f"        if {u} x_samples = x_samples + 32'd1;" for u in unknown]
    lines += [
        "    end",
        "",
        "    // Sampled a quarter period after each edge, with the DUT settled and the",
        "    // clock tree itself stable: two samples per cycle, so a net that is high",
        "    // for half the cycle reads a duty of one half.",
        "    task sample_nets;",
        "        begin",
    ]
    for i, net in enumerate(nets):
        lines.append(f"            if (bench.dut.{net.source} === 1'b1) highs[{i}] <= highs[{i}] + 32'd1;")
        lines.append(f"            if {unknown[i]} x_samples = x_samples + 32'd1;")
    lines += [
        "        end",
        "    endtask",
        "",
        "    always @(posedge bench.clk) begin",
        f"        #({PERIOD_NS / 4});",
        "        if (window) sample_nets;",
        f"        #({PERIOD_NS / 2});",
        "        if (window) sample_nets;",
        "    end",
        "",
        "endmodule",
        "",
        "`default_nettype wire",
        "",
    ]
    return "\n".join(lines)


# --- requests -----------------------------------------------------------------


def sim_request(run: str, window_start: int | None) -> dict:
    """The ``klt functional-verification`` request of one activity capture."""
    # vvp runs in the output directory's sim_build_icarus/: the files sit
    # one level up, beside the report. The monitor sits beside the request.
    plusargs = [
        "+samples=../samples.hex",
        f"+count={SAMPLES}",
        "+transfers=../transfers.txt",
        "+summary=../summary.txt",
        "+activity=../activity.txt",
    ]
    if run == "quiescent":
        plusargs += ["+quiescent=1", f"+window_start={window_start}"]
    return {
        "schema": "klt.functional_verification.request/1",
        "engine": "icarus",
        "sources": [
            # Relative to the request's directory, one below flow/par/.
            f"../{Path(BENCH).name}",
            f"../../../{DIGITAL_BENCH}",
            "../route/trng_digital.v",
            MONITOR,
            "$PDK_ROOT/ihp-sg13g2/libs.ref/sg13g2_stdcell/verilog/sg13g2_udp.v",
        ],
        "hdl_toplevel": "trng_digital",
        "pdk": {"variant": "ihp-sg13g2", "cell_library": "sg13g2_stdcell"},
        "testbench": {
            "verilog_top": "trng_digital_power_bench",
            "pass_marker": PASS_MARKER,
            "fail_marker": FAIL_MARKER,
            "dut_instance": "trng_digital_power_bench.bench.dut",
            "plusargs": plusargs,
        },
        "options": {
            "coverage": False,
            "defines": {"TRNG_DUT_NETLIST": None},
            "sdf": {"file": "../route/trng_digital.slow_1p08V_125C.sdf", "corner": SDF_TRIPLET},
        },
    }


def sta_request(entries: list[dict] | None, period_ns: float) -> dict:
    """The ``klt sta`` request of one power run: the committed route, the PWR
    row's deck, clock and loads, and the per-pin activity ``entries``."""
    constraints = {
        "clock_port": "clk",
        "clock_period_ns": period_ns,
        "propagated_clock": True,
        "input_transition_ns": INPUT_TRANSITION_NS,
        "output_load_pf": OUTPUT_LOAD_PF,
    }
    if entries is not None:
        constraints["power_activity_pins"] = entries
    return {
        "schema": "klt.sta.request/1",
        "def": "../route/trng_digital.def",
        "spef": "../route/trng_digital_route.spef",
        "hdl_toplevel": "trng_digital",
        "pdk": {"cell_library": "sg13g2_stdcell", "corners": [CORNER]},
        "constraints": constraints,
    }


def activity_entries(activity: dict | None, netlist: Netlist, eligible: list[str], *, zero_clock: bool = False) -> list[dict] | None:
    """One ``power_activity_pins`` entry per matched net, in SPEF order, or
    ``None`` for the engine's own default activity."""
    if activity is None:
        return None
    cycles = activity["window"]["cycles"]
    entries = []
    for name in eligible:
        record = activity["nets"].get(name)
        net = netlist.nets.get(name)
        if record is None or net is None or not net.pins:
            continue
        if zero_clock and net.clock:
            entries.append({"pins": net.pins, "activity": 0.0, "duty": 0.5})
        else:
            entries.append({"pins": net.pins, "activity": record[0] / cycles, "duty": record[1] / (cycles * SAMPLES_PER_CYCLE)})
    return entries


def request_bytes(request: dict) -> bytes:
    return (json.dumps(request, indent=2) + "\n").encode()


def request_sha256(request: dict) -> str:
    return "sha256:" + hashlib.sha256(request_bytes(request)).hexdigest()


def canonical_sha256(request: dict) -> str:
    """The digest ``klt`` records as a report's ``provenance.request_sha256``."""
    return hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def breakdown_mw(metrics: dict) -> dict:
    """OpenROAD's metrics file holds watts; the record is in mW."""
    out = {f"{k}_mw": metrics[f"power__{k}__total"] * 1e3 for k in ("switching", "internal", "leakage")}
    out["metrics_total_mw"] = metrics["power__total"] * 1e3
    return out


# --- the summary --------------------------------------------------------------


def power_mw(report: dict, breakdown: dict) -> dict:
    """One power run: the engine's total with the breakdown its metrics
    file holds (the pinned ``klt`` reports only the total)."""
    corner = report["corners"][0]
    basis = corner["power_basis"]
    return {
        "total_mw": corner["estimated_power_mw"],
        "switching_mw": breakdown["switching_mw"],
        "internal_mw": breakdown["internal_mw"],
        "leakage_mw": breakdown["leakage_mw"],
        "metrics_total_mw": breakdown["metrics_total_mw"],
        "activity_source": basis["activity_source"],
        "pin_overrides": (basis.get("pin_overrides") or {}).get("count", 0),
        "period_ns": report["clock_targets"]["clocks"][0]["period_ns"],
    }


def hand_switching_mw(activity: dict, netlist: Netlist, caps: dict[str, float], liberty: dict, period_ns: float) -> dict:
    """``sum of 1/2 C V^2 a f`` over every eligible net an instance drives
    with simulated activity: ``C`` is the SPEF total (wire, ground and
    coupling capacitance), the largest Liberty capacitance of every pin on
    the net (the load the engine switches) and the 50 fF of each output
    port; ``a`` is the simulated toggles per cycle, the clock tree's
    included."""
    total, count = 0.0, 0
    port_driven, no_activity = [], []
    for name, cap in caps.items():
        if name in POWER_NETS:
            continue
        net = netlist.nets.get(name)
        if net is None or net.driver is None:
            port_driven.append(name)  # a primary input drives it: no instance switches it
            continue
        record = activity["nets"].get(name)
        if record is None:
            no_activity.append(name)
            continue
        pins = 0.0
        for pin in net.pins:
            instance, port = pin.rsplit("/", 1)
            pins += liberty.get((netlist.cells[instance], port), [None, None, 0.0])[2]
        load = OUTPUT_LOAD_PF if net.direction == "output" else 0.0
        toggles = record[0] / activity["window"]["cycles"]
        # pF V^2 / ns is mW.
        total += 0.5 * VDD_V * VDD_V * (cap * 1e-3 + pins + load) * toggles / period_ns
        count += 1
    return {"switching_mw": total, "nets": count, "port_driven": port_driven, "no_activity": no_activity}


def output_activity(nominal: dict, netlist: Netlist) -> tuple[dict, list[str]]:
    """Toggles and duty of every output port bit in the nominal window, and
    the bits that never toggle."""
    cycles = nominal["window"]["cycles"]
    outputs = {}
    for port in OUTPUTS:
        name = port if port in nominal["nets"] else netlist.aliases[port]
        toggles, highs = nominal["nets"][name]
        outputs[port] = {"toggles": toggles, "duty": highs / (cycles * SAMPLES_PER_CYCLE), "net": name}
    return outputs, [port for port in OUTPUTS if outputs[port]["toggles"] == 0]


def model_transfers() -> tuple[list[int], list[int]]:
    """The normative model's words and the edge each transfers on under the
    nominal stimulus: every sample enabled, ``data_ready`` high throughout."""
    words = dm.uniform_samples(dm.BENCH_STREAM_SEED, SAMPLES, N)
    model = dm.DigitalPartition(N, W, C_RCT, C_APT, C_LIVE, K)
    transferred, edges = [], []
    for edge, word in enumerate(words):
        view, ok = model.cycle(dm.Inputs.sample(word, N, enable=1, data_ready=1))
        if ok:
            transferred.append(view.data)
            edges.append(edge)
    return transferred, edges


def summarize(
    reports: dict[str, dict],
    breakdowns: dict[str, dict],
    nominal: dict,
    quiescent: dict,
    netlist: Netlist,
    eligible: list[str],
    caps: dict[str, float],
    liberty: dict[tuple[str, str], list],
) -> dict:
    watched = watched_nets(netlist)
    matched = [n for n in eligible if n in nominal["nets"] and netlist.nets[n].pins]
    unmatched = [n for n in eligible if n not in matched]
    clock = [n for n in eligible if n in netlist.nets and netlist.nets[n].clock]
    clock_toggles = sorted({nominal["nets"][n][0] for n in clock if n in nominal["nets"]})
    cycles = nominal["window"]["cycles"]
    outputs, static = output_activity(nominal, netlist)
    power = {name: power_mw(reports[name], breakdowns[name]) for name in STA_RUNS}
    hand = {
        name: hand_switching_mw({"nominal": nominal, "quiescent": quiescent}[source], netlist, caps, liberty, period)
        for name, (source, period) in STA_RUNS.items()
        if source
    }
    for name, value in hand.items():
        value["engine_mw"] = power[name]["switching_mw"]
        value["ratio"] = value["switching_mw"] / value["engine_mw"]
        value["within_tolerance"] = math.isclose(value["switching_mw"], value["engine_mw"], rel_tol=HAND_TOLERANCE)
    words, edges = model_transfers()
    start = nominal["window"]["start_edge"]
    in_window = [w for w, e in zip(words, edges) if start <= e < start + cycles]
    n, q, c, z = (power[k] for k in ("nominal", "quiescent", "clock2x", "clockzero"))
    return {
        "schema": SCHEMA,
        "period_ns": PERIOD_NS,
        "deck": CORNER,
        "output_load_pf": OUTPUT_LOAD_PF,
        "input_transition_ns": INPUT_TRANSITION_NS,
        "stimulus": {
            "samples": f"digital_model.uniform_samples(BENCH_STREAM_SEED={dm.BENCH_STREAM_SEED}, {SAMPLES}, {N}): "
            "the first 4096 samples of the digital bench's vector stream, a healthy source",
            "sample_count": SAMPLES,
            "vector_sha256": nominal["vector_sha256"],
            "data_ready": 1,
            "stall": 0,
            "quiescent": "enable, raw_in and ring_in held low; data_ready high; the nominal window's edges",
        },
        "annotation": nominal["annotation"],
        "window": {
            **nominal["window"],
            "opens_on": "the first rising edge with data_valid and data_ready high",
            "quiescent_start_edge": quiescent["window"]["start_edge"],
            "handshake": nominal["handshake"],
            "quiescent_handshake": quiescent["handshake"],
        },
        "model": {
            "words_in_window": in_window,
            "logged_words": len(nominal["transfers"]),
            "match": nominal["transfers"] == words[: len(nominal["transfers"])] and len(nominal["transfers"]) >= len(in_window),
            "first_edge": edges[0],
        },
        "outputs": outputs,
        "static_outputs": static,
        "toggling_outputs": [p for p in OUTPUTS if p not in static],
        "nets": {
            "eligible": len(eligible),
            "watched": len(watched),
            "matched": len(matched),
            "matching_fraction": len(matched) / len(eligible),
            "pins": sum(len(netlist.nets[n].pins) for n in matched),
            "unmatched": unmatched,
            "fallback": "OpenSTA's default activity: propagated from the driving instance's input pins, or the "
            "engine default at a primary input; every unmatched net is listed",
            "not_eligible": sorted(n for n in nominal["nets"] if n not in caps),
            "clock": {
                "nets": clock,
                "simulated_toggles_per_cycle": [t / cycles for t in clock_toggles],
                "simulated_duty": sorted({round(nominal["nets"][n][1] / (cycles * SAMPLES_PER_CYCLE), 6) for n in clock if n in nominal["nets"]}),
                "engine": "the clock definition: a per-pin override on a clock net has no effect (run clockzero)",
            },
        },
        "power": power,
        "controls": {
            "quiescent": {
                "switching_mw": q["switching_mw"],
                "nominal_switching_mw": n["switching_mw"],
                "ratio": q["switching_mw"] / n["switching_mw"],
                "direction": "lower",
                "observed": "lower" if q["switching_mw"] < n["switching_mw"] else "not lower",
            },
            "clock2x": {
                "switching_mw": c["switching_mw"],
                "nominal_switching_mw": n["switching_mw"],
                "ratio": c["switching_mw"] / n["switching_mw"],
                "direction": "higher",
                "observed": "higher" if c["switching_mw"] > n["switching_mw"] else "not higher",
            },
            "clockzero": {
                "total_mw": z["total_mw"],
                "nominal_total_mw": n["total_mw"],
                "direction": "unchanged",
                "observed": "unchanged" if math.isclose(z["total_mw"], n["total_mw"], rel_tol=1e-6) else "changed",
            },
        },
        "hand_switching": hand,
        "liberty": {
            "deck": f"sg13g2_stdcell_{CORNER}",
            "content_hash": reports["nominal"]["corners"][0]["deck"]["content_hash"],
            "pins": {
                cell: {pin: liberty[cell, pin] for (_, pin) in sorted(liberty) if _ == cell}
                for cell in sorted({cell for (cell, _) in liberty})
                if cell in set(netlist.cells.values())
            },
        },
    }


def summarize_from_record(summary: dict, reports: dict, breakdowns: dict, nominal: dict, quiescent: dict, netlist: Netlist, eligible: list[str], caps: dict[str, float]) -> dict:
    """:func:`summarize` over the committed reports and metrics files, with
    the Liberty table the record holds."""
    liberty = {(cell, pin): list(values) for cell, pins in summary["liberty"]["pins"].items() for pin, values in pins.items()}
    return summarize(reports, breakdowns, nominal, quiescent, netlist, eligible, caps, liberty)


def record_files() -> list[str]:
    return sorted(
        [SUMMARY, "activity-nominal.json", "activity-quiescent.json", "sim-nominal.json", "sim-quiescent.json", "request-sim-nominal.json", "request-sim-quiescent.json"]
        + [f"{kind}-{name}.json" for kind in ("sta", "metrics") for name in STA_RUNS]
    )


# --- judging the record --------------------------------------------------------


def sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@contextmanager
def record_lock(power: Path, mode: int):
    """Serialize publication with other writers and readers of the record."""
    fd = os.open(power, os.O_RDONLY)
    try:
        fcntl.flock(fd, mode)
        yield
    finally:
        os.close(fd)


def record_problems(root: Path = ROOT, *, power: Path | None = None, liberty: dict | None = None) -> list[str]:
    power = root / POWER if power is None else power
    try:
        with record_lock(power, fcntl.LOCK_SH):
            return _record_problems(root, power, liberty)
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        return [f"record unreadable: {type(exc).__name__}: {exc}"]


def _record_problems(root: Path, power: Path, liberty: dict | None) -> list[str]:
    problems: list[str] = []
    summary = _load(power / SUMMARY)
    for name in record_files():
        if name != SUMMARY and summary["sha256"].get(name) != sha256(power / name):
            problems.append(f"{name}: has changed since the run")
    for rel in INPUTS:
        if summary["inputs"].get(rel) != sha256(root / rel):
            problems.append(f"{rel}: changed since the run (re-run flow/par/power_activity.py)")
    if problems:
        return problems

    pin = _load(root / "layout/toolchain.json")["klt_last_verified_commit"]
    if liberty is not None:
        if summary["liberty"]["pins"] != liberty_table(liberty, summary):
            problems.append("liberty: the deck's pins differ from the record")
    table = {(cell, p): values[0] for cell, pins in summary["liberty"]["pins"].items() for p, values in pins.items()}
    pins = {(cell, p): values for cell, pins in summary["liberty"]["pins"].items() for p, values in pins.items()}
    netlist = parse_netlist((root / NETLIST).read_text(encoding="utf-8"), table)
    caps = spef_nets((root / SPEF).read_text(encoding="utf-8"))
    eligible = [n for n in caps if n not in POWER_NETS]
    watched = watched_nets(netlist)
    monitor = hashlib.sha256(monitor_source(watched).encode()).hexdigest()

    activities, reports = {}, {}
    start = None
    for run in ("nominal", "quiescent"):
        label = f"sim-{run}"
        report = reports[run] = _load(power / f"{label}.json")
        request = _load(power / f"request-{label}.json")
        expected_request = sim_request(run, start)
        if request != expected_request:
            problems.append(f"{label}: request differs from power_activity.py")
        if report["provenance"]["request_sha256"] != canonical_sha256(expected_request):
            problems.append(f"{label}: the report answers a different request")
        if report.get("status") != "pass" or report["testbench"] != "trng_digital_power_bench":
            problems.append(f"{label}: status {report.get('status')!r}")
        sources = {s["sha256"] for s in report["environment"]["sources"]}
        for rel in (BENCH, DIGITAL_BENCH, NETLIST):
            if sha256(root / rel).removeprefix("sha256:") not in sources:
                problems.append(f"{label}: not run on the committed {rel}")
        if monitor not in sources:
            problems.append(f"{label}: not run with the monitor this netlist generates")
        sdf = report["environment"]["sdf"]
        if sdf.get("annotated") is not True or sdf.get("corner") != SDF_TRIPLET:
            problems.append(f"{label}: SDF not annotated at {SDF_TRIPLET}")
        if sdf["file"]["sha256"] != sha256(root / SDF):
            problems.append(f"{label}: SDF differs from the committed file")
        activity = activities[run] = _load(power / f"activity-{label[4:]}.json")
        if activity["annotation"]["deck"] != SDF_CORNER or activity["annotation"]["sdf"] != sdf["file"]:
            problems.append(f"activity-{label[4:]}: annotation differs from the report")
        if set(activity["nets"]) != {net.name for net in watched}:
            problems.append(f"activity-{label[4:]}: nets differ from the netlist's")
        if activity["annotation"]["dropped"] != {k: v["count"] for k, v in sdf["dropped"].items()}:
            problems.append(f"activity-{label[4:]}: dropped SDF classes differ from the report")
        if start is None:
            start = activity["window"]["start_edge"]

    nominal, quiescent = activities["nominal"], activities["quiescent"]
    breakdowns = {name: breakdown_mw(_load(power / f"metrics-{name}.json")) for name in STA_RUNS}
    for name, (source, period) in STA_RUNS.items():
        entries = activity_entries(activities[source], netlist, eligible, zero_clock=name == "clockzero") if source else None
        report = reports[name] = _load(power / f"sta-{name}.json")
        if summary["requests"][name] != request_sha256(sta_request(entries, period)):
            problems.append(f"sta-{name}: request differs from the activity files")
        corner = report["corners"][0]
        if not report["engine_version"]:
            problems.append(f"sta-{name}: the report names no OpenROAD build")
        if report["status"] != "ok" or report["provenance"]["klt_git_commit"] != pin:
            problems.append(f"sta-{name}: status, or not run with the pinned klt")
        if report["provenance"]["input"]["content_hash"] != sha256(root / DEF) or report["spef_content_hash"] != sha256(root / SPEF):
            problems.append(f"sta-{name}: not on the committed DEF and SPEF")
        if corner["deck"]["name"] != f"sg13g2_stdcell__{CORNER}" or corner["deck"]["content_hash"] != summary["liberty"]["content_hash"]:
            problems.append(f"sta-{name}: not at {CORNER}")
        if report["clock_targets"]["clocks"] != [{"port": "clk", "period_ns": period}] or report["clock_mode"] != "propagated":
            problems.append(f"sta-{name}: clock")
        annotation = corner["spef_annotation"]
        if annotation["annotation_complete"] is not True or annotation["nets_annotated"] != annotation["nets_total"] or annotation["design_nets_annotated"] != annotation["design_nets_total"]:
            problems.append(f"sta-{name}: SPEF annotation incomplete")
        basis = corner["power_basis"]
        if basis["parasitics"] != "spef_annotated" or basis["activity_source"] != ("engine_default" if source is None else "pins"):
            problems.append(f"sta-{name}: power basis")
        expected = [pin for entry in entries or [] for pin in entry["pins"]]
        if basis.get("pin_overrides") != ({"count": len(expected), "pins": expected} if source else None):
            problems.append(f"sta-{name}: the engine's pin overrides differ from the request")
        if corner["estimated_power_mw"] != summary["power"][name]["total_mw"]:
            problems.append(f"sta-{name}: total differs from the record")

    fresh = summarize_from_record(summary, reports, breakdowns, nominal, quiescent, netlist, eligible, caps)
    for key, value in fresh.items():
        if summary.get(key) != value:
            problems.append(f"summary: {key} does not follow from the reports")
    if problems:
        return problems

    window, model, controls = summary["window"], summary["model"], summary["controls"]
    if window["cycles"] < 1024:
        problems.append("window: shorter than 1024 sample periods")
    if window["start_edge"] != model["first_edge"] or not model["match"]:
        problems.append("window: not opened at the model's first accepted word, or the words differ from the model's")
    if window["handshake"]["ready_low_edges"] or window["handshake"]["fault_edges"] or window["handshake"]["trip_edges"]:
        problems.append("window: the consumer withdrew ready, or the block flagged or tripped")
    if window["handshake"]["accepted_words"] != len(model["words_in_window"]) or not model["words_in_window"]:
        problems.append("window: accepted-word count differs from the model's")
    if window["quiescent_start_edge"] != window["start_edge"] or window["quiescent_handshake"]["accepted_words"]:
        problems.append("window: the quiescent run is not the nominal window with no transfers")
    for name, value in summary["hand_switching"].items():
        if not value["within_tolerance"]:
            problems.append(f"hand switching {name}: {value['switching_mw']:.6g} mW vs engine {value['engine_mw']:.6g} mW")
    for name, control in controls.items():
        if control["observed"] != control["direction"]:
            problems.append(f"control {name}: switching power went {control['observed']}, expected {control['direction']}")
    power = summary["power"]
    for name, run in power.items():
        if not math.isclose(run["switching_mw"] + run["internal_mw"] + run["leakage_mw"], run["metrics_total_mw"], rel_tol=1e-5) or not math.isclose(run["metrics_total_mw"], run["total_mw"], abs_tol=5e-5):
            problems.append(f"power {name}: the breakdown does not add up to the engine's total")
    if summary["nets"]["matching_fraction"] < 1:
        problems.append(f"nets: {len(summary['nets']['unmatched'])} eligible nets without simulated activity")
    return problems


def liberty_table(liberty: dict, summary: dict) -> dict:
    cells = set(summary["liberty"]["pins"])
    return {cell: {pin: liberty[cell, pin] for (_, pin) in sorted(liberty) if _ == cell} for cell in sorted(cells)}


# --- running ------------------------------------------------------------------


def run(root: Path = ROOT) -> None:
    power = root / POWER
    power.mkdir(exist_ok=True)
    klt_pin = fv.klt_install(root)
    variant, _ = gate_level.resolve_pdk()
    os.environ["PDK_ROOT"] = str(variant.parent)
    liberty = liberty_pins((variant / LIBERTY).read_text(encoding="utf-8"))
    netlist = parse_netlist((root / NETLIST).read_text(encoding="utf-8"), {k: v[0] for k, v in liberty.items()})
    caps = spef_nets((root / SPEF).read_text(encoding="utf-8"))
    eligible = [n for n in caps if n not in POWER_NETS]
    watched = watched_nets(netlist)

    def klt(args: list[str]) -> tuple[int, dict | None, str]:
        print("+ klt", " ".join(args), file=sys.stderr, flush=True)
        return fv.run_klt(fv.klt_argv(klt_pin, *args), root, subprocess.run)

    # Everything a run reads or writes lives in its own directory until the
    # record validates, so a failed or overlapping run cannot touch the
    # published one. A failed run's directory is left for diagnosis.
    staged = Path(tempfile.mkdtemp(dir=root / PAR, prefix=".power-"))
    here = staged.relative_to(root).as_posix()
    (staged / MONITOR).write_text(monitor_source(watched), encoding="utf-8")
    vectors = staged / "samples.hex"
    vectors.write_text("".join(f"{word:08x}\n" for word in dm.uniform_samples(dm.BENCH_STREAM_SEED, SAMPLES, N)))
    vector_sha256 = sha256(vectors)

    def capture(name: str, window_start: int | None) -> dict:
        (staged / f"request-sim-{name}.json").write_bytes(request_bytes(sim_request(name, window_start)))
        out = staged / name
        out.mkdir()
        shutil.copyfile(vectors, out / "samples.hex")
        code, report, stderr = klt(["functional-verification", f"{here}/request-sim-{name}.json", "-o", str(out), "--format", "json"])
        if code != 0 or not report or report.get("status") != "pass":
            raise SystemExit(f"capture {name}: klt exit {code}: {stderr[-fv.STDERR_TAIL:]}")
        (staged / f"sim-{name}.json").write_text(json.dumps(report, indent=2) + "\n")
        summary = dict(line.split() for line in (out / "summary.txt").read_text().splitlines())
        counts = {int(index): [int(t), int(h)] for index, t, h in (line.split() for line in (out / "activity.txt").read_text().splitlines())}
        sdf = report["environment"]["sdf"]
        start = int(summary["window_start_edge"])
        cycles = int(summary["window_cycles"])
        return {
            "schema": NETS_SCHEMA,
            "run": name,
            "window": {
                "start_edge": start,
                "cycles": cycles,
                "samples_per_cycle": SAMPLES_PER_CYCLE,
                "clock_period_ns": PERIOD_NS,
                "start_ns": EDGE0_NS + PERIOD_NS * start,
                "end_ns": EDGE0_NS + PERIOD_NS * (start + cycles),
            },
            "handshake": {k: int(v) for k, v in summary.items() if k not in ("window_start_edge", "window_cycles")},
            "transfers": [int(word, 16) for word in (out / "transfers.txt").read_text().split()] if (out / "transfers.txt").exists() else [],
            "vector_sha256": vector_sha256,
            "annotation": {
                "sdf": sdf["file"],
                "deck": SDF_CORNER,
                "corner": sdf["corner"],
                "annotated": sdf["annotated"],
                "partial": sdf["partial"],
                "dropped": {k: v["count"] for k, v in sdf["dropped"].items()},
                "timescale": sdf["timescale"],
            },
            "nets": {watched[i].name: counts[i] for i in sorted(counts)},
        }

    nominal = capture("nominal", None)
    quiescent = capture("quiescent", nominal["window"]["start_edge"])
    for activity in (nominal, quiescent):
        (staged / f"activity-{activity['run']}.json").write_text(json.dumps(activity, indent=1, sort_keys=True) + "\n")

    reports, breakdowns, requests = {}, {}, {}
    for name, (source, period) in STA_RUNS.items():
        entries = activity_entries({"nominal": nominal, "quiescent": quiescent}[source], netlist, eligible, zero_clock=name == "clockzero") if source else None
        requests[name] = request = sta_request(entries, period)
        # Regenerated from the activity files, not committed.
        (staged / f"request-sta-{name}.json").write_bytes(request_bytes(request))
        for _ in range(STA_ATTEMPTS):
            code, report, stderr = klt(["sta", f"{here}/request-sta-{name}.json", "--format", "json"])
            if code != 0 or not report or report.get("status") != "ok":
                raise SystemExit(f"sta {name}: klt exit {code}: {stderr[-fv.STDERR_TAIL:]}")
            if report.get("engine_version"):
                break
        (staged / f"sta-{name}.json").write_text(json.dumps(report, indent=2) + "\n")
        reports[name] = report
        # The engine names one metrics file per corner beside the request,
        # so each run's is kept before the next overwrites it.
        metrics_path = staged / ".klt" / "sta" / f"trng_digital__{CORNER}_metrics.json"
        reported = report["corners"][0]["engine_log"]["metrics_path"]["path"]
        if reported is not None and root / reported != metrics_path:
            raise SystemExit(f"sta {name}: metrics at {reported}, expected {metrics_path.relative_to(root)}")
        shutil.copyfile(metrics_path, staged / f"metrics-{name}.json")
        breakdowns[name] = breakdown_mw(_load(metrics_path))

    summary = summarize(reports, breakdowns, nominal, quiescent, netlist, eligible, caps, liberty)
    summary["requests"] = {name: request_sha256(requests[name]) for name in STA_RUNS}
    sta = reports["nominal"]
    p = sta["provenance"]
    summary["tools"] = {
        "klt": p["klt_version"],
        "klt_git_commit": p["klt_git_commit"],
        "openroad": sta["engine_version"],
        "icarus": _load(staged / "sim-nominal.json")["environment"]["engine_version"],
        "pdk": {"name": p["pdk"]["name"], "version": p["pdk"]["version"], "install_sha256": p["pdk"]["install"]["sha256"]},
        "recorded": datetime.datetime.now(datetime.timezone.utc).date().isoformat(),
    }
    summary["inputs"] = {rel: sha256(root / rel) for rel in INPUTS}
    summary["sha256"] = {name: sha256(staged / name) for name in record_files() if name != SUMMARY}
    (staged / SUMMARY).write_text(json.dumps(summary, indent=1) + "\n")
    problems = record_problems(root, power=staged, liberty=liberty)
    if problems:
        raise SystemExit("New power record failed validation:\n" + "\n".join(problems))
    publish(staged, power, record_files())
    shutil.rmtree(staged)


def publish(staged: Path, power: Path, files: list[str]) -> None:
    """Replace the generated files and restore the previous ones on error."""
    power.mkdir(exist_ok=True)
    previous = staged / "previous"
    previous.mkdir()
    with record_lock(power, fcntl.LOCK_EX):
        backed_up = set()
        for name in files:
            target = power / name
            if target.exists() or target.is_symlink():
                os.link(target, previous / name, follow_symlinks=False)
                backed_up.add(name)
        try:
            for name in files:
                (staged / name).replace(power / name)
        except BaseException:
            for name in reversed(files):
                if (staged / name).exists():
                    continue
                if name in backed_up:
                    (previous / name).replace(power / name)
                else:
                    (power / name).unlink()
            raise


def stage(root: Path = ROOT) -> None:
    """Write the generated inputs a replay needs: the monitor, the vector
    file and every ``klt sta`` request, with the commands to run."""
    work = root / REPLAY
    work.mkdir(exist_ok=True)
    summary = _load(root / POWER / SUMMARY)
    netlist = parse_netlist((root / NETLIST).read_text(encoding="utf-8"), {(c, p): v[0] for c, pins in summary["liberty"]["pins"].items() for p, v in pins.items()})
    (work / MONITOR).write_text(monitor_source(watched_nets(netlist)), encoding="utf-8")
    (work / "samples.hex").write_text("".join(f"{word:08x}\n" for word in dm.uniform_samples(dm.BENCH_STREAM_SEED, SAMPLES, N)))
    caps = spef_nets((root / SPEF).read_text(encoding="utf-8"))
    eligible = [n for n in caps if n not in POWER_NETS]
    activities = {run: _load(root / POWER / f"activity-{run}.json") for run in ("nominal", "quiescent")}
    for name, (source, period) in STA_RUNS.items():
        request = sta_request(activity_entries(activities[source], netlist, eligible, zero_clock=name == "clockzero") if source else None, period)
        (work / f"request-sta-{name}.json").write_bytes(request_bytes(request))
        print(f"klt sta {REPLAY}/request-sta-{name}.json --format json")
    for run in ("nominal", "quiescent"):
        out = work / run
        out.mkdir(exist_ok=True)
        shutil.copyfile(work / "samples.hex", out / "samples.hex")
        shutil.copyfile(root / POWER / f"request-sim-{run}.json", work / f"request-sim-{run}.json")
        print(f"klt functional-verification {REPLAY}/request-sim-{run}.json -o {REPLAY}/{run} --format json")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="judge the committed record; no tools")
    parser.add_argument("--stage", action="store_true", help="write the generated inputs a replay needs")
    args = parser.parse_args(argv)
    if args.stage:
        stage()
        return 0
    if not args.check:
        run()
    liberty = None
    try:
        variant, _ = gate_level.resolve_pdk()
        liberty = liberty_pins((variant / LIBERTY).read_text(encoding="utf-8"))
    except gate_level.GateSkipped:
        pass  # no PDK: the record's Liberty table is used as recorded
    problems = record_problems(liberty=liberty)
    for problem in problems:
        print(problem)
    print(f"flow/par/power record: {'FAIL' if problems else 'ok'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

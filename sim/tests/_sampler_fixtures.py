"""Fixtures shared by ``test_sampler_aperture.py`` and ``test_sampler_mismatch.py``.

Not a test module (the name must not match ``test*.py``).  The nominal suite
and the mismatch suite exercise ``harness.sampler_aperture`` and
``harness.sampler_mismatch`` on one synthetic sampler: its true window, the
synthetic ring and cell it is measured against, the waveforms and
measurements a deck of each kind exports, the deck parser and the fake fleet
that answers like ``klt sim``.  They live here so that one edit reaches both
suites, and so that either suite loads without importing the other's cases.

``synthetic`` reads the new bit from ``harness.sampler_aperture`` and
``FakeFleet`` its report names from ``harness.klt_request``, so the
importing test module puts ``sim/`` on ``sys.path`` first.  The tests that
replace ``grid`` or ``edge_wave`` patch them here, where ``synthetic``
looks them up.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import harness.sampler_aperture as bench_mod
from harness import klt_request

PS = 1e-12
#: The synthetic sampler's true window, in ``t_data - t_clk``: a rising data
#: edge is resolved outside [B_UP, H_UP), a falling one outside [B_DOWN,
#: H_DOWN).  The bounds sit half a picosecond off the sweep grids so no
#: simulated offset lands on one.
B_UP, H_UP = -40.5 * PS, -15.5 * PS
B_DOWN, H_DOWN = 40.5 * PS, 55.5 * PS
#: The synthetic ring: first rising 50 % crossing, periods, output slews.
E0, T_LOADED, T_BARE = 0.1418e-9, 1.131e-9, 1.0109e-9
RISE, FALL = 414 * PS, 165 * PS
EDGE_INDEX = 5
#: The synthetic cell: currents, data-pin capacitance, and the sampling
#: pulse it draws (a 1 ns box of I_TOGGLE when the output toggles, I_HOLD
#: when it holds), which is the sampling energy the bench must recover.
I_TRACK, I_STATIC, C_PIN = -6.1e-6, -1.7e-10, 1.0e-15
I_TOGGLE, I_HOLD, T_PULSE = 10e-6, 5e-6, 1.0e-9
T_SETTLE = 381 * PS  # the synthetic cell's nominal clock-to-Q


# ---------------------------------------------------------------------------
# synthetic waveforms
# ---------------------------------------------------------------------------


def edge_wave(t, e0, period, rise_slew, fall_slew, vdd):
    """A ring node whose rising 50 % crossings are ``e0 + k period``, its
    falling ones half a period later, with linear edges of the given 10-90 %
    slews (80 % of the swing)."""
    ph = (t - e0) % period
    half = period / 2
    for centre, width, up in (
        (0.0, rise_slew / 0.8, True),
        (half, fall_slew / 0.8, False),
        (period, rise_slew / 0.8, True),
    ):
        d = ph - centre
        if abs(d) < width / 2:
            return (0.5 + (d / width if up else -d / width)) * vdd
    return vdd if ph < half else 0.0


def ramp(t, start, stop, lo, hi):
    if t <= start:
        return lo
    if t >= stop:
        return hi
    return lo + (hi - lo) * (t - start) / (stop - start)


def grid(tran: str):
    """The samples an interpolated ``tran tstep tstop tstart tmax`` exports:
    ngspice writes its first one a step after ``tstart``."""
    _, tstep, tstop, tstart, _ = tran.split()
    tstep, tstop, tstart = float(tstep), float(tstop), float(tstart)
    n = int(round((tstop - tstart) / tstep))
    return [tstart + k * tstep for k in range(1, n + 1)]


def data_edge(direction: str) -> float:
    return E0 + (T_LOADED / 2 if direction == "down" else 0.0) + (EDGE_INDEX - 1) * T_LOADED


def synthetic(kind, params, tran, vdd, direction="", t_data_s=None, bounds=None):
    """The synthetic cell's waveforms and measurements for one deck.

    ``kind`` is bare | ref | static | load | sweep.  A sweep deck answers
    its offset by the true window: below the setup bound it captures the new
    value (its clock-to-Q creeps up in the last 2 ps), at or above the hold
    bound it holds the old value (the node is disturbed for 20 ps past the
    bound and recovers), and inside the window a capture is slow, a hold is
    disturbed for long, or the node never resolves (exactly at the centre).
    ``bounds`` replaces the direction's true ``(setup bound, hold bound)``
    (the mismatch tests move the window per seed).
    """
    t = grid(tran)
    old = 1 - bench_mod.NEW_BIT[direction] if direction else 0
    new = 1 - old
    vectors = {}

    def put(name, values):
        vectors[name] = values

    if kind == "bare":
        put("v(out)", [edge_wave(x, E0, T_BARE, 267 * PS, 99 * PS, vdd) for x in t])
    elif kind == "ref":
        put("v(out)", [edge_wave(x, E0, T_LOADED, RISE, FALL, vdd) for x in t])
        put("v(xs.sa)", [old * vdd + 0.002 * math.sin(x * 1e9) for x in t])
        put("v(q)", [old * vdd] * len(t))
        put("i(vvq)", [I_TRACK] * len(t))
    elif kind == "static":
        level = params["d_lev"]
        put("i(vvq)", [I_STATIC] * len(t))
        put("v(q)", [level] * len(t))
        put("v(xs.sa)", [level] * len(t))
    elif kind == "load":
        p = params
        d = []
        for x in t:
            v = ramp(x, p["t_a"], p["t_a"] + p["t_rise"], 0.0, vdd)
            v = ramp(x, p["t_b"], p["t_b"] + p["t_fall"], v, 0.0)
            v = ramp(x, p["t_a"] + p["t_per"], p["t_a"] + p["t_per"] + p["t_rise"], v, vdd)
            v = ramp(x, p["t_b"] + p["t_per"], p["t_b"] + p["t_per"] + p["t_fall"], v, 0.0)
            d.append(v)
        i = [-C_PIN * (b - a) / (t[k + 1] - t[k]) for k, (a, b) in enumerate(zip(d, d[1:]))]
        put("v(d)", d)
        put("i(vd)", i + [0.0])
        put("v(xs.di)", [vdd - x for x in d])
        put("v(xs.sa)", [0.0] * len(t))
    else:
        half, high, tc = params["t_half"], params["t_high"], params["t_clk"]
        b_su, b_ho = bounds or (
            (B_UP, H_UP) if direction == "up" else (B_DOWN, H_DOWN)
        )
        offset = t_data_s - tc
        mid = 0.5 * (b_su + b_ho)
        ramp_s = 90 * PS

        def sa_at(x):
            if offset < b_su:
                start = 300 * PS + (20 * PS if offset >= b_su - 2 * PS else 0.0)
                return ramp(x, tc + start, tc + start + ramp_s, old * vdd, new * vdd)
            if offset >= b_ho:
                if tc + 220 * PS < x <= tc + 260 * PS and offset < b_ho + 20 * PS:
                    return old * vdd + (new - old) * vdd * 0.3
                return old * vdd
            if abs(offset - mid) < 0.5 * PS:
                return 0.5 * vdd
            if offset < mid:
                start = 5 * T_SETTLE
                return ramp(x, tc + start, tc + start + ramp_s, old * vdd, new * vdd)
            if tc + 230 * PS < x <= tc + 2.5 * T_SETTLE:
                return 0.5 * vdd
            return old * vdd

        sa = [sa_at(x) for x in t]
        toggles = offset < b_su
        put("v(out)", [edge_wave(x, E0, T_LOADED, RISE, FALL, vdd) for x in t])
        put(
            "v(clk)",
            [
                ramp(x, tc - half, tc + half, 0.0, vdd)
                if x <= tc + half + high
                else ramp(x, tc + half + high, tc + 3 * half + high, vdd, 0.0)
                for x in t
            ],
        )
        put(
            "v(xs.c0)",
            [
                ramp(x, tc + 200 * PS, tc + 250 * PS, 0.0, vdd)
                if x <= tc + 200 * PS + high
                else 0.0
                for x in t
            ],
        )
        put("v(xs.sa)", sa)
        put("v(q)", [old * vdd] * len(t) if offset >= b_ho else sa)
        put(
            "i(vvq)",
            [
                I_TRACK
                - (
                    (I_TOGGLE if toggles else I_HOLD)
                    if tc + 0.1e-9 <= x <= tc + 0.1e-9 + T_PULSE
                    else 0.0
                )
                for x in t
            ],
        )
    measures = {"t_end_s": t[-1]}
    if "i(vvq)" in vectors:
        measures["i_tracking_a"] = -sum(vectors["i(vvq)"]) / len(t)
        measures["i_static_a"] = vectors["i(vvq)"][-1]
    if "v(xs.sa)" in vectors:
        measures["sa_final_v"] = vectors["v(xs.sa)"][-1]
    if "v(q)" in vectors:
        measures["q_final_v"] = vectors["v(q)"][-1]
    return t, vectors, measures


def wave_text(t, vectors) -> str:
    names = list(vectors)
    out = []
    for k, x in enumerate(t):
        # wrdata layout: a scale column before every vector, the first included.
        row = []
        for name in names:
            row += [f"{x:.9e}", f"{vectors[name][k]:.9e}"]
        out.append(" ".join(row) + "\n")
    return "".join(out)


def measure_lines(measures, values) -> str:
    """What ``ngspice -b`` prints for a deck's ``print m_<name>`` lines."""
    return "".join(f"m_{n} = {values[n]:.10e}\n" for n in measures)


def parse_deck(text: str):
    """What a composed deck asks for: its kind, parameters, the ``tran``
    line, the measurements it prints and its data direction."""
    params = {}
    for line in text.splitlines():
        if line.startswith(".param "):
            key, _, value = line[len(".param "):].partition("=")
            params[key] = float(value)
    tran = next(line.strip() for line in text.splitlines() if line.strip().startswith("tran "))
    measures = [
        line.strip()[len("let m_"):].split("=")[0].strip()
        for line in text.splitlines()
        if line.strip().startswith("let m_")
    ]
    # The deck includes its stimulus fragment by name; only the ring fragment
    # carries a clock, parked (the reference) or pulsing (a sweep point).
    included = next(line for line in text.splitlines() if line.startswith(".include "))
    fragment = Path(included.split('"')[1]).stem
    kind = fragment
    if fragment == "ring":
        kind = "ref" if parked(params["t_clk"], tran) else "sweep"
    direction = ""
    if kind in ("sweep", "ref"):
        direction = "up" if params["old"] == 0.0 else "down"
    return kind, params, tran, measures, direction


def parked(t_clk: float, tran: str) -> bool:
    """A clock whose crossing lies beyond the run never pulses: the reference deck."""
    return t_clk > float(tran.split()[2])


def kind_of(tb) -> str:
    if tb.netlist.stem in ("bare", "load", "static"):
        return tb.netlist.stem
    return "ref" if parked(tb.params["t_clk"], tb.analyses[0]) else "sweep"


class FakeFleet:
    """Answers like ``klt sim`` on the fleet: keeps each unit's outputs and a report.

    ``drop`` names outputs the worker reports missing, ``vanish`` outputs it
    reports delivered without leaving on disk and ``omit`` units the report
    leaves out.  ``outdirs`` is where each request was collected."""

    def __init__(self, drop=(), pdk_versions=(), engine_versions=(), vanish=(), omit=()):
        self.drop = drop
        self.vanish = vanish
        self.omit = omit
        self.pdk_versions = iter(pdk_versions)
        self.engine_versions = iter(engine_versions)
        self.calls = []
        self.backends = []
        self.pdk_roots = []
        self.outdirs = []
        self.capacity_waits = []

    def __call__(self, request_path, *, backend, outdir, capacity_wait_s, pdk_root=None):
        request_path, outdir = Path(request_path), Path(outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        request = json.loads(request_path.read_text())
        self.calls.append(request)
        self.backends.append(backend)
        self.pdk_roots.append(pdk_root)
        self.outdirs.append(outdir)
        self.capacity_waits.append(capacity_wait_s)
        units = []
        for deck in request["decks"]:
            unit_id = deck["id"]
            unit_dir = outdir / unit_id
            unit_dir.mkdir()
            text = (request_path.parent / deck["deck"]).read_text()
            kind, params, tran, measures, direction = parse_deck(text)
            t_data = data_edge(direction) if direction else None
            t, vectors, values = synthetic(kind, params, tran, params["vdd_val"], direction, t_data)
            (unit_dir / "stdout.bin").write_text(measure_lines(measures, values))
            (unit_dir / "stderr.bin").write_text("")
            present = [n for n in deck.get("outputs", []) if n not in self.drop]
            for name in present:
                if name not in self.vanish:
                    (unit_dir / name).write_text(wave_text(t, vectors))
            units.append(
                {
                    "id": unit_id,
                    "deck": deck["deck"],
                    "duration_s": 1.0,
                    "status": "pass",
                    "exit_code": 0,
                    "timed_out": False,
                    "deck_sha256": hashlib.sha256(text.encode()).hexdigest(),
                    "stdout": f"{unit_id}/stdout.bin",
                    "stderr": f"{unit_id}/stderr.bin",
                    "outputs": present,
                    "missing_outputs": [n for n in deck.get("outputs", []) if n not in present],
                    "diagnostics": [],
                }
            )
        report = {
            "status": "pass",
            "backend": backend,
            "units": [u for u in units if u["id"] not in self.omit],
            "environment": {
                "engine_version": next(self.engine_versions, "47"),
                "klt_version": "0.10.7.dev",
                "remote": {
                    "job_id": "job-abc",
                    "capacity_wait": {"requested_s": capacity_wait_s},
                    "worker_environment": {
                        "pdk": {
                            "variant": "ihp-sg13g2",
                            "install": {"version": next(self.pdk_versions, "0.3.0")},
                        }
                    },
                },
            },
        }
        if backend == klt_request.LOCAL_PARALLEL:
            del report["environment"]["remote"]
            report["environment"]["max_workers"] = request["options"].get("max_workers")
        (outdir / klt_request.REPORT_FILENAME).write_text(json.dumps(report))
        return report

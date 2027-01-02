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
#: The synthetic cell's paths to the latch: the clock buffer's delay from the
#: clock pin's crossing to the buffered clock's (c0), the data buffer's from
#: the ring node's rising edge (di falls) and falling edge (di rises), and
#: di's 10-90 % slew.  So an edge and the clock reach the latch together at
#: the window's centre plus 50 ps: the clock delay of each direction.
T_CB = 125 * PS
T_DB_UP, T_DB_DOWN = 103 * PS, 27 * PS
DI_SLEW = 40 * PS
WINDOW_LEAD = 50 * PS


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


def di_wave(t, e0, period, vdd, delay_fall=T_DB_UP, delay_rise=T_DB_DOWN, slew=DI_SLEW):
    """The synthetic data buffer's output: the ring node inverted, its
    falling edges (the node's rising ones) ``delay_fall`` later and its
    rising ones (the node's falling ones) ``delay_rise`` later, with 10-90 %
    slews of ``slew``."""
    ph = (t - e0) % period
    half, width = period / 2, slew / 0.8
    if t < e0 + delay_fall - width / 2:
        return vdd  # the buffer starts high before the first rising pin edge
    low = delay_fall  # di falls here
    high = half + delay_rise  # di rises here
    for centre, up in ((low, False), (high, True)):
        d = ph - centre
        if abs(d) < width / 2:
            return (0.5 + (d / width if up else -d / width)) * vdd
    return 0.0 if low < ph < high else vdd


def latch_takes(offset, direction, bounds):
    """What the synthetic latch holds when it closes, from the ring edges
    near the clock: a ring edge of one kind at the pin offset ``o`` against
    the clock is taken below its setup bound, races inside its window and is
    not yet at or above its hold bound.  The ring's value after an ``up``
    edge is 1, after a ``down`` edge 0.  The swept edge sits at ``offset``;
    the ring's other edges fall half a period either side of it.

    Returns the value the latch holds, the swept edge's own state and the
    neighbouring edges that raced.  ``bounds`` maps each kind to its
    ``(setup bound, hold bound)``."""
    other = "down" if direction == "up" else "up"
    half = T_LOADED / 2
    value, raced, swept = None, [], None
    for o, k in (
        (offset - T_LOADED, direction),
        (offset - half, other),
        (offset, direction),
        (offset + half, other),
        (offset + T_LOADED, direction),
    ):
        b_su, b_ho = bounds[k]
        state = "taken" if o < b_su else ("racing" if o < b_ho else "not yet")
        if k == direction and o == offset:
            swept = state
        elif state == "racing":
            raced.append((o, k))
        if state != "not yet":
            value = bench_mod.NEW_BIT[k]
    return value, swept, raced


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
    The latch judges every ring edge near the clock the same way
    (:func:`latch_takes`), so with a fast ring, whose other edges fall inside
    the sweep, the lowest offsets capture the next edge and the highest the
    one before the previous.  A sweep deck also exports the cell's data
    buffer output ``di`` and buffered clock ``c0`` for the probe decks.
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
    elif kind == "baseline":
        tc, half = params["t_clk"], params["t_half"]
        put("v(clk)", [ramp(x, tc - half, tc + half, 0.0, vdd) for x in t])
        sa = [ramp(x, tc + 300 * PS, tc + 390 * PS, old * vdd, new * vdd) for x in t]
        put("v(xs.sa)", sa)
        put("v(q)", sa)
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
        bounds_by_kind = {"up": (B_UP, H_UP), "down": (B_DOWN, H_DOWN), direction: (b_su, b_ho)}
        # What the latch holds once it closes: the swept edge alone decides it
        # unless one of the ring's other edges lies inside the window too (a
        # fast ring, issue #115), in which case that edge takes or races the
        # latch instead.
        value, swept, raced = latch_takes(offset, direction, bounds_by_kind)
        other = "down" if direction == "up" else "up"
        later = offset + T_LOADED / 2
        later_su = bounds_by_kind[other][0]
        missed_previous = swept == "not yet" and value == new

        def sa_at(x):
            if swept == "racing":
                if abs(offset - mid) < 0.5 * PS:
                    return 0.5 * vdd
                if offset < mid:
                    start = 5 * T_SETTLE
                    return ramp(x, tc + start, tc + start + ramp_s, old * vdd, new * vdd)
                if tc + 230 * PS < x <= tc + 2.5 * T_SETTLE:
                    return 0.5 * vdd
                return old * vdd
            if raced:
                # A neighbouring edge races the latch: it resolves, slowly.
                start = 4 * T_SETTLE
                return ramp(x, tc + start, tc + start + ramp_s, old * vdd, value * vdd)
            if value == new:
                start = 300 * PS + (
                    20 * PS if swept == "taken" and offset >= b_su - 2 * PS else 0.0
                )
                return ramp(x, tc + start, tc + start + ramp_s, old * vdd, new * vdd)
            if later < later_su:
                # The next edge of the other kind took the latch back before
                # it closed: the slave never moved, or barely began to.
                if later >= later_su - 20 * PS and tc + 300 * PS < x <= tc + 450 * PS:
                    return old * vdd + (new - old) * vdd * 0.3
                return old * vdd
            if offset < b_ho + 20 * PS and tc + 220 * PS < x <= tc + 260 * PS:
                return old * vdd + (new - old) * vdd * 0.3
            return old * vdd

        sa = [sa_at(x) for x in t]
        toggles = offset < b_su or missed_previous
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
                ramp(x, tc + T_CB - 25 * PS, tc + T_CB + 25 * PS, 0.0, vdd)
                if x <= tc + T_CB - 25 * PS + high
                else 0.0
                for x in t
            ],
        )
        put("v(xs.sa)", sa)
        put("v(q)", [old * vdd] * len(t) if value == old else sa)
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
        # Last, so a sweep deck's first six vectors read as SWEEP_VECTORS and
        # the seven as PROBE_VECTORS.
        put("v(xs.di)", [di_wave(x, E0, T_LOADED, vdd) for x in t])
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
    columns = list(vectors.values())
    out = []
    for k, x in enumerate(t):
        # wrdata layout: a scale column before every vector, the first included.
        scale = f"{x:.9e}"
        row = " ".join(f"{scale} {values[k]:.9e}" for values in columns)
        out.append(row + "\n")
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
    # A ring fragment with a parked clock is the reference deck.
    included = next(line for line in text.splitlines() if line.startswith(".include "))
    fragment = Path(included.split('"')[1]).stem
    kind = fragment
    if fragment == "ring":
        kind = "ref" if parked(params["t_clk"], tran) else "sweep"
    direction = ""
    if kind in ("sweep", "ref", "baseline"):
        direction = "up" if params["old"] == 0.0 else "down"
    return kind, params, tran, measures, direction


def parked(t_clk: float, tran: str) -> bool:
    """A clock whose crossing lies beyond the run never pulses: the reference deck."""
    return t_clk > float(tran.split()[2])


def kind_of(tb) -> str:
    if tb.netlist.stem in ("bare", "load", "static", "baseline"):
        return tb.netlist.stem
    return "ref" if parked(tb.params["t_clk"], tb.analyses[0]) else "sweep"


def file_digests(request_dir, unit_dir, outputs) -> dict:
    """The digests ``klt sim`` states for one unit beside its deck's: the
    stimulus staged with the request, the two streams and each output."""
    digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()  # noqa: E731
    return {
        "stdout_sha256": digest(unit_dir / "stdout.bin"),
        "stderr_sha256": digest(unit_dir / "stderr.bin"),
        "output_sha256": {name: digest(unit_dir / name) for name in outputs},
        "include_sha256": {
            path.relative_to(request_dir).as_posix(): digest(path)
            for path in (request_dir / "frozen").iterdir()
        },
    }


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

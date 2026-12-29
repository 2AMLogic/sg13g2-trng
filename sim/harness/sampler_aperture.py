"""Sampler-aperture bench: the custom sampler cell's paired setup/hold aperture.

BLOCK-SPECIFIC runner on top of the generic core (issue #31). It
characterizes and accepts nothing: no spec row is checked and no row is
claimed met.  Per fixed PVT tuple it

1. **runs the ring**: the five-stage starved ring alone and with the
   candidate sampler (``design/sampler/sampler.sp``) attached, noise-free
   and with the clock parked, for the loaded period ``T_0``, the loaded
   output slews, the power the cell draws while its master tracks the ring,
   the cell's data-pin load and its leakage.  The loaded run is also the
   reference deck: the same ring and cell without a sampling edge.
2. **measures the clock delay** (issue #115): one probe deck per data
   direction, a sweep deck at offset 0 that also exports the cell's data
   input buffer output.  It gives, per direction, where the sampling clock
   (the buffered clock ``c0``) and a ring edge of that kind (the buffer's
   ``di``) reach the latch against the pins (:func:`clock_path`).
3. **sweeps the data-to-clock offset**: the real ring drives the cell; the
   clock pin gets the spec's external boundary (rail to rail, 10-90 % slew
   1 ns) with one rising edge whose 50 % crossing is ``t_clk``.  The offset
   ``t_data - t_clk`` (the 50 % crossing of one ring edge against the clock
   pin's) is swept at a coarse step, then at a fine step inside the two
   intervals that bracket the window, for a rising and for a falling data
   edge.  The coarse grid's limits are each direction's own
   (:func:`sweep_limits`): a ring edge at one offset brings the ring's next
   edge half a period later and its previous one half a period earlier, and
   a fast ring's half-period is shorter than the sweep, so the latch would
   meet one of them instead of the swept edge.  The limits aim to keep the next
   edge's arrival at the latch clear of the clock's and the previous edge's
   arrival well before it, from the loaded ring's measured high and low
   half-periods and the clock delay of the other edge kind, inside the
   extent ``bench.json`` configures.  Every point yields ``captured_bit``
   and ``clk_to_q`` on the cell's slave storage node: the time after
   ``t_clk`` at which the node has entered and stays within
   :data:`VALID_BAND` of its final rail.
4. **extracts the window**: a point is *clean* when the captured bit is the
   new data (setup side) or the old data (hold side) and its clock-to-Q is
   at most :data:`CLK_TO_Q_DEGRADATION` times the nominal clock-to-Q measured
   by a separate settled-data capture at that tuple and polarity.
   The loaded Q pin must also toggle to the new rail or stay in the old
   rail's band. The resolution window lies between the last clean capture
   and the first clean hold, with no unresolved points on either plateau.
   Its width is ``A_s`` for that data direction, and the union
   of the rising- and falling-data windows is the aperture a ring output
   (which carries both edge directions) presents.

Every deck is composed by the core (``runner.compose_deck``) with the design
netlists inlined through the ``extra_subckts`` hook and stimulus staged
under ``frozen/``. By default a multi-deck phase goes to the batch fleet
as one ``klt sim`` request. On this host, ``--backend local`` runs ngspice
directly and ``--backend local-parallel`` runs a klt request per phase.
``--max-workers N`` stages a worker limit on every klt request, the fleet's
included. A fleet worker given no limit runs one ``ngspice`` per physical
core, and in that pool this bench's ring decks ran tens of times slower
each than two-wide (record 20261224-221853-2f74c8c: at most 14 s per deck),
into the per-deck timeout; so a fleet run states its limit.
``--capacity-wait-s N`` is how long each fleet launch waits out a capacity
refusal before the run fails (``klt_request``'s 600 s default). The record
is append-only under ``sim/sampler-aperture/records/`` with its bundle
under ``corners/<id>/``.
The run itself, from the resolved toolchain to the written record, is
``jitter_energy.BenchRun``, which the jitter-energy bench runs on too.

``--mismatch`` (issue #68) is the bench's second mode: seeded local-mismatch
draws of the sampler's devices, each searched for its window by bracketing
(:mod:`harness.sampler_mismatch`).  It shares this module's decks, waveform
readers and resolution criterion; ``MismatchConfig`` (``bench.json``'s
``mismatch`` section) is its configuration.

Noise-free transient SPICE has no thermal noise to widen a metastable
window: the window measured here is the cell's geometric one (the data
path's delay difference between a rising and a falling data edge, and the
clock phases' hand-over), a lower bound on the physical aperture.  The
record says so.

ngspice-47 facts the bench relies on (measured 2026-12-19): ``wrdata`` writes
a scale column before every vector; ``.options interp`` writes the solution
on the ``tran`` step grid, so an exported waveform is 2 ps samples whatever
the solver stepped; a node's last sample is ``v(n)[length(v(n))-1]`` (the
``$`` index does not parse); a ``.ic`` may name a subcircuit's internal node
and take ``{parameter}`` expressions, which is how the slave latch is
started holding the old bit.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import statistics
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import corners, klt_request, ring_start, runner, sg13g2
from . import entropy as entropy_mod
from . import pdk as pdk_mod
from . import testbench as testbench_mod
from .evidence import BaseExtensions
from .jitter_energy import (
    BenchError,
    BenchRun,
    DeckOutcome,
    _ANY,
    _corner,
    _exact,
    _int,
    _number,
    cli_main,
    design_hook as design_hook,
    phase_lines,
    read_wrdata_real,
    run_decks,
)
from .strict_json import no_duplicate_keys

SIM_DIR = pdk_mod.SIM_DIR
EXPERIMENT = "sampler-aperture"
BENCH_FILENAME = "bench.json"
EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_DRIFT = 0, 1, 2, 3
DEFAULT_TIMEOUT_S = 900

#: The data edge directions: ``up`` = the ring node rises, ``down`` = it falls.
DIRECTIONS = ("up", "down")
NEW_BIT = {"up": 1, "down": 0}

#: A node is at a rail when it lies within this fraction of VDD of it.
VALID_BAND = 0.10
#: Resolution criterion (the record echoes it): a capture is resolved only
#: when its clock-to-Q is at most this multiple of the same tuple and
#: polarity's settled-data control. Both passes use the same control.
CLK_TO_Q_DEGRADATION = 2.0
#: spec/target-spec.md, "The sizing law", constraint 2: ``T_0 >= 2*A_s*margin``.
SIZING_MARGIN = 1.5
#: spec/target-spec.md, RAW-TAP: the lowest sample clock, for the per-sample
#: energy figure.
FS_MIN_HZ = 8.0e6
#: spec/target-spec.md, "Loads": every output is loaded with 50 fF.
LOAD_F = 50e-15
#: How far an exported sweep waveform may fall short of the window it was
#: asked for at either end and still be read: ``.options interp`` writes its
#: first sample up to one step after the start and its last up to one step
#: before the stop, and the ``tran`` card's start and stop are written with
#: six significant digits, so a start near 10 ns lands up to 5 fs early or
#: late.  Nothing the readers use sits within 10 ps of either end (the clock
#: pin crosses 700 ps after the start; the observation runs 3 ns).
EXPORT_SLACK_S = 1e-11

#: How the coarse sweep's limits keep clear of the ring's other edges
#: (issue #115).  The latch decides at about the buffered clock's rising
#: 50 % crossing at the master (``c0``), judged at the cell's data input
#: (``di``).  In the retained sweeps a neighbouring ring edge whose crossing
#: at ``di`` lay 2 ps before c0's still took the latch (a falling ``di``
#: edge: ``l050-3s-ob`` at nominal, offset -150 ps, record
#: 20261228-012736-843c4a1; at fast/cold/high, offset -110 ps, record
#: 20261228-022621-ea04159), and a rising one 30 ps before it did too
#: (``l050-3s-puw090`` at fast/cold/high, offset +150 ps, record
#: 20261228-022622-ea04159) while one 40 ps before it only partly did
#: (offset +140 ps).  So the next ring edge's crossing at ``di`` must lie at
#: least this far after c0's for the latch to ignore it, ...
#:
#: Both clearances are design targets applied to an estimate, not verified
#: separations: the estimate takes the other edge kind's arrival delay from a
#: probe deck at offset 0, and the delay at the limit itself differs by a few
#: picoseconds (design/starved-ring/README.md gives measured values).
NEXT_EDGE_CLEARANCE_S = 30e-12
#: ... and the previous edge's at least this far before it for the latch to
#: have taken it.
PREVIOUS_EDGE_CLEARANCE_S = 50e-12

WAVE_FILE = "wave.txt"
BARE_VECTORS = ("v(out)",)
RING_VECTORS = ("v(out)", "v(xs.sa)", "v(q)", "i(vvq)")
SWEEP_VECTORS = ("v(out)", "v(clk)", "v(xs.c0)", "v(xs.sa)", "v(q)", "i(vvq)")
#: What a probe deck exports: a sweep deck's vectors and then the cell's
#: data input buffer output, so the clock's and the data edge's arrivals at
#: the latch are read against the pins.
PROBE_VECTORS = ("v(out)", "v(clk)", "v(xs.c0)", "v(xs.sa)", "v(q)", "i(vvq)", "v(xs.di)")
BASELINE_VECTORS = ("v(clk)", "v(xs.sa)", "v(q)")
LOAD_VECTORS = ("v(d)", "i(vd)", "v(xs.di)", "v(xs.sa)")
STATIC_VECTORS = ("i(vvq)", "v(q)", "v(xs.sa)")

DESCRIPTION = (
    "sampler-aperture characterization deck (issue #31): a measured value with "
    "provenance, not a spec check"
)
SUBSET_REASON = (
    "the three fixed tuples of spec/target-spec.md (Mismatch corner selection) are "
    "the scope of issue #31; the full 45-point grid, sampler local-mismatch Monte "
    "Carlo, the ring count N and any entropy or rate claim are out of scope"
)
CLAIM = (
    "CHARACTERIZATION: paired setup and hold, resolution window, energy and loaded "
    "ring period of the candidate sampler cell at three fixed tuples; no spec row is "
    "accepted or claimed"
)
STATISTICAL_CONVENTION = (
    "noise-free transient: no trnoise source, no mismatch section; every deck is "
    "deterministic, and the fine pass simulates only offsets the coarse pass did not"
)
NOISE_NOTE = (
    "A noise-free transient has no thermal noise to widen a metastable window: the "
    "window measured here is the cell's geometric resolution window (the data path's "
    "delay difference between a rising and a falling data edge, and the clock "
    "phases' hand-over), a lower bound on the physical aperture. The starved ring's "
    "jitter at these tuples is in sim/jitter-energy/records/."
)
CRITERION = (
    f"a capture is resolved when the slave storage node has entered and stays within "
    f"{VALID_BAND:g} of VDD of its final rail and its clock-to-Q (time from the clock "
    f"pin's 50 % crossing to that entry) is at most {CLK_TO_Q_DEGRADATION:g} x the "
    "nominal clock-to-Q measured with data held at the new rail throughout a separate "
    "capture at the same PVT, clock slew and load, with the slave initialized to the old "
    "bit. Both sweep passes use that delay. The loaded Q pin must toggle from the "
    "old rail to the new rail or remain in the old rail's band throughout the hold. "
    "Every point that fails these criteria must lie inside the window "
    "(harness.sampler_aperture: VALID_BAND, CLK_TO_Q_DEGRADATION)"
)
LIMITS_NOTE = (
    "the coarse sweep of each tuple and data direction runs between limits of "
    "its own, inside the extent bench.json configures. A ring edge at one "
    "offset brings the ring's next edge half a period later and its previous "
    "one half a period earlier; the limits aim to keep the next edge's arrival "
    "at the cell's data input (di) "
    f"{NEXT_EDGE_CLEARANCE_S * 1e12:g} ps after the buffered clock's (c0) "
    "rising 50 % crossing, so the latch ignores it, and the previous edge's "
    f"arrival {PREVIOUS_EDGE_CLEARANCE_S * 1e12:g} ps before it, so the latch "
    "has taken it. These clearances are design targets applied to an estimate, "
    "not verified separations: the arrival delays are those of the probe at "
    "offset 0, and at the limit itself they differ by a few picoseconds. Each limit is the clock delay of the other edge kind "
    "(the offset at which an edge of that kind and the clock reach the latch "
    "together, from the direction's probe deck at offset 0) less the half-period "
    "after the swept edge plus the one clearance, or plus the half-period "
    "before it less the other; snapped inward to the coarse grid. A range "
    "under three coarse offsets is not searched. The half-periods are the "
    "distances from the direction's own reference data edge to the opposite "
    "crossings immediately before and after it. The measured thresholds this "
    "margin covers are in harness.sampler_aperture (NEXT_EDGE_CLEARANCE_S, "
    "PREVIOUS_EDGE_CLEARANCE_S)"
)


class ApertureError(ValueError):
    """A sweep or a waveform that cannot yield a resolution window."""


# --------------------------------------------------------------------------
# waveforms (pure)
# --------------------------------------------------------------------------


def _columns(path, names) -> tuple[list[float], dict[str, list[float]]]:
    rows = read_wrdata_real(path, len(names))
    return [r[0] for r in rows], {n: [r[i + 1] for r in rows] for i, n in enumerate(names)}


def _crossings(time_s, values, threshold_v, edge: str) -> list[float]:
    return entropy_mod.crossing_times(time_s, values, threshold_v, edge=edge)


def transition_slews(
    time_s, values, vdd: float, *, rising: bool, lo: float = 0.1, hi: float = 0.9
) -> list[float]:
    """Duration of every transition between the ``lo`` and ``hi`` levels of VDD.

    Each crossing of the first level is paired with the next crossing of
    the second, so a waveform that bounces around a level still yields one
    duration per transition.
    """
    edge = "rising" if rising else "falling"
    a = _crossings(time_s, values, (lo if rising else hi) * vdd, edge)
    b = _crossings(time_s, values, (hi if rising else lo) * vdd, edge)
    out, j = [], 0
    for x in a:
        while j < len(b) and b[j] <= x:
            j += 1
        if j == len(b):
            break
        out.append(b[j] - x)
    return out


def settle_time(time_s, values, rail_v: float, band_v: float, t0_s: float) -> float:
    """Delay from ``t0_s`` after which ``values`` stays inside ``band_v`` of
    ``rail_v``: the last entry into the band, linearly interpolated; 0.0 when
    the waveform never leaves the band after ``t0_s``."""
    last_out = None
    for i, t in enumerate(time_s):
        if t >= t0_s and abs(values[i] - rail_v) > band_v:
            last_out = i
    if last_out is None:
        return 0.0
    i = last_out
    if i + 1 >= len(time_s):
        return time_s[i] - t0_s
    v0, v1 = values[i] - rail_v, values[i + 1] - rail_v
    edge = band_v if v0 > 0 else -band_v
    return time_s[i] + (edge - v0) / (v1 - v0) * (time_s[i + 1] - time_s[i]) - t0_s


def rail_bit(value_v: float, vdd: float, band: float = VALID_BAND) -> int | None:
    """1 near VDD, 0 near ground, None when the node sits between the rails."""
    if value_v >= (1.0 - band) * vdd:
        return 1
    if value_v <= band * vdd:
        return 0
    return None


def window_integral(time_s, values, start_s: float, stop_s: float) -> float:
    """Trapezoid integral of ``values`` over ``[start_s, stop_s]``, the two
    ends interpolated linearly onto the sample grid."""
    tol = 1e-15  # float noise at the window's ends, far below the 2 ps sample grid
    if not time_s or start_s < time_s[0] - tol or stop_s > time_s[-1] + tol:
        raise ApertureError(
            f"the integration window [{start_s:g}, {stop_s:g}] s leaves the waveform "
            f"[{time_s[0] if time_s else 0:g}, {time_s[-1] if time_s else 0:g}] s"
        )
    if stop_s <= start_s:
        return 0.0

    def at(t: float) -> float:
        for i in range(len(time_s) - 1):
            if time_s[i] <= t <= time_s[i + 1]:
                span = time_s[i + 1] - time_s[i]
                if span == 0:
                    return values[i]
                return values[i] + (values[i + 1] - values[i]) * (t - time_s[i]) / span
        return values[-1]

    ts, vs = [start_s, stop_s], [at(start_s), at(stop_s)]
    for t, v in zip(time_s, values):
        if start_s < t < stop_s:
            ts.insert(len(ts) - 1, t)
            vs.insert(len(vs) - 1, v)
    return math.fsum((vs[i] + vs[i + 1]) * 0.5 * (ts[i + 1] - ts[i]) for i in range(len(ts) - 1))


def ring_summary(
    time_s, out_v, vdd: float, periods: int, *, complete_swing: bool = True
) -> dict:
    """Period, edge times, swing and output slews of a free-running ring.

    ``t0_s`` is the mean of the last ``periods`` rising-to-rising periods;
    the slews are the medians of the last ``periods`` 10-90 % transitions.
    An output that does not run from 10 % to 90 % of VDD on every one of
    those transitions has no slew to state: that is an error by default (a
    deck driven at the loaded edge rates needs one), and with
    ``complete_swing`` off the slews are ``None`` and the swing is left to
    the caller to grade.
    """
    if periods < 1:
        raise ApertureError("periods must be at least 1")
    rising = _crossings(time_s, out_v, vdd / 2, "rising")
    if len(rising) < periods + 2:
        raise ApertureError(
            f"need at least {periods + 2} rising edges for {periods} periods, found {len(rising)}"
        )
    falling = _crossings(time_s, out_v, vdd / 2, "falling")
    rises = transition_slews(time_s, out_v, vdd, rising=True)
    falls = transition_slews(time_s, out_v, vdd, rising=False)
    complete = len(rises) >= periods and len(falls) >= periods
    if not complete and complete_swing:
        raise ApertureError("the ring output does not reach both 10 % and 90 % of VDD")
    tail = [b - a for a, b in zip(rising, rising[1:])][-periods:]
    return {
        "t0_s": statistics.fmean(tail),
        "t0_min_s": min(tail),
        "t0_max_s": max(tail),
        "rise_slew_s": statistics.median(rises[-periods:]) if len(rises) >= periods else None,
        "fall_slew_s": statistics.median(falls[-periods:]) if len(falls) >= periods else None,
        "rising_edges_s": rising,
        "falling_edges_s": falling,
        "out_min_v": min(out_v),
        "out_max_v": max(out_v),
        "n_edges": len(rising),
    }


def half_periods(summary: dict, periods: int) -> dict:
    """The loaded ring's high and low half-periods: the means of the last
    ``periods`` rising-to-falling and falling-to-rising intervals of a
    :func:`ring_summary`, with each one's least and greatest value."""
    rising, falling = summary["rising_edges_s"], summary["falling_edges_s"]
    if len(rising) < periods + 1 or len(falling) < periods:
        raise ApertureError(
            f"need at least {periods + 1} rising and {periods} falling edges for "
            f"{periods} half-periods, found {len(rising)} and {len(falling)}"
        )
    high = [f - r for r, f in zip(rising, falling)][-periods:]
    low = [r - f for f, r in zip(falling, rising[1:])][-periods:]
    return {
        "t_high_s": statistics.fmean(high),
        "t_high_min_s": min(high),
        "t_high_max_s": max(high),
        "t_low_s": statistics.fmean(low),
        "t_low_min_s": min(low),
        "t_low_max_s": max(low),
    }


def neighbour_distances(summary: dict, direction: str) -> dict:
    """How far the opposite crossings immediately before and after a
    direction's reference data edge (``t_data_s``) lie from it.  The sweep
    moves the clock against that one edge, so these, not the ring's average
    half-periods, say where its neighbours fall."""
    t = summary["t_data_s"]
    other = summary["falling_edges_s" if direction == "up" else "rising_edges_s"]
    before = max((x for x in other if x < t), default=None)
    after = min((x for x in other if x > t), default=None)
    if before is None or after is None:
        raise ApertureError(
            f"the reference {direction} edge at {_ps(t)} lacks an opposite crossing "
            "before or after it"
        )
    return {"before_s": t - before, "after_s": after - t}


def _edge_slew(time_s, values, vdd: float, t_edge: float, rising: bool) -> float | None:
    """Measure 10-90 % slew around the selected 50 % crossing ``t_edge``.

    Both thresholds must fall between the neighbouring 50 % crossings.
    A transition clipped by the waveform export can also lack a threshold.
    """
    edge = "rising" if rising else "falling"
    midpoints = _crossings(time_s, values, vdd / 2, "rising") + _crossings(
        time_s, values, vdd / 2, "falling"
    )
    before = max((t for t in midpoints if t < t_edge), default=-math.inf)
    after = min((t for t in midpoints if t > t_edge), default=math.inf)
    first = _crossings(time_s, values, (0.1 if rising else 0.9) * vdd, edge)
    second = _crossings(time_s, values, (0.9 if rising else 0.1) * vdd, edge)
    start = max((t for t in first if before < t < t_edge), default=None)
    stop = min((t for t in second if t_edge < t < after), default=None)
    if start is None or stop is None:
        return None
    return stop - start


def clock_path(
    time_s,
    out_v,
    clk_v,
    di_v,
    c0_v,
    vdd: float,
    *,
    direction: str,
    t_data_s: float,
    max_edge_shift_s: float | None = None,
) -> dict:
    """Where the sampling clock and a data edge reach the latch, against
    the pins: what a probe deck measures.

    The probe exports from ring startup. Match a buffered data transition
    by counting cycles from the initial low pin and high inverter output.
    The clock pin's rising 50 % crossing is the reference.  The clock
    buffer's delay is the buffered clock's (``c0``) rising 50 % crossing
    after it; the data buffer's delay is the data input buffer's (``di``)
    50 % crossing of the kind a ``direction`` edge produces (``di`` inverts
    the ring node) after the ring node's own crossing nearest ``t_data_s``.
    ``clock_delay_s``, their difference, is the ``t_data - t_clk`` at which
    an edge of that kind and the sampling clock reach the latch together.
    """
    rising = direction == "up"
    tc = _crossings(time_s, clk_v, vdd / 2, "rising")
    if len(tc) != 1:
        raise ApertureError("expected one rising clock-pin crossing in the probe waveform")
    tc = tc[0]
    data = _crossings(time_s, out_v, vdd / 2, "rising" if rising else "falling")
    if not data:
        raise ApertureError("no data edge of the swept kind in the waveform")
    t_data = min(data, key=lambda t: abs(t - t_data_s))
    if max_edge_shift_s is not None and abs(t_data - t_data_s) > max_edge_shift_s:
        raise ApertureError(
            f"nearest {direction} crossing at {_ps(t_data)} differs from the reference "
            f"at {_ps(t_data_s)} by more than {_ps(max_edge_shift_s)}"
        )
    di = _crossings(time_s, di_v, vdd / 2, "falling" if rising else "rising")
    c0 = _crossings(time_s, c0_v, vdd / 2, "rising")
    if len(c0) != 1:
        raise ApertureError("expected one rising buffered-clock crossing in the probe waveform")
    # The probe exports from startup, with out initialized low and di high.
    # Follow each input crossing to its inverse by ordinal. A skipped or
    # extra crossing cannot move a later response into the target's cycle.
    # With ngspice interp the first sample can be one step after zero.
    if time_s[0] > time_s[1] - time_s[0] + 1e-15:
        raise ApertureError("ambiguous probe: the waveform does not cover ring startup")
    if out_v[0] >= vdd / 2 or di_v[0] <= vdd / 2:
        raise ApertureError("ambiguous probe: the initial out/di polarity is not low/high")
    target = data.index(t_data)
    if len(di) <= target:
        raise ApertureError(f"ambiguous probe: incomplete {direction} data-buffer cycle")
    cycle_ends = data[1:] + [time_s[-1]]
    for i in range(target + 1):
        if not data[i] <= di[i] < cycle_ends[i]:
            raise ApertureError(f"ambiguous probe: no unique buffered {direction} response in cycle {i + 1}")
    if target + 1 < len(di) and di[target + 1] < cycle_ends[target]:
        raise ApertureError("ambiguous probe: multiple buffered responses in the target cycle")
    t_di = di[target]
    t_c0 = c0[0]
    clock_buffer = t_c0 - tc
    data_buffer = t_di - t_data
    return {
        "offset_s": t_data - tc,
        "clock_buffer_delay_s": clock_buffer,
        "data_buffer_delay_s": data_buffer,
        "clock_delay_s": clock_buffer - data_buffer,
        "data_slew_at_latch_s": _edge_slew(time_s, di_v, vdd, t_di, rising=not rising),
        "clock_slew_at_latch_s": _edge_slew(time_s, c0_v, vdd, t_c0, rising=True),
    }


def sample_point(
    time_s, out_v, clk_v, sa_v, q_v, vdd: float, *, direction: str, t_data_s: float,
    max_edge_shift_s: float | None = None,
) -> dict:
    """What one sampling edge did, as :class:`Point` fields.

    ``t_data_s`` is the nominal time of the data edge of interest; the
    measured edge is the 50 % crossing of the right kind nearest to it, so a
    fast ring, whose previous edge also falls inside the export window,
    cannot be misread. When ``max_edge_shift_s`` is supplied the measured
    crossing must also be within that distance of the reference. ``clk_to_q_s`` is :func:`settle_time` on the slave
    storage node from the clock pin's rising 50 % crossing; a node that
    ends between the rails captures no bit and has no clock-to-Q.
    For an internal hold, report the maximum deviation from the old rail
    at both nodes. For a toggle, require a Q crossing and a valid final rail.
    """
    new = NEW_BIT[direction]
    rising = direction == "up"
    tc = _crossings(time_s, clk_v, vdd / 2, "rising")
    if not tc:
        raise ApertureError("no rising clock-pin crossing in the waveform")
    tc = tc[0]
    data = _crossings(time_s, out_v, vdd / 2, "rising" if rising else "falling")
    if not data:
        raise ApertureError("no data edge of the swept kind in the waveform")
    t_data = min(data, key=lambda t: abs(t - t_data_s))
    if max_edge_shift_s is not None and abs(t_data - t_data_s) > max_edge_shift_s:
        raise ApertureError(
            f"nearest {direction} crossing at {_ps(t_data)} differs from the reference "
            f"at {_ps(t_data_s)} by more than {_ps(max_edge_shift_s)}"
        )
    bit = rail_bit(sa_v[-1], vdd)
    out = {
        "offset_s": t_data - tc,
        "captured_bit": bit,
        "clk_to_q_s": None,
        "q_delay_s": None,
        "disturbance_v": None,
        "q_disturbance_v": None,
        "q_valid": False,
        "q_final_v": q_v[-1],
        "t_clk_s": tc,
        "t_data_s": t_data,
    }
    if bit is None:
        return out
    rail = vdd if bit == 1 else 0.0
    band_v = VALID_BAND * vdd
    out["clk_to_q_s"] = settle_time(time_s, sa_v, rail, band_v, tc)
    if bit == 1 - new:
        out["disturbance_v"] = max(
            (abs(v - rail) for t, v in zip(time_s, sa_v) if t >= tc), default=0.0
        )
        out["q_disturbance_v"] = max(abs(v - rail) for v in q_v)
        out["q_valid"] = out["q_disturbance_v"] <= band_v
    else:
        q_edge = "rising" if bit == 1 else "falling"
        tq = _crossings(time_s, q_v, vdd / 2, q_edge)
        if tq:
            out["q_delay_s"] = tq[0] - tc
            out["q_valid"] = (
                abs(q_v[0] - (1 - bit) * vdd) <= band_v and abs(q_v[-1] - rail) <= band_v
            )
    return out


def load_geometry(rise_slew_s: float, fall_slew_s: float, settle_s: float, pad_s: float) -> dict:
    """The data-pin load deck's timeline: two up-down cycles of a linear
    ramp with the loaded ring node's measured 10-90 % slews (80 % of the
    swing in that time), each level held 1 ns, and the charge integration
    window of each transition.  The deck runs ``pad_s`` past the last window
    so the exported waveform covers it."""
    rise, fall = rise_slew_s / 0.8, fall_slew_s / 0.8
    t_a = 1.0e-9
    t_b = t_a + rise + 1.0e-9
    t_per = (t_b + fall - t_a) + 1.0e-9
    return {
        "params": {
            "t_a": t_a,
            "t_rise": rise,
            "t_b": t_b,
            "t_fall": fall,
            "t_per": t_per,
            "t_stop": t_b + t_per + fall + settle_s + pad_s,
        },
        "windows": [
            (t_a, t_a + rise + settle_s, "up"),
            (t_b, t_b + fall + settle_s, "down"),
            (t_a + t_per, t_a + t_per + rise + settle_s, "up"),
            (t_b + t_per, t_b + t_per + fall + settle_s, "down"),
        ],
    }


def data_pin_charge(time_s, d_v, i_source, vdd: float, windows) -> dict:
    """Charge the data source delivers per full-swing transition.

    ``windows`` are ``(start, stop, kind)`` intervals around each transition
    of ``d``; ``i_source`` is the current through the driving voltage source
    (positive from the pin into the source), so the charge delivered to the
    pin is minus its integral.  Returns the mean charge per rising and per
    falling transition and the equivalent capacitances ``Q / VDD``.
    """
    up, down = [], []
    for start, stop, kind in windows:
        q = -window_integral(time_s, i_source, start, stop)
        (up if kind == "up" else down).append(q)
    if not up or not down:
        raise ApertureError("need at least one rising and one falling transition")
    q_up, q_down = statistics.fmean(up), -statistics.fmean(down)
    return {
        "q_up_c": q_up,
        "q_down_c": q_down,
        "c_up_f": q_up / vdd,
        "c_down_f": q_down / vdd,
        "n_up": len(up),
        "n_down": len(down),
    }


# --------------------------------------------------------------------------
# the sweep and its window (pure)
# --------------------------------------------------------------------------


@dataclass
class Point:
    """One simulated data-to-clock offset and what the sampler did with it."""

    offset_s: float
    captured_bit: int | None
    clk_to_q_s: float | None
    nominal_offset_s: float = 0.0
    q_delay_s: float | None = None
    disturbance_v: float | None = None
    energy_sample_j: float | None = None
    t_data_s: float | None = None
    corner_id: str = ""
    # Pure extractor inputs can be prequalified; waveform inputs carry Q evidence.
    q_valid: bool = True
    q_final_v: float | None = None
    q_disturbance_v: float | None = None
    #: ``"new"`` or ``"old"`` once :func:`classify` has judged it clean, else None.
    clean: str | None = field(default=None, compare=False, repr=False)

    def as_dict(self) -> dict:
        return {
            "nominal_offset_s": self.nominal_offset_s,
            "offset_s": self.offset_s,
            "captured_bit": self.captured_bit,
            "clk_to_q_s": self.clk_to_q_s,
            "clean": self.clean,
            "q_delay_s": self.q_delay_s,
            "disturbance_v": self.disturbance_v,
            "q_valid": self.q_valid,
            "q_final_v": self.q_final_v,
            "q_disturbance_v": self.q_disturbance_v,
            "energy_sample_j": self.energy_sample_j,
            "t_data_s": self.t_data_s,
            "corner_id": self.corner_id,
        }


def classify(points, new_bit: int, *, nominal_clk_to_q_s: float) -> dict:
    """Grade every point against an independently measured settled-data capture."""
    if not math.isfinite(nominal_clk_to_q_s) or nominal_clk_to_q_s <= 0:
        raise ApertureError("the settled-data clock-to-Q must be finite and positive")
    pts = sorted(points, key=lambda p: p.offset_s)
    if len(pts) < 3:
        raise ApertureError(f"a sweep needs at least three offsets, got {len(pts)}")
    for a, b in zip(pts, pts[1:]):
        if not (math.isfinite(a.offset_s) and math.isfinite(b.offset_s)):
            raise ApertureError("offsets must be finite")
        if b.offset_s <= a.offset_s:
            raise ApertureError(
                f"offsets must be strictly increasing: {b.offset_s!r} follows {a.offset_s!r}"
            )
    for p in pts:
        if p.captured_bit not in (None, 0, 1):
            raise ApertureError(f"captured bit must be 0, 1 or None, got {p.captured_bit!r}")
        if p.captured_bit is not None and (
            p.clk_to_q_s is None or not math.isfinite(p.clk_to_q_s) or p.clk_to_q_s < 0
        ):
            raise ApertureError(
                f"a resolved point (offset {p.offset_s!r} s) must carry a finite, "
                "non-negative clock-to-Q"
            )
    limit = CLK_TO_Q_DEGRADATION * nominal_clk_to_q_s
    for p in pts:
        if p.q_valid and p.captured_bit is not None and p.clk_to_q_s <= limit:
            p.clean = "new" if p.captured_bit == new_bit else "old"
        else:
            p.clean = None
    return {
        "points": pts,
        "nominal_clk_to_q_s": nominal_clk_to_q_s,
        "clk_to_q_limit_s": limit,
    }


def extract_aperture(points, new_bit: int, *, nominal_clk_to_q_s: float) -> dict:
    """The resolution window of one data direction from its sweep.

    The window lies between the last clean capture of the new value and
    the first clean hold of the old one.  ``aperture_s`` is their distance,
    an upper bound on the true width: the setup boundary falls between the
    last clean capture and the next offset, the hold boundary between the
    offset before the first clean hold and the first clean hold.
    ``aperture_inner_s`` is the matching lower bound.  Refuses a sweep that
    does not bracket the window (its lowest offset must be a clean capture
    and its highest a clean hold), that resolves neither side, or whose
    clean captures and clean holds interleave or have unresolved gaps.
    """
    c = classify(points, new_bit, nominal_clk_to_q_s=nominal_clk_to_q_s)
    pts = c["points"]
    new_idx = [i for i, p in enumerate(pts) if p.clean == "new"]
    old_idx = [i for i, p in enumerate(pts) if p.clean == "old"]
    if not new_idx:
        raise ApertureError(
            "no capture of the new value verified at Q within the resolution limit"
        )
    if not old_idx:
        raise ApertureError(
            "non-resolving sweep: no offset holds the old value within the resolution limit"
        )
    if pts[0].clean != "new":
        raise ApertureError(
            "window not bracketed below: the lowest offset "
            f"{pts[0].offset_s!r} s is not a clean capture of the new value (captured "
            f"{pts[0].captured_bit!r}, Q valid {pts[0].q_valid}, "
            f"clock-to-Q {pts[0].clk_to_q_s!r} s)"
        )
    if pts[-1].clean != "old":
        raise ApertureError(
            "window not bracketed above: the highest offset "
            f"{pts[-1].offset_s!r} s is not a clean hold of the old value (captured "
            f"{pts[-1].captured_bit!r}, Q valid {pts[-1].q_valid}, "
            f"clock-to-Q {pts[-1].clk_to_q_s!r} s)"
        )
    i_su, i_ho = max(new_idx), min(old_idx)
    if i_su >= i_ho:
        raise ApertureError(
            "non-resolving sweep: a clean capture of the new value at "
            f"{pts[i_su].offset_s!r} s lies at or beyond the first clean hold at "
            f"{pts[i_ho].offset_s!r} s"
        )
    for plateau, expected in ((pts[:i_su], "new"), (pts[i_ho + 1 :], "old")):
        for p in plateau:
            if p.clean != expected:
                raise ApertureError(
                    f"non-resolving sweep: unresolved offset {p.offset_s!r} s "
                    f"on the clean {'capture' if expected == 'new' else 'hold'} plateau "
                    f"(captured {p.captured_bit!r}, Q valid {p.q_valid}, "
                    f"clock-to-Q {p.clk_to_q_s!r} s)"
                )
    inside = pts[i_su + 1 : i_ho]
    quarter = pts[0].offset_s + 0.25 * (pts[-1].offset_s - pts[0].offset_s)
    plateau = [p.clk_to_q_s for p in pts if p.clean == "new" and p.offset_s <= quarter]
    return {
        "last_clean_capture_offset_s": pts[i_su].offset_s,
        "first_clean_hold_offset_s": pts[i_ho].offset_s,
        "capture_bracket_s": [pts[i_su].offset_s, pts[i_su + 1].offset_s],
        "hold_bracket_s": [pts[i_ho - 1].offset_s, pts[i_ho].offset_s],
        "capture_bracket_nominal_s": [pts[i_su].nominal_offset_s, pts[i_su + 1].nominal_offset_s],
        "hold_bracket_nominal_s": [pts[i_ho - 1].nominal_offset_s, pts[i_ho].nominal_offset_s],
        "aperture_s": pts[i_ho].offset_s - pts[i_su].offset_s,
        "aperture_inner_s": max(0.0, pts[i_ho - 1].offset_s - pts[i_su + 1].offset_s),
        "nominal_clk_to_q_s": c["nominal_clk_to_q_s"],
        "clk_to_q_limit_s": c["clk_to_q_limit_s"],
        "plateau_clk_to_q_s": plateau,
        "n_points": len(pts),
        "n_inside": len(inside),
        "inside": [p.as_dict() for p in inside],
        "unresolved_offsets_s": [p.offset_s for p in inside if p.captured_bit is None],
        "disturbance_max_v": max(
            (p.disturbance_v or 0.0 for p in inside if p.captured_bit == 1 - new_bit),
            default=0.0,
        ),
        # The first clean holds sit just past the hold boundary and are the
        # most disturbed held values of the sweep, clean by the criterion or not.
        "hold_disturbance_max_v": max(
            (p.disturbance_v or 0.0 for p in pts if p.captured_bit == 1 - new_bit),
            default=0.0,
        ),
        "q_clean_hold_disturbance_max_v": max(
            (p.q_disturbance_v for p in pts if p.clean == "old"
             and p.q_disturbance_v is not None),
            default=None,
        ),
    }


def fine_offsets(aperture: dict, coarse_step_s: float, fine_step_s: float) -> list[float]:
    """Nominal offsets of the fine pass: the interior of the coarse
    intervals that bracket the window, on the fine grid, each once.

    A window narrower than one coarse step has the last clean capture and
    the first clean hold on neighbouring offsets, so both brackets are the
    same interval and its interior is simulated once."""
    n = coarse_step_s / fine_step_s
    if not math.isfinite(n) or n < 2 or abs(n - round(n)) > 1e-9:
        raise ApertureError(
            f"the coarse step ({coarse_step_s:g} s) must be a whole multiple of at "
            f"least two fine steps ({fine_step_s:g} s)"
        )
    n = int(round(n))
    out = set()
    for lo, hi in (aperture["capture_bracket_nominal_s"], aperture["hold_bracket_nominal_s"]):
        if not hi > lo:
            raise ApertureError(f"bracket [{lo!r}, {hi!r}] is empty")
        out.update(lo + k * fine_step_s for k in range(1, n))
    return sorted(out)


def plateau_energies(points) -> dict:
    """Mean sampling energy of a capture that toggles the output (the clean
    captures in the lowest quarter of the sweep) and of one that holds it
    (the clean holds in the highest quarter); :func:`classify` must have run."""
    pts = sorted(points, key=lambda p: p.offset_s)
    lo, hi = pts[0].offset_s, pts[-1].offset_s
    quarter = 0.25 * (hi - lo)
    toggle = [p.energy_sample_j for p in pts if p.clean == "new" and p.offset_s <= lo + quarter]
    hold = [p.energy_sample_j for p in pts if p.clean == "old" and p.offset_s >= hi - quarter]
    if not toggle or not hold or any(e is None for e in toggle + hold):
        raise ApertureError("the plateaus carry no sampling energies")
    return {"e_toggle_j": statistics.fmean(toggle), "e_hold_j": statistics.fmean(hold)}


def union_window(apertures: dict) -> dict:
    """The window a ring output presents: the union of the rising- and
    falling-data windows, from the earliest last-clean capture to the latest
    first-clean hold.

    ``aperture_s`` is the union's width, an upper bound as in
    :func:`extract_aperture`; ``aperture_inner_s`` is the lower bound the
    brackets of the two directions that set its ends leave (0.0 when the
    union is wider than either window by more than their brackets).
    """
    if set(apertures) != set(DIRECTIONS) or any(a is None for a in apertures.values()):
        raise ApertureError("the union needs a window for every data direction")
    first = min(apertures.values(), key=lambda a: a["last_clean_capture_offset_s"])
    last = max(apertures.values(), key=lambda a: a["first_clean_hold_offset_s"])
    start = first["last_clean_capture_offset_s"]
    end = last["first_clean_hold_offset_s"]
    if end <= start:
        raise ApertureError("the union window is empty")
    inner = last["hold_bracket_s"][0] - first["capture_bracket_s"][1]
    return {
        "start_s": start,
        "end_s": end,
        "aperture_s": end - start,
        "aperture_inner_s": max(0.0, inner),
    }


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Tuple:
    name: str
    corner: str
    temp_c: float
    vdd: float
    ring_tstop_s: float


@dataclass(frozen=True)
class MismatchConfig:
    """``bench.json``'s ``mismatch`` section: the mismatch mode's campaign
    (issue #68; :mod:`harness.sampler_mismatch`).

    ``control_record`` is the nominal record whose windows the mode's
    mismatch-off control must reproduce, and ``control_windows_s`` those
    windows per tuple and data direction: ``(last clean capture, first
    clean hold)`` as that record measured them, in ``t_data - t_clk``.
    ``draws`` seeded draws per tuple come from ``base_seed + k`` for
    ``k = 1 .. draws``; the first ``control_draws`` of them run again with
    ``mm_ok = 0`` on every device as the negative control, and the first
    ``repeat_draws`` are drawn a second time as a recorded repeat (a second
    reference deck and search of the same seed, which must give the same
    window and draw set).  Each window
    edge is searched on the ``search_step_s`` grid inside the coarse
    bracket of ``coarse_step_s`` whose grid reaches ``prior_s`` beyond
    each control boundary.
    """

    control_record: str
    control_windows_s: dict[tuple[str, str], tuple[float, float]]
    draws: int
    control_draws: int
    repeat_draws: int
    base_seed: int
    prior_s: float
    coarse_step_s: float
    search_step_s: float


@dataclass(frozen=True)
class Bench:
    design_netlists: tuple[Path, ...]
    fragments: dict[str, Path]
    tuples: tuple[Tuple, ...]
    clock: dict[str, float]
    sweep: dict[str, float | int]
    transient: dict[str, float]
    checks: dict[str, float]
    options: tuple[str, ...]
    source: Path
    mismatch: MismatchConfig | None = None

    @property
    def half_swing_s(self) -> float:
        """Half the clock pin's full-swing ramp: its 10-90 % slew is 80 % of it."""
        return self.clock["slew_10_90_s"] / 1.6


def _whole_multiple(value: float, step: float, where: str, source: Path) -> None:
    ratio = value / step
    if abs(ratio - round(ratio)) > 1e-9:
        raise BenchError(f"{source}: {where} ({value:g} s) must be a whole multiple of {step:g} s")


def load_bench(path: Path) -> Bench:
    """Load and validate ``sim/sampler-aperture/testbench/bench.json``."""
    path = Path(path)
    try:
        raw = json.loads(path.read_text(), object_pairs_hook=no_duplicate_keys)
    except (OSError, ValueError) as exc:
        raise BenchError(f"{path}: {exc}") from exc
    has_mismatch = isinstance(raw, dict) and "mismatch" in raw
    raw = _exact(
        raw,
        (
            "design_netlists",
            "fragments",
            "tuples",
            "clock",
            "sweep",
            "transient",
            "checks",
            "options",
        )
        + (("mismatch",) if has_mismatch else ()),
        "top level",
        path,
    )
    base = path.parent.parent  # paths in bench.json are relative to sim/sampler-aperture/
    if not isinstance(raw["design_netlists"], list) or not raw["design_netlists"]:
        raise BenchError(f"{path}: 'design_netlists' must be a non-empty array")
    designs = []
    for i, rel in enumerate(raw["design_netlists"]):
        if not isinstance(rel, str) or not rel.strip():
            raise BenchError(f"{path}: design_netlists[{i}] must be a non-blank string")
        p = (base / rel).resolve()
        if not p.is_file():
            raise BenchError(f"{path}: {p} is not a file")
        designs.append(p)
    # Existing bench manifests predate the settled-data control. Use the
    # shipped stimulus for them, including when replaying from another tree.
    if isinstance(raw["fragments"], dict):
        raw["fragments"].setdefault(
            "baseline", str(SIM_DIR / EXPERIMENT / "testbench" / "baseline.sp")
        )
    frags_raw = _exact(
        raw["fragments"], ("ring", "bare", "load", "static", "baseline"), "'fragments'", path
    )
    fragments = {}
    for key, rel in frags_raw.items():
        p = (base / rel).resolve()
        if not p.is_file():
            raise BenchError(f"{path}: fragments.{key}: {p} is not a file")
        fragments[key] = p
    tuples_raw = raw["tuples"]
    if not isinstance(tuples_raw, list) or not tuples_raw:
        raise BenchError(f"{path}: 'tuples' must be a non-empty array")
    names: set[str] = set()
    tuples = []
    for i, t in enumerate(tuples_raw):
        t = _exact(t, ("name", "corner", "temp_c", "vdd", "ring_tstop_s"), f"tuples[{i}]", path)
        if not isinstance(t["name"], str) or not t["name"].strip() or t["name"] in names:
            raise BenchError(f"{path}: tuples[{i}].name must be a unique non-blank string")
        names.add(t["name"])
        if not isinstance(t["corner"], str) or not t["corner"].strip():
            raise BenchError(f"{path}: tuples[{i}].corner must be a non-blank string")
        tuples.append(
            Tuple(
                name=t["name"],
                corner=t["corner"],
                temp_c=_number(t["temp_c"], f"tuples[{i}].temp_c", path, positive=_ANY),
                vdd=_number(t["vdd"], f"tuples[{i}].vdd", path),
                ring_tstop_s=_number(t["ring_tstop_s"], f"tuples[{i}].ring_tstop_s", path),
            )
        )
    clock = _exact(
        raw["clock"], ("slew_10_90_s", "high_s", "lead_s", "observe_s"), "'clock'", path
    )
    clk = {k: _number(v, f"clock.{k}", path) for k, v in clock.items()}
    half = clk["slew_10_90_s"] / 1.6
    if clk["lead_s"] <= half:
        raise BenchError(
            f"{path}: clock.lead_s must exceed half the full-swing ramp ({half:g} s) "
            "so the export starts before the clock ramp"
        )
    if clk["observe_s"] <= 3 * half + clk["high_s"]:
        raise BenchError(
            f"{path}: clock.observe_s must exceed the pulse's extent after its crossing "
            f"({3 * half + clk['high_s']:g} s) so the whole pulse and the settling are observed"
        )
    sweep = _exact(
        raw["sweep"],
        ("lo_s", "hi_s", "coarse_step_s", "fine_step_s", "edge_index", "periods"),
        "'sweep'",
        path,
    )
    sw = {
        k: _number(sweep[k], f"sweep.{k}", path)
        for k in ("hi_s", "coarse_step_s", "fine_step_s")
    }
    sw["lo_s"] = _number(sweep["lo_s"], "sweep.lo_s", path, positive=_ANY)
    if not sw["lo_s"] < sw["hi_s"]:
        raise BenchError(f"{path}: need sweep.lo_s < sweep.hi_s")
    _whole_multiple(sw["fine_step_s"], 1e-12, "sweep.fine_step_s (deck ID precision)", path)
    if sw["fine_step_s"] < 1e-12:
        raise BenchError(f"{path}: sweep.fine_step_s must be at least 1 ps for unique deck IDs")
    _whole_multiple(sw["coarse_step_s"], sw["fine_step_s"], "sweep.coarse_step_s", path)
    if sw["coarse_step_s"] < 2 * sw["fine_step_s"]:
        raise BenchError(f"{path}: sweep.coarse_step_s must be at least two fine steps")
    _whole_multiple(-sw["lo_s"], sw["coarse_step_s"], "the sweep range below 0", path)
    _whole_multiple(sw["hi_s"], sw["coarse_step_s"], "the sweep range above 0", path)
    sw["edge_index"] = _int(sweep["edge_index"], "sweep.edge_index", path, 1)
    sw["periods"] = _int(sweep["periods"], "sweep.periods", path, 1)
    tr = _exact(
        raw["transient"],
        ("tstep_s", "tmax_s", "static_tstop_s", "load_settle_s"),
        "'transient'",
        path,
    )
    transient = {k: _number(v, f"transient.{k}", path) for k, v in tr.items()}
    checks_raw = _exact(
        raw["checks"],
        (
            "min_ring_amplitude",
            "max_period_spread",
            "max_plateau_spread",
            "max_edge_shift_s",
            "max_hold_disturbance",
        ),
        "'checks'",
        path,
    )
    checks = {k: _number(v, f"checks.{k}", path, positive=False) for k, v in checks_raw.items()}
    if not 0.0 < checks["min_ring_amplitude"] < 1.0:
        raise BenchError(f"{path}: checks.min_ring_amplitude must lie in (0, 1)")
    if not 0.0 < checks["max_hold_disturbance"] < 0.5:
        raise BenchError(f"{path}: checks.max_hold_disturbance must lie in (0, 0.5)")
    options = raw["options"]
    if not isinstance(options, list) or not all(isinstance(o, str) and o.strip() for o in options):
        raise BenchError(f"{path}: 'options' must be an array of non-blank strings")
    return Bench(
        design_netlists=tuple(designs),
        fragments=fragments,
        tuples=tuple(tuples),
        clock=clk,
        sweep=sw,
        transient=transient,
        checks=checks,
        options=tuple(options),
        source=path,
        mismatch=load_mismatch(raw["mismatch"], tuples, path) if has_mismatch else None,
    )


def load_mismatch(raw, tuples: list[Tuple], path: Path) -> MismatchConfig:
    """Load and validate ``bench.json``'s ``mismatch`` section: a window per
    tuple and direction, and a search grid the coarse step fits on."""
    raw = _exact(
        raw,
        (
            "control_record",
            "control_windows_s",
            "draws",
            "control_draws",
            "repeat_draws",
            "base_seed",
            "prior_s",
            "coarse_step_s",
            "search_step_s",
        ),
        "'mismatch'",
        path,
    )
    if not isinstance(raw["control_record"], str) or not raw["control_record"].strip():
        raise BenchError(f"{path}: mismatch.control_record must be a non-blank string")
    windows_raw = raw["control_windows_s"]
    if not isinstance(windows_raw, dict):
        raise BenchError(f"{path}: 'mismatch.control_windows_s' must be an object")
    windows: dict[tuple[str, str], tuple[float, float]] = {}
    for tup in tuples:
        per_tuple = windows_raw.get(tup.name)
        if not isinstance(per_tuple, dict):
            raise BenchError(f"{path}: mismatch.control_windows_s.{tup.name} is missing")
        for direction in DIRECTIONS:
            pair = per_tuple.get(direction)
            if not isinstance(pair, list) or len(pair) != 2:
                raise BenchError(
                    f"{path}: mismatch.control_windows_s.{tup.name}.{direction} must be "
                    "[last clean capture, first clean hold] in seconds"
                )
            lo = _number(pair[0], f"mismatch.control_windows_s.{tup.name}.{direction}[0]", path, positive=_ANY)
            hi = _number(pair[1], f"mismatch.control_windows_s.{tup.name}.{direction}[1]", path, positive=_ANY)
            if not lo < hi:
                raise BenchError(
                    f"{path}: mismatch.control_windows_s.{tup.name}.{direction} must increase"
                )
            windows[(tup.name, direction)] = (lo, hi)
    cfg = MismatchConfig(
        control_record=raw["control_record"],
        control_windows_s=windows,
        draws=_int(raw["draws"], "mismatch.draws", path, 1),
        control_draws=_int(raw["control_draws"], "mismatch.control_draws", path, 1),
        repeat_draws=_int(raw["repeat_draws"], "mismatch.repeat_draws", path, 0),
        base_seed=_int(raw["base_seed"], "mismatch.base_seed", path, runner.SEED_MIN),
        prior_s=_number(raw["prior_s"], "mismatch.prior_s", path),
        coarse_step_s=_number(raw["coarse_step_s"], "mismatch.coarse_step_s", path),
        search_step_s=_number(raw["search_step_s"], "mismatch.search_step_s", path),
    )
    if cfg.control_draws > cfg.draws:
        raise BenchError(f"{path}: mismatch.control_draws must not exceed mismatch.draws")
    if cfg.repeat_draws > cfg.draws:
        raise BenchError(f"{path}: mismatch.repeat_draws must not exceed mismatch.draws")
    if cfg.base_seed + cfg.draws > runner.SEED_MAX:
        raise BenchError(f"{path}: mismatch.base_seed + draws leaves the range ngspice accepts")
    _whole_multiple(cfg.search_step_s, 1e-12, "mismatch.search_step_s (deck ID precision)", path)
    if cfg.search_step_s < 1e-12:
        raise BenchError(f"{path}: mismatch.search_step_s must be at least 1 ps for unique deck IDs")
    _whole_multiple(cfg.coarse_step_s, cfg.search_step_s, "mismatch.coarse_step_s", path)
    if cfg.coarse_step_s < 2 * cfg.search_step_s:
        raise BenchError(f"{path}: mismatch.coarse_step_s must be at least two search steps")
    _whole_multiple(cfg.prior_s, cfg.coarse_step_s, "mismatch.prior_s", path)
    if cfg.prior_s < cfg.coarse_step_s:
        raise BenchError(f"{path}: mismatch.prior_s must reach at least one coarse step")
    return cfg


def coarse_search_offsets(
    lo_s: float, hi_s: float, prior_s: float, step_s: float, grid_s: float
) -> list[float]:
    """The mismatch search's coarse grid for one window whose control
    boundaries are ``lo_s`` (last clean capture) and ``hi_s`` (first clean
    hold), as that record measured them: the boundaries snapped to the
    ``grid_s`` grid, then ``step_s`` apart from ``prior_s`` below the capture
    to at least ``prior_s`` above the hold, so both edges get a bracket."""
    lo = round(lo_s / grid_s)
    hi = round(hi_s / grid_s)
    first = lo - round(prior_s / grid_s)
    k = math.ceil((hi + round(prior_s / grid_s) - first) / (step_s / grid_s) - 1e-9)
    return [(first + i * round(step_s / grid_s)) * grid_s for i in range(k + 1)]


# --------------------------------------------------------------------------
# decks
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DeckJob:
    """One deck the bench composes, runs and reads back."""

    kind: str  # bare | ref | static | load | probe | baseline | sweep
    tb: testbench_mod.Testbench
    point: corners.PvtPoint
    outputs: tuple[str, ...]
    tup: Tuple
    direction: str = ""
    offset_s: float | None = None
    t_data_s: float | None = None
    #: ``.options seed=`` of a mismatch draw (``None``: unseeded); the deck
    #: then also carries ``listing e`` (``runner.compose_deck``).
    seed: int | None = None
    #: Whether the run's bundle keeps this deck and its log.  A search
    #: retains its reference decks (the seed acknowledgement and the draw
    #: set) and not every probe.
    retain: bool = True
    #: The mismatch mode's name for the deck's draw (``sampler_mismatch``).
    group: str = ""

    @property
    def tag(self) -> str:
        """The deck's tag: the corner name without the process corner prefix."""
        _, _, tag = self.point.corner.name.partition("-")
        return tag


#: A ``{...}`` expression of a fragment, and a parameter name inside one (not
#: a function call, nor the suffix of a number).
_EXPRESSION_RE = re.compile(r"\{([^{}]*)\}")
_PARAM_NAME_RE = re.compile(r"(?<![\w.])[A-Za-z_]\w*(?![\w(]|\s*\()")


def fragment_parameters(text: str) -> set[str]:
    """The parameter names a fragment's ``{...}`` expressions read, comments
    apart, in lower case (ngspice does not distinguish case)."""
    names: set[str] = set()
    for line in text.splitlines():
        if line.lstrip().startswith("*"):
            continue
        for expression in _EXPRESSION_RE.findall(line.split(";")[0]):
            names.update(n.lower() for n in _PARAM_NAME_RE.findall(expression))
    return names


def _testbench(bench: Bench, fragment: str, analyses, measure, params) -> testbench_mod.Testbench:
    """The testbench of one deck.  Every parameter the fragment reads must
    come from ``params`` or be one the harness defines per PVT point: only
    ngspice would otherwise notice, and the hermetic tests do not run it."""
    netlist = bench.fragments[fragment]
    supplied = {*testbench_mod.RESERVED_PVT_PARAMS, *(str(k).lower() for k in params)}
    missing = fragment_parameters(netlist.read_text()) - supplied
    if missing:
        raise BenchError(f"{netlist.name}: no value for parameter(s) {', '.join(sorted(missing))}")
    return testbench_mod.Testbench(
        directory=bench.source.parent,
        name=f"{EXPERIMENT}-{fragment}",
        manifest_bytes=bench.source.read_bytes(),
        netlist=netlist,
        # The fragments that start the ring; design_netlists[0] is the ring.
        deck_lines=(
            ring_start.start_lines(bench.design_netlists[0].read_text())
            if fragment in ("ring", "bare")
            else ()
        ),
        description=DESCRIPTION,
        claim=CLAIM,
        netlist_provenance="schematic",
        analyses=tuple(analyses),
        measure=dict(measure),
        params=dict(params),
        options=bench.options,
        evidence=BaseExtensions(
            record_kind="characterization",
            data_provenance="simulated: noise-free ngspice transient of the ring and the cell",
        ),
    )


#: ``mm_ok`` of the two cells: both 1, the PDK's own default, so every
#: nominal deck simulates the circuit it always did.
NOMINAL_MM = {"ring_mm": 1, "s_mm": 1}


def _point(tup: Tuple, tag: str, corner: corners.Corner | None = None) -> corners.PvtPoint:
    base = _corner(tup.corner) if corner is None else corner
    return corners.PvtPoint(
        corner=replace(base, name=f"{base.name}-{tag}"), temp_c=tup.temp_c, vdd=tup.vdd
    )


def reference_job(
    bench: Bench,
    tup: Tuple,
    *,
    corner: corners.Corner | None = None,
    seed: int | None = None,
    mm: dict = NOMINAL_MM,
    tag: str = "",
    retain: bool = True,
) -> DeckJob:
    """The loaded ring without a sampling edge (the ``ring_jobs`` reference
    deck for a rising data edge, the slave holding 0), under ``corner``,
    seeded with ``seed`` and with the two cells' ``mm_ok`` from ``mm``: the
    mismatch mode's per-draw reference, which gives the draw its own data
    edges and loaded period and carries the seed acknowledgement and the
    complete draw set in its log."""
    tr = bench.transient
    tran = f"tran {tr['tstep_s']:g} {tup.ring_tstop_s:g} 0 {tr['tmax_s']:g}"
    parked = tup.ring_tstop_s + 10 * bench.half_swing_s
    base = _corner(tup.corner) if corner is None else corner
    return DeckJob(
        "ref",
        _testbench(
            bench,
            "ring",
            [tran, f"wrdata {WAVE_FILE} " + " ".join(RING_VECTORS)],
            {
                "i_tracking_a": "-mean(i(vvq))",
                "sa_final_v": "v(xs.sa)[length(v(xs.sa))-1]",
                "t_end_s": "time[length(time)-1]",
            },
            _ring_params(bench, parked, 1 - NEW_BIT["up"], parked + 10 * bench.half_swing_s, mm),
        ),
        corners.PvtPoint(
            corner=replace(base, name=f"{base.name}-{tag or 'ref'}"),
            temp_c=tup.temp_c,
            vdd=tup.vdd,
            sample_seed=seed,
        ),
        (WAVE_FILE,),
        tup,
        direction="up",
        seed=seed,
        retain=retain,
    )


def _ring_params(
    bench: Bench, t_clk_s: float, old: int, t_stop_s: float, mm: dict = NOMINAL_MM
) -> dict:
    return {
        **mm,
        "t_clk": t_clk_s,
        "t_half": bench.half_swing_s,
        "t_high": bench.clock["high_s"],
        "t_stop": t_stop_s,
        "old": old,
    }


def _offset_tag(direction: str, offset_s: float, pass_name: str) -> str:
    sign = "p" if offset_s >= 0 else "m"
    return f"{pass_name}-{direction}-{sign}{abs(offset_s) * 1e12:04.0f}"


def ring_jobs(bench: Bench, tup: Tuple) -> list[DeckJob]:
    """The bare ring, the loaded reference per data direction and the cell
    alone at both data levels."""
    tr = bench.transient
    tran = f"tran {tr['tstep_s']:g} {tup.ring_tstop_s:g} 0 {tr['tmax_s']:g}"
    parked = tup.ring_tstop_s + 10 * bench.half_swing_s
    jobs = [
        DeckJob(
            "bare",
            _testbench(
                bench,
                "bare",
                [tran, f"wrdata {WAVE_FILE} " + " ".join(BARE_VECTORS)],
                {"t_end_s": "time[length(time)-1]"},
                {"ring_mm": NOMINAL_MM["ring_mm"]},
            ),
            _point(tup, "bare"),
            (WAVE_FILE,),
            tup,
        )
    ]
    for direction in DIRECTIONS:
        jobs.append(
            DeckJob(
                "ref",
                _testbench(
                    bench,
                    "ring",
                    [tran, f"wrdata {WAVE_FILE} " + " ".join(RING_VECTORS)],
                    {
                        "i_tracking_a": "-mean(i(vvq))",
                        "sa_final_v": "v(xs.sa)[length(v(xs.sa))-1]",
                        "t_end_s": "time[length(time)-1]",
                    },
                    _ring_params(
                        bench, parked, 1 - NEW_BIT[direction], parked + 10 * bench.half_swing_s
                    ),
                ),
                _point(tup, f"ref-{direction}"),
                (WAVE_FILE,),
                tup,
                direction=direction,
            )
        )
    for bit in (0, 1):
        jobs.append(
            DeckJob(
                "static",
                _testbench(
                    bench,
                    "static",
                    [
                        f"tran {tr['tstep_s']:g} {tr['static_tstop_s']:g} 0 {tr['tmax_s']:g}",
                        f"wrdata {WAVE_FILE} " + " ".join(STATIC_VECTORS),
                    ],
                    {
                        "i_static_a": "i(vvq)[length(i(vvq))-1]",
                        "q_final_v": "v(q)[length(v(q))-1]",
                    },
                    {"d_lev": bit * tup.vdd, **NOMINAL_MM},
                ),
                _point(tup, f"static{bit}"),
                (WAVE_FILE,),
                tup,
            )
        )
    return jobs


def baseline_job(bench: Bench, tup: Tuple, direction: str) -> DeckJob:
    """Pulse the loaded cell with its input held at the new rail since DC."""
    tr, clk = bench.transient, bench.clock
    tc = clk["lead_s"]
    stop = tc + clk["observe_s"]
    return DeckJob(
        "baseline",
        _testbench(
            bench,
            "baseline",
            [
                f"tran {tr['tstep_s']:g} {stop:g} 0 {tr['tmax_s']:g}",
                f"wrdata {WAVE_FILE} " + " ".join(BASELINE_VECTORS),
            ],
            {"t_end_s": "time[length(time)-1]"},
            _ring_params(bench, tc, 1 - NEW_BIT[direction], stop),
        ),
        _point(tup, f"baseline-{direction}"),
        (WAVE_FILE,),
        tup,
        direction=direction,
    )


def load_job(bench: Bench, tup: Tuple, rise_slew_s: float, fall_slew_s: float) -> DeckJob:
    """The cell alone, its data pin driven by the loaded ring node's edge rates."""
    tr = bench.transient
    geometry = load_geometry(rise_slew_s, fall_slew_s, tr["load_settle_s"], 2 * tr["tstep_s"])
    return DeckJob(
        "load",
        _testbench(
            bench,
            "load",
            [
                f"tran {tr['tstep_s']:g} {geometry['params']['t_stop']:g} 0 {tr['tmax_s']:g}",
                f"wrdata {WAVE_FILE} " + " ".join(LOAD_VECTORS),
            ],
            {"t_end_s": "time[length(time)-1]"},
            {**geometry["params"], **NOMINAL_MM},
        ),
        _point(tup, "load"),
        (WAVE_FILE,),
        tup,
    )


def sweep_jobs(
    bench: Bench,
    tup: Tuple,
    direction: str,
    t_data_s: float,
    offsets,
    pass_name: str,
    *,
    corner: corners.Corner | None = None,
    seed: int | None = None,
    mm: dict = NOMINAL_MM,
    retain: bool = True,
    vectors=SWEEP_VECTORS,
    from_start: bool = False,
) -> list[DeckJob]:
    """One deck per nominal offset: the ring, the cell and one sampling pulse.

    The offset is ``t_data - t_clk``, so a positive one puts the clock pin's
    crossing before the data edge and a negative one after it.  ``corner``
    replaces the tuple's process corner (the mismatch mode loads its
    ``*_mismatch`` twin); ``seed`` seeds the deck's draws; ``mm`` sets the
    two cells' ``mm_ok``; ``retain`` says whether the bundle keeps the deck;
    ``vectors`` is what the deck exports."""
    tr, clk = bench.transient, bench.clock
    old = 1 - NEW_BIT[direction]
    base = _corner(tup.corner) if corner is None else corner
    jobs = []
    for off in offsets:
        t_clk = t_data_s - off
        t_stop = t_clk + clk["observe_s"]
        start = 0.0 if from_start else t_clk - clk["lead_s"]
        analyses = [
            f"tran {tr['tstep_s']:g} {t_stop:g} {start:g} {tr['tmax_s']:g}",
            f"wrdata {WAVE_FILE} " + " ".join(vectors),
        ]
        jobs.append(
            DeckJob(
                "sweep",
                _testbench(
                    bench,
                    "ring",
                    analyses,
                    {
                        "sa_final_v": "v(xs.sa)[length(v(xs.sa))-1]",
                        "q_final_v": "v(q)[length(v(q))-1]",
                        "t_end_s": "time[length(time)-1]",
                    },
                    _ring_params(bench, t_clk, old, t_stop + 10 * bench.half_swing_s, mm),
                ),
                corners.PvtPoint(
                    corner=replace(base, name=f"{base.name}-{_offset_tag(direction, off, pass_name)}"),
                    temp_c=tup.temp_c,
                    vdd=tup.vdd,
                    sample_seed=seed,
                ),
                (WAVE_FILE,),
                tup,
                direction=direction,
                offset_s=off,
                t_data_s=t_data_s,
                seed=seed,
                retain=retain,
            )
        )
    return jobs


def coarse_offsets(lo_s: float, hi_s: float, step_s: float) -> list[float]:
    """The coarse grid from ``lo_s`` to ``hi_s`` at ``step_s``, both on it."""
    n = int(round((hi_s - lo_s) / step_s))
    return [round(lo_s + k * step_s, 15) for k in range(n + 1)]


#: Per data direction: the kind of the ring's other edges that fall near the clock.
_OTHER_EDGES = {"up": "down", "down": "up"}


def sweep_limits(
    neighbours: dict,
    clock_delay_s: dict,
    direction: str,
    *,
    lo_cap_s: float,
    hi_cap_s: float,
    step_s: float,
) -> dict:
    """One data direction's coarse sweep limits, from the half-periods around
    its reference edge (:func:`neighbour_distances`) and the clock delay of
    the other edge kind.

    A ``direction`` edge at ``offset`` puts the ring's next edge of the
    other kind at ``offset + half after`` and its previous one at
    ``offset - half before``.  An edge of that other kind reaches the latch
    together with the clock at ``clock_delay_s[other]``, so at the lower
    limit the next edge's arrival at the latch lies
    an estimated :data:`NEXT_EDGE_CLEARANCE_S` after the clock's (ignored) and at the
    upper limit the previous edge's lies :data:`PREVIOUS_EDGE_CLEARANCE_S`
    before it (taken).  Each limit is snapped inward to the coarse grid and
    kept inside the configured extent ``[lo_cap_s, hi_cap_s]``.  A range
    under three coarse offsets cannot be swept: ``usable`` is then ``False``
    and ``reason`` says so; the derivation is returned either way.
    """
    other = _OTHER_EDGES[direction]
    after, before = neighbours["after_s"], neighbours["before_s"]
    delay = clock_delay_s[other]
    derived_lo = delay - after + NEXT_EDGE_CLEARANCE_S
    derived_hi = delay + before - PREVIOUS_EDGE_CLEARANCE_S
    # Snapped inward, on the coarse grid, to the picosecond the deck IDs take.
    snap_lo = round(math.ceil(derived_lo / step_s - 1e-9) * step_s, 15)
    snap_hi = round(math.floor(derived_hi / step_s + 1e-9) * step_s, 15)
    lo = lo_cap_s if lo_cap_s > snap_lo else snap_lo
    hi = hi_cap_s if hi_cap_s < snap_hi else snap_hi
    n = max(int(round((hi - lo) / step_s)) + 1, 0)
    out = {
        "lo_s": lo,
        "hi_s": hi,
        "derived_lo_s": derived_lo,
        "derived_hi_s": derived_hi,
        "capped_lo": lo_cap_s > snap_lo,
        "capped_hi": hi_cap_s < snap_hi,
        "half_after_s": after,
        "half_before_s": before,
        "other_direction": other,
        "clock_delay_s": delay,
        "next_edge_clearance_s": NEXT_EDGE_CLEARANCE_S,
        "previous_edge_clearance_s": PREVIOUS_EDGE_CLEARANCE_S,
        "n_points": n,
        "usable": n >= 3,
    }
    if not out["usable"]:
        out["reason"] = (
            f"no range clear of the ring's other edges: with the {other} edge's clock "
            f"delay at {_ps(delay)} and half-periods of {_ps(after)} after and "
            f"{_ps(before)} before the swept edge, the next {other} edge reaches the "
            f"latch an estimated {_ps(NEXT_EDGE_CLEARANCE_S)} after the clock only from offset "
            f"{_ps(derived_lo)} and the previous one was taken "
            f"{_ps(PREVIOUS_EDGE_CLEARANCE_S)} before it only up to "
            f"{_ps(derived_hi)}, which leaves {n} coarse offsets "
            f"inside the configured extent"
        )
    return out


def unsearched_direction(direction: str, reason: str) -> dict:
    """Record a skipped sweep and the reason it was skipped."""
    return {
        "aperture": None,
        "error": reason,
        "points": [],
        "energy": None,
        "checks": [{"name": f"window_bracketed_{direction}", "pass": False, "detail": reason}],
    }


def probe_job(bench: Bench, tup: Tuple, direction: str, t_data_s: float) -> DeckJob:
    """The clock-delay probe of one data direction: a sweep deck at offset 0
    that also exports the cell's data input buffer output."""
    job = sweep_jobs(
        bench, tup, direction, t_data_s, [0.0], "p", vectors=PROBE_VECTORS, from_start=True
    )[0]
    return replace(job, kind="probe")


# --------------------------------------------------------------------------
# reading the decks back
# --------------------------------------------------------------------------


def _ok(outcome: DeckOutcome) -> None:
    if outcome.result.status != "ok":
        raise ApertureError(f"{outcome.job.point.corner_id} is not ok: {outcome.result.message}")


def _wave(outcome: DeckOutcome, names) -> tuple[list[float], dict[str, list[float]]]:
    _ok(outcome)
    return _columns(outcome.files[WAVE_FILE], names)


def read_ring(outcome: DeckOutcome, tup: Tuple, periods: int) -> dict:
    """A free-running ring deck as :func:`ring_summary`."""
    t, v = _wave(outcome, BARE_VECTORS)
    return ring_summary(t, v["v(out)"], tup.vdd, periods)


def read_probe(outcome: DeckOutcome, tup: Tuple, direction: str, *, max_edge_shift_s=None) -> dict:
    """A clock-delay probe deck as :func:`clock_path`, with its deck's id."""
    t, v = _wave(outcome, PROBE_VECTORS)
    try:
        path = clock_path(
            t,
            v["v(out)"],
            v["v(clk)"],
            v["v(xs.di)"],
            v["v(xs.c0)"],
            tup.vdd,
            direction=direction,
            t_data_s=outcome.job.t_data_s,
            max_edge_shift_s=max_edge_shift_s,
        )
    except ApertureError as exc:
        path = {"error": str(exc)}
    path["corner_id"] = outcome.job.point.corner_id
    return path


def read_reference(
    outcome: DeckOutcome, tup: Tuple, bench: Bench, direction: str, *, complete_swing: bool = True
) -> dict:
    """The loaded ring without a sampling edge: period, slews, the data edge
    of interest, the tracking power and how well the slave held its bit."""
    t, v = _wave(outcome, RING_VECTORS)
    periods, edge_index = bench.sweep["periods"], bench.sweep["edge_index"]
    summary = ring_summary(t, v["v(out)"], tup.vdd, periods, complete_swing=complete_swing)
    kind = "rising_edges_s" if direction == "up" else "falling_edges_s"
    if len(summary[kind]) < edge_index:
        raise ApertureError(f"{outcome.job.point.corner_id}: fewer than {edge_index} {kind}")
    edges = summary["rising_edges_s"]
    first = next(i for i, tt in enumerate(t) if tt >= edges[-periods - 1])
    last = max(i for i, tt in enumerate(t) if tt <= edges[-1])
    i_supply = v["i(vvq)"]
    measured = outcome.result.measurements.get("i_tracking_a")
    whole = -statistics.fmean(i_supply)
    if measured is None or abs(measured - whole) > 1e-15 + 1e-3 * abs(measured):
        raise ApertureError(
            f"{outcome.job.point.corner_id}: the deck's own mean supply current {measured!r} A "
            f"disagrees with the waveform's {whole!r} A"
        )
    rail = (1 - NEW_BIT[direction]) * tup.vdd
    summary.update(
        {
            "t_data_s": summary[kind][edge_index - 1],
            "p_tracking_w": -tup.vdd * statistics.fmean(i_supply[first : last + 1]),
            "hold_disturbance_v": max(abs(x - rail) for x in v["v(xs.sa)"]),
            "time_s": t,
            "i_supply_a": i_supply,
        }
    )
    return summary


def read_static(outcome: DeckOutcome, tup: Tuple) -> dict:
    """The cell's supply current at rest, cross-checked against the deck's
    own measurement of its last sample."""
    t, v = _wave(outcome, STATIC_VECTORS)
    i = v["i(vvq)"][-1]
    measured = outcome.result.measurements.get("i_static_a")
    if measured is None or abs(measured - i) > 1e-15 + 1e-3 * abs(i):
        raise ApertureError(
            f"{outcome.job.point.corner_id}: the deck's own static current {measured!r} A "
            f"disagrees with the waveform's last sample {i!r} A"
        )
    return {
        "i_static_a": i,
        "p_static_w": -tup.vdd * i,
        "q_final_v": v["v(q)"][-1],
        "sa_final_v": v["v(xs.sa)"][-1],
    }


def read_baseline(outcome: DeckOutcome, bench: Bench) -> dict:
    """Verify the control captured the held bit on both slave and loaded Q."""
    t, v = _wave(outcome, BASELINE_VECTORS)
    vdd, new = outcome.job.tup.vdd, NEW_BIT[outcome.job.direction]
    tc = _crossings(t, v["v(clk)"], vdd / 2, "rising")
    sa, q = v["v(xs.sa)"], v["v(q)"]
    result = {"corner_id": outcome.job.point.corner_id, "clk_to_q_s": None}
    if (
        len(tc) != 1
        or t[0] > tc[0] - bench.clock["lead_s"] + EXPORT_SLACK_S
        or t[-1] < tc[0] + bench.clock["observe_s"] - EXPORT_SLACK_S
    ):
        result["error"] = "settled-data control lacks the clock edge or the full observation window"
        return result
    for node, values in (("slave", sa), ("Q", q)):
        crossings = _crossings(t, values, vdd / 2, "rising" if new else "falling")
        if (
            rail_bit(values[0], vdd) != 1 - new or rail_bit(values[-1], vdd) != new
            or not crossings or crossings[0] < tc[0]
        ):
            result["error"] = f"settled-data control lacks a clocked {node} toggle to the new rail"
            return result
        # rail_bit is one-sided, so an overshoot passes it; settle_time would
        # then report the end of the observation as a delay.
        if abs(values[-1] - new * vdd) > VALID_BAND * vdd:
            result["error"] = (
                f"settled-data control's {node} ends outside {VALID_BAND:g} of VDD "
                "of the new rail"
            )
            return result
    result["clk_to_q_s"] = settle_time(t, sa, new * vdd, VALID_BAND * vdd, tc[0])
    return result


def read_load(
    outcome: DeckOutcome, tup: Tuple, bench: Bench, rise_slew_s: float, fall_slew_s: float
) -> dict:
    """The charge the data source delivers per transition, as equivalent
    capacitances at the data pin."""
    t, v = _wave(outcome, LOAD_VECTORS)
    tr = bench.transient
    return data_pin_charge(
        t,
        v["v(d)"],
        v["i(vd)"],
        tup.vdd,
        load_geometry(rise_slew_s, fall_slew_s, tr["load_settle_s"], 2 * tr["tstep_s"])["windows"],
    )


def read_sweep(
    outcome: DeckOutcome,
    tup: Tuple,
    direction: str,
    reference: dict,
    lead_s: float,
    observe_s: float,
    *,
    max_edge_shift_s: float | None = None,
) -> tuple[Point, dict]:
    """One sweep deck as a :class:`Point`, with the sampling energy.

    The energy is the cell's supply charge over the export window less the
    same interval of the reference deck (the same ring and cell, no pulse):
    what the sampling edge alone cost.  ``reference`` may be ``None``: the
    mismatch mode's searches read no energy.
    """
    t, v = _wave(outcome, SWEEP_VECTORS)
    res = sample_point(
        t,
        v["v(out)"],
        v["v(clk)"],
        v["v(xs.sa)"],
        v["v(q)"],
        tup.vdd,
        direction=direction,
        t_data_s=outcome.job.t_data_s,
        max_edge_shift_s=max_edge_shift_s,
    )
    # The energy window is the export window itself (the solver writes its first
    # interpolated sample one step after the requested start).
    tc = res["t_clk_s"]
    if not (
        tc - lead_s - EXPORT_SLACK_S <= t[0] <= tc - lead_s + EXPORT_SLACK_S
        and tc + observe_s - EXPORT_SLACK_S <= t[-1]
    ):
        raise ApertureError(
            f"{outcome.job.point.corner_id}: the export window [{t[0]:.6e}, {t[-1]:.6e}] s does "
            f"not cover [{tc - lead_s:.6e}, {tc + observe_s:.6e}] s"
        )
    e_window = -tup.vdd * window_integral(t, v["i(vvq)"], t[0], t[-1])
    e_reference = (
        -tup.vdd * window_integral(reference["time_s"], reference["i_supply_a"], t[0], t[-1])
        if reference is not None
        else None
    )
    return Point(
        offset_s=res["offset_s"],
        captured_bit=res["captured_bit"],
        clk_to_q_s=res["clk_to_q_s"],
        nominal_offset_s=outcome.job.offset_s,
        q_delay_s=res["q_delay_s"],
        disturbance_v=res["disturbance_v"],
        q_valid=res["q_valid"],
        q_final_v=res["q_final_v"],
        q_disturbance_v=res["q_disturbance_v"],
        energy_sample_j=(
            e_window - e_reference if e_reference is not None else None
        ),
        t_data_s=res["t_data_s"],
        corner_id=outcome.job.point.corner_id,
    ), {"e_window_j": e_window, "e_reference_j": e_reference, "t_clk_s": tc}


# --------------------------------------------------------------------------
# the bench
# --------------------------------------------------------------------------


def _ps(value: float, digits: int = 1) -> str:
    return f"{value * 1e12:.{digits}f} ps"


def _sci(value, digits: int = 3) -> str:
    if value is None or not math.isfinite(float(value)):
        return "n/a"
    return f"{float(value):.{digits}e}"


def _fj(value: float) -> str:
    return f"{value * 1e15:.2f} fJ"


def _uw(value: float) -> str:
    return f"{value * 1e6:.3f} uW"


def _nw(value: float) -> str:
    return f"{value * 1e9:.3f} nW"


def _ff(value: float) -> str:
    return f"{value * 1e15:.2f} fF"


def _spread(values) -> float:
    return (max(values) - min(values)) / statistics.median(values)


def ring_checks(bench: Bench, tup: Tuple, bare: dict, refs: dict) -> list[dict]:
    """The ring decks' own checks: rails, a settled period, a slave that holds."""
    c = bench.checks
    summaries = {"bare": bare, **{f"ref-{d}": r for d, r in refs.items()}}
    amplitude = {
        name: s["out_min_v"] <= (1 - c["min_ring_amplitude"]) * tup.vdd
        and s["out_max_v"] >= c["min_ring_amplitude"] * tup.vdd
        for name, s in summaries.items()
    }
    spreads = {name: (s["t0_max_s"] - s["t0_min_s"]) / s["t0_s"] for name, s in summaries.items()}
    holds = {d: r["hold_disturbance_v"] / tup.vdd for d, r in refs.items()}
    return [
        {
            "name": "ring_reaches_both_rails",
            "pass": all(amplitude.values()),
            "detail": "; ".join(
                f"{name} {s['out_min_v']:.3f} / {s['out_max_v']:.3f} V of a {tup.vdd:g} V rail"
                for name, s in summaries.items()
            )
            + f" (low <= {1 - c['min_ring_amplitude']:g}, high >= "
            f"{c['min_ring_amplitude']:g} of VDD)",
        },
        {
            "name": "ring_period_settled",
            "pass": all(x <= c["max_period_spread"] for x in spreads.values()),
            "detail": "; ".join(
                f"{name} {_ps(s['t0_s'], 3)} over {bench.sweep['periods']} periods, "
                f"spread {spreads[name]:.2e}"
                for name, s in summaries.items()
            )
            + f" (spread <= {c['max_period_spread']:g})",
        },
        {
            "name": "sampler_holds_between_edges",
            "pass": all(x <= c["max_hold_disturbance"] for x in holds.values()),
            "detail": "; ".join(
                f"holding {1 - NEW_BIT[d]} while the ring runs: slave node leaves its rail by "
                f"{holds[d]:.2e} of VDD" for d in DIRECTIONS
            )
            + f" (<= {c['max_hold_disturbance']:g})",
        },
    ]


NOT_SEARCHED = (
    "the loaded ring's output does not reach both rails on every edge, so there is no "
    "data edge to sweep a sampling clock against and no slew to drive the cell-alone "
    "decks at"
)


def drives_sampler(refs: dict, vdd: float, min_amplitude: float) -> bool:
    """Whether the loaded ring can be searched: its output reaches both rails
    on the bench's own ``min_ring_amplitude`` criterion and runs a complete
    10-90 % transition on each of the last edges, in both data directions."""
    return all(
        r["out_min_v"] <= (1 - min_amplitude) * vdd
        and r["out_max_v"] >= min_amplitude * vdd
        and r["rise_slew_s"] is not None
        and r["fall_slew_s"] is not None
        for r in refs.values()
    )


def unsearched() -> dict:
    """The two data directions of a tuple whose window was not searched."""
    return {d: unsearched_direction(d, NOT_SEARCHED) for d in DIRECTIONS}


def direction_result(
    bench: Bench,
    tup: Tuple,
    direction: str,
    points,
    *,
    with_fine: bool,
    t_data_ref_s: float,
    baseline: dict,
) -> dict:
    """One data direction: its window, energies and checks from its points."""
    c = bench.checks
    ordered = sorted(points, key=lambda p: p.offset_s)
    shifts = [abs(p.t_data_s - t_data_ref_s) for p in ordered]
    edge_check = {
        "name": f"data_edge_unchanged_by_pulse_{direction}",
        "pass": max(shifts) <= c["max_edge_shift_s"],
        "detail": (
            f"the sampling pulse moves the swept ring edge by at most {_ps(max(shifts), 3)} "
            f"across {len(ordered)} decks (<= {_ps(c['max_edge_shift_s'])})"
        ),
    }
    try:
        if "error" in baseline:
            raise ApertureError(baseline["error"])
        aperture = extract_aperture(
            ordered, NEW_BIT[direction], nominal_clk_to_q_s=baseline["clk_to_q_s"]
        )
    except ApertureError as exc:
        return {
            "aperture": None,
            "error": str(exc),
            "points": [p.as_dict() for p in ordered],
            "energy": None,
            "checks": [
                {"name": f"window_bracketed_{direction}", "pass": False, "detail": str(exc)},
                edge_check,
            ],
        }
    plateau = aperture["plateau_clk_to_q_s"]
    spread = _spread(plateau)
    checks = [
        {
            "name": f"window_bracketed_{direction}",
            "pass": True,
            "detail": (
                f"last clean capture at offset {_ps(aperture['last_clean_capture_offset_s'])}, "
                f"first clean hold at {_ps(aperture['first_clean_hold_offset_s'])}, "
                f"{aperture['n_inside']} offsets inside, "
                f"{len(aperture['unresolved_offsets_s'])} never resolved"
            ),
        },
        {
            "name": f"plateau_delay_stable_{direction}",
            "pass": spread <= c["max_plateau_spread"],
            "detail": (
                f"{len(plateau)} setup-plateau captures, clock-to-Q {_ps(min(plateau))} to "
                f"{_ps(max(plateau))}, spread {spread:.2e} (<= {c['max_plateau_spread']:g})"
            ),
        },
        edge_check,
    ]
    if with_fine:
        # Each boundary lies between a clean and a non-clean offset; after the
        # fine pass both neighbours of each boundary are fine-step apart on
        # the grid the fine pass simulated.  The nominal offsets are judged,
        # not the measured ones: the sampling pulse moves the swept ring edge
        # by a fraction of a picosecond, so a measured gap is one fine step
        # plus that shift.
        fine = bench.sweep["fine_step_s"]
        gaps = [
            hi - lo
            for lo, hi in (
                aperture["capture_bracket_nominal_s"],
                aperture["hold_bracket_nominal_s"],
            )
        ]
        resolved = max(gaps) <= fine + 1e-18
        checks.append(
            {
                "name": f"fine_pass_resolved_boundaries_{direction}",
                "pass": resolved,
                "detail": (
                    f"window {_ps(aperture['aperture_s'], 2)} (lower bound "
                    f"{_ps(aperture['aperture_inner_s'], 2)}): each boundary within "
                    f"{_ps(fine)} of a simulated offset"
                    if resolved
                    else f"window {_ps(aperture['aperture_s'], 2)}, lower bound "
                    f"{_ps(aperture['aperture_inner_s'], 2)}: a boundary is more than "
                    f"{_ps(fine)} from its neighbours"
                ),
            }
        )
    try:
        energy = plateau_energies(ordered)
    except ApertureError as exc:
        energy = None
        checks.append({"name": f"plateau_energies_{direction}", "pass": False, "detail": str(exc)})
    return {
        "aperture": aperture,
        "points": [p.as_dict() for p in ordered],
        "energy": energy,
        "checks": checks,
    }


def tuple_result(
    bench: Bench,
    tup: Tuple,
    bare: dict,
    refs: dict,
    static: list[dict],
    load: dict | None,
    directions: dict,
    *,
    with_fine: bool,
    halves: dict | None = None,
    clock_path: dict | None = None,
) -> dict:
    """Everything the record states for one tuple, with its checks.

    ``halves`` is the loaded ring's :func:`half_periods` and ``clock_path``
    each direction's :func:`read_probe`. Both are ``None`` when the loaded
    ring fails the drive check before any probes run."""
    c = bench.checks
    loaded = refs["up"]
    checks = ring_checks(bench, tup, bare, refs)
    for d in DIRECTIONS:
        checks += directions[d]["checks"]
    union, sizing = None, None
    if all(directions[d]["aperture"] is not None for d in DIRECTIONS):
        union = union_window({d: directions[d]["aperture"] for d in DIRECTIONS})
        ratio = {
            d: loaded["t0_s"] / (2 * directions[d]["aperture"]["aperture_s"]) for d in DIRECTIONS
        }
        ratio_union = loaded["t0_s"] / (2 * union["aperture_s"])
        holds = ratio_union >= SIZING_MARGIN
        sizing = {
            "margin": SIZING_MARGIN,
            "ratio": ratio,
            "ratio_union": ratio_union,
            "required_period_s": 2 * union["aperture_s"] * SIZING_MARGIN,
            "holds": holds,
        }
        checks.append(
            {
                "name": "ring_period_covers_aperture",
                "pass": holds,
                "detail": (
                    f"loaded T_0 {_ps(loaded['t0_s'], 2)} against 2 A_s margin = "
                    f"{_ps(sizing['required_period_s'], 2)} for the union window "
                    f"{_ps(union['aperture_s'], 2)} (T_0 / 2 A_s = {ratio_union:.2f} against "
                    f"margin {SIZING_MARGIN:g}; per direction "
                    + ", ".join(f"{d} {ratio[d]:.2f}" for d in DIRECTIONS)
                    + ")"
                ),
            }
        )
    energies = [directions[d]["energy"] for d in DIRECTIONS if directions[d]["energy"]]
    energy = None
    if energies:
        p_static = max(s["p_static_w"] for s in static)
        p_tracking = statistics.fmean(r["p_tracking_w"] for r in refs.values())
        # A balanced stream averages both data directions, whose toggle
        # costs differ: one direction alone states no aggregate (its own
        # figures stay in ``directions``).
        e_toggle = e_hold = e_sample = None
        if len(energies) == len(DIRECTIONS):
            e_toggle = statistics.fmean(e["e_toggle_j"] for e in energies)
            e_hold = statistics.fmean(e["e_hold_j"] for e in energies)
            e_sample = statistics.fmean(
                0.5 * (e["e_toggle_j"] + e["e_hold_j"]) for e in energies
            )
        energy = {
            "e_toggle_j": e_toggle,
            "e_hold_j": e_hold,
            "e_sample_balanced_j": e_sample,
            "p_tracking_w": p_tracking,
            "p_static_w": p_static,
            "e_per_sample_at_fs_j": (
                e_sample + p_tracking / FS_MIN_HZ if e_sample is not None else None
            ),
            "fs_hz": FS_MIN_HZ,
            "load_capacitance_f": LOAD_F,
            "load_toggle_energy_j": LOAD_F * tup.vdd**2,
        }
    return {
        "tuple": tup.name,
        "corner": tup.corner,
        "temp_c": tup.temp_c,
        "vdd": tup.vdd,
        "ring": {
            "t0_loaded_s": loaded["t0_s"],
            "t0_bare_s": bare["t0_s"],
            "t0_ratio": loaded["t0_s"] / bare["t0_s"],
            "rise_slew_s": loaded["rise_slew_s"],
            "fall_slew_s": loaded["fall_slew_s"],
            "out_min_v": loaded["out_min_v"],
            "out_max_v": loaded["out_max_v"],
            "n_edges": loaded["n_edges"],
            "hold_disturbance_v": {d: refs[d]["hold_disturbance_v"] for d in DIRECTIONS},
            "t_data_s": {d: refs[d]["t_data_s"] for d in DIRECTIONS},
            "edge_index": bench.sweep["edge_index"],
            "half_periods": halves,
        },
        "clock_path": clock_path,
        "static": static,
        "load": load,
        "directions": directions,
        "union": union,
        "sizing": sizing,
        "energy": energy,
        "fine_pass": with_fine,
        "searched": any(d["points"] for d in directions.values()),
        "checks": checks,
    }


def check_max_workers(backend, max_workers) -> None:
    """Refuse a ``--max-workers`` that no klt request could carry; both of
    the bench's modes stage it on the fleet's pool or a local-parallel one."""
    if max_workers is not None and (
        backend == klt_request.LOCAL
        or isinstance(max_workers, bool)
        or not isinstance(max_workers, int)
        or max_workers < 1
    ):
        raise BenchError(
            "--max-workers stages a worker limit on a klt request: it needs "
            "--backend batch or local-parallel, and a positive integer"
        )


def run_bench(
    sim_dir: Path | None = None,
    workdir: Path | None = None,
    *,
    backend=None,
    max_workers=None,
    tuples=None,
    ring=None,
    no_write=False,
    allow_toolchain_drift=False,
    timeout_s=DEFAULT_TIMEOUT_S,
    which=shutil.which,
    pdk_finder=sg13g2.find_sg13g2_pdk,
    osdi_support=None,
    run_point=runner.run_point,
    submitter=None,
    ngspice_version=runner.ngspice_version,
    supersedes="",
    mismatch=False,
    draws: int | None = None,
    max_units_per_job: int | None = None,
    max_concurrent_jobs: int | None = None,
    capacity_wait_s: float | None = None,
    resume: Path | None = None,
    compare_record: str | None = None,
) -> dict:
    """Run the three phases and return the bench report (see :func:`main`).

    ``ring`` is a starved-ring netlist to drive the sampler in place of the
    one ``bench.json`` names (issue #67: a re-sizing candidate).
    ``max_workers`` is staged on every klt request and ``capacity_wait_s``
    is how long each fleet launch waits out a capacity refusal before the
    run fails (``klt_request``'s default when ``None``).

    ``mismatch`` runs the bench's mismatch mode instead (issue #68,
    :mod:`harness.sampler_mismatch`), with ``draws`` draws per tuple in
    place of ``bench.json``'s ``mismatch.draws``, its fleet rounds split
    into jobs of at most ``max_units_per_job`` decks, -- ``resume``, the
    scratch workspace of an earlier run -- its finished rounds replayed, and
    -- ``compare_record``, an earlier mismatch record's id -- its resolved
    searches compared with that record's."""
    if capacity_wait_s is not None and (
        isinstance(capacity_wait_s, bool)
        or not isinstance(capacity_wait_s, (int, float))
        or not math.isfinite(capacity_wait_s)
        or capacity_wait_s < 0
    ):
        raise BenchError(
            f"capacity_wait_s must be a non-negative number of seconds, got {capacity_wait_s!r}"
        )
    if resume is not None and not mismatch:
        raise BenchError("--resume requires --mismatch")
    if compare_record is not None and not mismatch:
        raise BenchError("--compare-record requires --mismatch")
    if mismatch:
        from . import sampler_mismatch

        return sampler_mismatch.run_campaign(
            sim_dir,
            workdir,
            backend=backend,
            max_workers=max_workers,
            tuples=tuples,
            no_write=no_write,
            allow_toolchain_drift=allow_toolchain_drift,
            timeout_s=timeout_s,
            which=which,
            pdk_finder=pdk_finder,
            osdi_support=osdi_support,
            run_point=run_point,
            submitter=submitter,
            ngspice_version=ngspice_version,
            supersedes=supersedes,
            draws=draws,
            max_units_per_job=max_units_per_job,
            max_concurrent_jobs=max_concurrent_jobs,
            capacity_wait_s=capacity_wait_s,
            resume=resume,
            compare=compare_record,
        )

    def tune(bench):
        check_max_workers(backend, max_workers)
        if ring is not None:
            netlist = Path(ring).resolve()
            if not netlist.is_file():
                raise BenchError(f"--ring: {netlist} is not a file")
            if ".subckt sro_ring " not in netlist.read_text():
                raise BenchError(f"--ring: {netlist} does not define sro_ring")
            bench = replace(bench, design_netlists=(netlist, *bench.design_netlists[1:]))
        for name, value in (
            ("--max-units-per-job", max_units_per_job),
            ("--max-concurrent-jobs", max_concurrent_jobs),
        ):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 1
            ):
                raise BenchError(f"{name} must be a positive integer")
        if max_concurrent_jobs is not None and max_units_per_job is None:
            raise BenchError("--max-concurrent-jobs needs --max-units-per-job")
        return bench

    run = BenchRun(
        EXPERIMENT,
        sim_dir,
        workdir,
        error=ApertureError,
        run_decks=run_decks,
        timeout_s=timeout_s,
        backend=backend,
        max_workers=max_workers,
        max_units_per_job=max_units_per_job,
        max_concurrent_jobs=max_concurrent_jobs,
        capacity_wait_s=capacity_wait_s,
        supersedes=supersedes,
        allow_toolchain_drift=allow_toolchain_drift,
        which=which,
        run_point=run_point,
        submitter=submitter,
    )
    if not run.resolve(
        load=load_bench,
        designs=lambda bench: bench.design_netlists,
        tuples=tuples,
        no_write=no_write,
        tune=tune,
        pdk_finder=pdk_finder,
        osdi_support=osdi_support,
        ngspice_version=ngspice_version,
    ):
        return run.report
    bench = run.bench
    design_sha = {
        p.relative_to(run.sim_dir.parent).as_posix(): hashlib.sha256(text.encode()).hexdigest()
        for p, text in zip(bench.design_netlists, run.design_texts)
    }

    lead, observe = bench.clock["lead_s"], bench.clock["observe_s"]
    coarse_step, fine_step = bench.sweep["coarse_step_s"], bench.sweep["fine_step_s"]
    periods = bench.sweep["periods"]
    try:
        results = []
        sweep_outcomes: list[DeckOutcome] = []
        ring_by_tag = {
            o.job.point.corner.name: o
            for o in run.phase("ring", [j for tup in bench.tuples for j in ring_jobs(bench, tup)])
        }
        loaded = {}
        for tup in bench.tuples:
            prefix = f"{_corner(tup.corner).name}-"
            bare = read_ring(ring_by_tag[prefix + "bare"], tup, periods)
            refs = {
                d: read_reference(
                    ring_by_tag[prefix + f"ref-{d}"], tup, bench, d, complete_swing=False
                )
                for d in DIRECTIONS
            }
            static = [read_static(ring_by_tag[prefix + f"static{b}"], tup) for b in (0, 1)]
            loaded[tup.name] = (
                bare,
                refs,
                static,
                drives_sampler(refs, tup.vdd, bench.checks["min_ring_amplitude"]),
            )
        # The clock-delay probes, one deck per direction for every tuple
        # whose ring can be searched: they place each direction's sweep.
        probe_by_tag = {}
        searchable = [tup for tup in bench.tuples if loaded[tup.name][3]]
        if searchable:
            probe_out = run.phase(
                "probe",
                [
                    probe_job(bench, tup, d, loaded[tup.name][1][d]["t_data_s"])
                    for tup in searchable
                    for d in DIRECTIONS
                ],
            )
            sweep_outcomes += probe_out
            probe_by_tag = {(o.job.tup.name, o.job.direction): o for o in probe_out}
        for tup in bench.tuples:
            bare, refs, static, searchable_ring = loaded[tup.name]
            if not searchable_ring:
                # A ring that cannot drive the sampler has no window to
                # search: no sweep deck is run for this tuple, and what the
                # ring does under the load is graded and recorded instead.
                results.append(
                    tuple_result(
                        bench, tup, bare, refs, static, None, unsearched(), with_fine=False
                    )
                )
                continue
            path = {
                d: read_probe(
                    probe_by_tag[(tup.name, d)],
                    tup,
                    d,
                    max_edge_shift_s=bench.checks["max_edge_shift_s"],
                )
                for d in DIRECTIONS
            }
            halves = half_periods(refs["up"], periods)
            probe_errors = [f"{d}: {p['error']}" for d, p in path.items() if "error" in p]
            if probe_errors:
                reason = "clock-delay probe unresolved (" + ", ".join(probe_errors) + ")"
                limits = {d: {"usable": False, "reason": reason} for d in DIRECTIONS}
            else:
                limits = {
                    d: sweep_limits(
                        neighbour_distances(refs[d], d),
                        {k: p["clock_delay_s"] for k, p in path.items()},
                        d,
                        lo_cap_s=bench.sweep["lo_s"],
                        hi_cap_s=bench.sweep["hi_s"],
                        step_s=coarse_step,
                    )
                    for d in DIRECTIONS
                }
            swept = [d for d in DIRECTIONS if limits[d]["usable"]]
            coarse_jobs = [
                load_job(bench, tup, refs["up"]["rise_slew_s"], refs["up"]["fall_slew_s"])
            ]
            coarse_jobs.extend(baseline_job(bench, tup, d) for d in swept)
            coarse_jobs += [
                j
                for d in swept
                for j in sweep_jobs(
                    bench,
                    tup,
                    d,
                    refs[d]["t_data_s"],
                    coarse_offsets(limits[d]["lo_s"], limits[d]["hi_s"], coarse_step),
                    "c",
                )
            ]
            coarse_out = run.phase("coarse-" + tup.name, coarse_jobs)
            load = read_load(
                coarse_out[0], tup, bench, refs["up"]["rise_slew_s"], refs["up"]["fall_slew_s"]
            )
            sweep_outcomes += coarse_out[1:]
            baselines = {
                o.job.direction: read_baseline(o, bench) for o in coarse_out if o.job.kind == "baseline"
            }
            coarse_points = {
                d: [
                    read_sweep(o, tup, d, refs[d], lead, observe)[0]
                    for o in coarse_out
                    if o.job.kind == "sweep" and o.job.direction == d
                ]
                for d in swept
            }
            coarse = {
                d: direction_result(
                    bench,
                    tup,
                    d,
                    coarse_points[d],
                    with_fine=False,
                    t_data_ref_s=refs[d]["t_data_s"],
                    baseline=baselines[d],
                )
                for d in swept
            }
            fine_out: list[DeckOutcome] = []
            if coarse and all(r["aperture"] is not None for r in coarse.values()):
                fine_out = run.phase(
                    "fine-" + tup.name,
                    [
                        j
                        for d in swept
                        for j in sweep_jobs(
                            bench,
                            tup,
                            d,
                            refs[d]["t_data_s"],
                            fine_offsets(coarse[d]["aperture"], coarse_step, fine_step),
                            "f",
                        )
                    ],
                )
                sweep_outcomes += fine_out
            directions = {}
            for d in DIRECTIONS:
                if d not in swept:
                    directions[d] = unsearched_direction(d, limits[d]["reason"])
                elif not fine_out:
                    directions[d] = coarse[d]
                else:
                    fine_points = [
                        read_sweep(o, tup, d, refs[d], lead, observe)[0]
                        for o in fine_out
                        if o.job.direction == d
                    ]
                    directions[d] = direction_result(
                        bench,
                        tup,
                        d,
                        coarse_points[d] + fine_points,
                        with_fine=True,
                        t_data_ref_s=refs[d]["t_data_s"],
                        baseline=baselines[d],
                    )
                directions[d]["limits"] = limits[d]
                if d in baselines:
                    directions[d]["baseline"] = baselines[d]
            results.append(
                tuple_result(
                    bench,
                    tup,
                    bare,
                    refs,
                    static,
                    load,
                    directions,
                    with_fine=bool(fine_out),
                    halves=halves,
                    clock_path=path,
                )
            )
        run.report["tuples"] = results
    except (ApertureError, klt_request.KltSimError) as exc:
        return run.aborted(exc)
    if run.drift_refused():
        return run.report
    run.judge([c for r in results for c in r["checks"]])
    run.report["_outcomes"] = sweep_outcomes
    run.report["_design_sha"] = design_sha
    run.report["_dispatches"] = run.dispatches
    if no_write:
        return run.report

    # The grid identifies individual measurements. The physical tuples describe
    # process coverage independently of the number of offsets. A run without
    # probe or sweep decks keeps the ring decks as its grid.
    grid = sweep_outcomes or list(ring_by_tag.values())
    sweep_tb = grid[0].job.tb
    points = [o.job.point for o in grid]
    sweep_results = [o.result for o in grid]
    record = run.build_record(
        sweep_tb,
        points,
        sweep_results,
        render_evidence(run.record_id, design_sha, results, run.dispatches, bench),
        statistical_convention=STATISTICAL_CONVENTION,
        subset_reason=SUBSET_REASON,
        pvt_points=[
            corners.PvtPoint(_corner(tup.corner), tup.temp_c, tup.vdd) for tup in bench.tuples
        ],
    )
    payload = json.dumps(
        {
            "record_id": run.record_id,
            "design_sha256": design_sha,
            "criterion": CRITERION,
            "sweep_limits": LIMITS_NOTE,
            "dispatches": run.dispatches,
            "toolchain": run.toolchain,
            "bench": str(bench.source.relative_to(run.sim_dir.parent)),
            "tuples": results,
        },
        indent=2,
        default=str,
    )
    return run.publish(record, [(run.bundle / "evidence" / f"{EXPERIMENT}.json", payload)])


# --------------------------------------------------------------------------
# the record
# --------------------------------------------------------------------------


def _window_cell(aperture: dict) -> str:
    if aperture is None:
        return "not resolved"
    return (
        f"[{_ps(aperture['last_clean_capture_offset_s'])}, "
        f"{_ps(aperture['first_clean_hold_offset_s'])}]"
    )


def _width(aperture: dict) -> str:
    return _ps(aperture["aperture_s"], 2) if aperture else "n/a"


def render_evidence(
    record_id: str, design_sha: dict, results, dispatches, bench: Bench
) -> list[str]:
    """The record's evidence as Markdown lines for the core's renderer."""
    from . import HARNESS_VERSION

    clk, sw, tr = bench.clock, bench.sweep, bench.transient
    probes = sum(2 for r in results if r.get("clock_path"))
    lines = [
        "**CHARACTERIZATION, not acceptance.** Measured values with provenance for the "
        "sampler-resolution constraint of the sizing law (spec/target-spec.md section 3, "
        "constraint 2; spec open item 2). No spec row is checked, edited or claimed met; "
        "`A_s` here is the candidate cell's measured window, and the ring count N stays open.",
        "",
        "- **Design**: "
        + " and ".join(f"`{rel}`, sha256 `{sha}`" for rel, sha in design_sha.items())
        + " -- the candidate sampler cell (data input buffer, three-inverter clock buffer, "
        "two transmission-gate master-slave latches, output buffer; device sizes and reasons "
        "in design/sampler/README.md) and the series-starved ring whose output "
        "node drives it (the ring's netlist is the first design above)",
        f"- **Harness**: v{HARNESS_VERSION}; bench `sim/sampler-aperture/testbench/bench.json`",
        "- **Stimulus**: the data pin is the loaded ring's own `out` node in each sweep "
        "deck; the clock pin is a rail-to-rail PWL with a 10-90 % slew of "
        f"{clk['slew_10_90_s'] * 1e9:g} ns (the spec's slowest allowed input slew), one rising "
        f"edge per deck held high {clk['high_s'] * 1e9:g} ns; the output is loaded with "
        f"{LOAD_F * 1e15:g} fF (spec, Loads); the cell has its own supply source; the slave "
        "latch starts holding the old bit through `.ic` (the state a previous sampling edge "
        "leaves), so no priming pulse is needed",
        f"- **Offset**: ``t_data - t_clk``, each deck's measured 50 % crossings; `up` is a "
        f"rising data edge, `down` a falling one, each the ring's {sw['edge_index']}-th edge "
        "of that kind after start-up",
        f"- **Sweep**: coarse at {_ps(sw['coarse_step_s'], 0)} from the lower to the upper "
        "limit each tuple and direction derives from the loaded ring's own half-periods "
        "and the clock delay its probe deck measures (per tuple, below), never beyond "
        f"{_ps(sw['lo_s'], 0)} to {_ps(sw['hi_s'], 0)}; then {_ps(sw['fine_step_s'])} "
        "inside the two coarse intervals that bracket the window. The waveform is exported "
        f"from {clk['lead_s'] * 1e9:g} ns before to {clk['observe_s'] * 1e9:g} ns after the "
        f"clock pin's crossing on a {tr['tstep_s'] * 1e12:g} ps grid",
        f"- **Sweep limits**: {LIMITS_NOTE}.",
        f"- **Resolution criterion**: {CRITERION}.",
        f"- **Noise**: {NOISE_NOTE}",
        "- **Where each phase ran**: " + phase_lines(dispatches),
        f"- **Physical coverage**: {len(results)} PVT tuples, with "
        f"{sum(len(d['points']) for r in results for d in r['directions'].values())} "
        f"offset-sweep decks and {probes} clock-delay probes at offset 0, plus "
        f"{sum('baseline' in d for r in results for d in r['directions'].values())} "
        "settled-data controls",
        f"- **Scope**: {SUBSET_REASON}.",
        "",
        "### Summary per tuple",
        "",
        "| Tuple | `T_0` loaded | `T_0` bare | loaded / bare | out rise / fall (10-90 %) | "
        "window `up` (ps) | `A_s` `up` | window `down` (ps) | `A_s` `down` | union window (ps) | "
        "`A_s` union | `T_0` / (2 `A_s`) union | vs margin 1.5 | nominal clk-to-Q `up` / `down` | "
        "tracking power | static power | data-pin load up / down | `E` toggle / hold | "
        "`E` per sample at 8.0 MHz |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        lines.append(_summary_row(r))
    lines += [
        "",
        "Offsets and windows are ``t_data - t_clk`` in ps: data before the clock pin's "
        "crossing is negative. A window runs from the last offset that still captures the new "
        "value cleanly to the first that holds the old value cleanly; `A_s` is that span (an "
        "upper bound within one sweep step). The union of the two data directions is the "
        "aperture a ring output presents, since it carries both. `T_0` / (2 `A_s`) is compared "
        "with the sizing law's margin, `M` = 1.5: the constraint `T_0 >= 2 A_s M` holds when "
        "the ratio is at least the margin. Energy: the cell's supply charge of one sampling "
        "pulse (both clock edges) less the same interval of the reference deck without it. "
        "That difference is the pulse's own cost less the tracking energy it saves by holding "
        "the master while the clock is high, which varies with where the ring's edges fall in "
        "the window (about one ring edge's worth, a few fJ); toggle = the output changes, "
        "hold = it does not, each the mean over both data directions. Per sample at 8.0 MHz "
        "adds the tracking energy over one sample period, including leakage. Tracking power "
        "is measured with the clock parked low (the master transparent all of the time, an "
        "upper bound for a clock whose high time holds it). The output's 50 fF costs `C VDD^2` each time it "
        "charges, so a rising toggle costs more than a falling one.",
        "",
    ]
    for r in results:
        lines += _tuple_lines(r)
    lines += ["### Checks", ""]
    for c in (y for x in results for y in x["checks"]):
        lines.append(f"- {'PASS' if c['pass'] else '**FAIL**'} `{c['name']}`: {c['detail']}")
    lines.append("")
    return lines


def _summary_row(r: dict) -> str:
    ring, dirs = r["ring"], r["directions"]
    union, sizing, energy, load = r["union"], r["sizing"], r["energy"], r["load"]
    ap = {d: dirs[d]["aperture"] for d in DIRECTIONS}
    static = _nw(max(s["p_static_w"] for s in r["static"]))
    balanced = energy is not None and energy["e_sample_balanced_j"] is not None
    cells = [
        f"`{r['corner']}` / {r['temp_c']:g} C / {r['vdd']:.2f} V",
        _ps(ring["t0_loaded_s"], 2),
        _ps(ring["t0_bare_s"], 2),
        f"{ring['t0_ratio']:.3f}",
        (
            f"{_ps(ring['rise_slew_s'], 0)} / {_ps(ring['fall_slew_s'], 0)}"
            if ring["rise_slew_s"] is not None
            else "incomplete"
        ),
        _window_cell(ap["up"]),
        _width(ap["up"]),
        _window_cell(ap["down"]),
        _width(ap["down"]),
        f"[{_ps(union['start_s'])}, {_ps(union['end_s'])}]" if union else "n/a",
        _ps(union["aperture_s"], 2) if union else "n/a",
        f"{sizing['ratio_union']:.2f}" if sizing else "n/a",
        ("**holds**" if sizing["holds"] else "**fails**") if sizing else "n/a",
    ]
    if ap["up"] and ap["down"]:
        cells.append(
            f"{_ps(ap['up']['nominal_clk_to_q_s'], 0)} / "
            f"{_ps(ap['down']['nominal_clk_to_q_s'], 0)}"
        )
    else:
        cells.append("n/a")
    cells += [
        _uw(energy["p_tracking_w"]) if energy else "n/a",
        static,
        f"{_ff(load['c_up_f'])} / {_ff(load['c_down_f'])}" if load else "not run",
        f"{_fj(energy['e_toggle_j'])} / {_fj(energy['e_hold_j'])}" if balanced else "n/a",
        _fj(energy["e_per_sample_at_fs_j"]) if balanced else "n/a",
    ]
    return "| " + " | ".join(cells) + " |"


def _tuple_lines(r: dict) -> list[str]:
    ring, dirs, union, sizing, energy = (
        r["ring"], r["directions"], r["union"], r["sizing"], r["energy"],
    )
    static_max = _nw(max(s["p_static_w"] for s in r["static"]))
    complete = ring["rise_slew_s"] is not None and ring["fall_slew_s"] is not None
    slews = (
        f"10-90 % rise {_ps(ring['rise_slew_s'])}, fall {_ps(ring['fall_slew_s'])}"
        if complete
        else f"no complete 10-90 % transition (at most {ring['out_max_v'] / r['vdd']:.3f} of VDD)"
    )
    load = r["load"]
    out = [
        f"### Tuple `{r['tuple']}`: `{r['corner']}` / {r['temp_c']:g} C / {r['vdd']:.2f} V",
        "",
        f"- **Ring**: loaded `T_0` {_ps(ring['t0_loaded_s'], 3)} (bare ring "
        f"{_ps(ring['t0_bare_s'], 3)}, ratio {ring['t0_ratio']:.3f}); loaded output swing "
        f"{ring['out_min_v']:.3f} to {ring['out_max_v']:.3f} V, {slews}; {ring['n_edges']} rising "
        f"edges in the run; the reference data edges are at "
        + ", ".join(f"{d} {_ps(ring['t_data_s'][d], 3)}" for d in DIRECTIONS)
        + f" after start-up (the ring's {ring['edge_index']}-th of each kind)",
    ]
    if r["clock_path"]:
        out.append(_limits_line(r))
    out += [
        f"- **Cell at rest**: supply current "
        + " and ".join(
            f"{_sci(s['i_static_a'], 2)} A at data {i}" for i, s in enumerate(r["static"])
        )
        + f" (static power at most {static_max})"
        + (
            f"; with the clock parked and the master tracking the ring, "
            f"{_uw(energy['p_tracking_w'])}"
            if energy
            else ""
        ),
        f"- **Data-pin load**: charge per rising transition {_sci(load['q_up_c'], 3)} C "
        f"({_ff(load['c_up_f'])}), per falling transition {_sci(load['q_down_c'], 3)} C "
        f"({_ff(load['c_down_f'])}); the cell alone, its data pin driven at the loaded ring "
        "node's edge rates, clock parked (master transparent)"
        if load
        else "- **Data-pin load**: not measured: the cell-alone decks are driven at the loaded "
        "ring's edge rates, which this ring does not have",
    ]
    if energy and energy["e_sample_balanced_j"] is None:
        measured = "; ".join(
            f"`{d}` toggling {_fj(e['e_toggle_j'])}, holding {_fj(e['e_hold_j'])}"
            for d, e in ((d, dirs[d]["energy"]) for d in DIRECTIONS)
            if e
        )
        out.append(
            f"- **Energy**: one sampling pulse, {measured}. The balanced-stream energy per "
            "sample is unavailable: it averages both data directions, and only one has "
            "plateau energies"
        )
    elif energy:
        out.append(
            f"- **Energy**: one sampling pulse with the output toggling "
            f"{_fj(energy['e_toggle_j'])}, holding {_fj(energy['e_hold_j'])}; the 50 fF output "
            f"load alone is {_fj(energy['load_toggle_energy_j'])} per toggle; per sample at "
            f"{energy['fs_hz'] / 1e6:g} MHz with a balanced stream "
            f"{_fj(energy['e_per_sample_at_fs_j'])} (half toggle, half hold, plus tracking "
            "energy over one sample period; the tracking power is an upper bound, "
            "measured with the master transparent all of the time)"
        )
    for d in DIRECTIONS:
        out += _direction_lines(d, dirs[d])
    if union and sizing:
        out.append(
            f"- **Union window**: [{_ps(union['start_s'])}, {_ps(union['end_s'])}], "
            f"`A_s` {_ps(union['aperture_s'], 2)} (lower bound "
            f"{_ps(union['aperture_inner_s'], 2)}); "
            f"loaded `T_0` {_ps(ring['t0_loaded_s'], 2)} against 2 `A_s` margin = "
            f"{_ps(sizing['required_period_s'], 2)}: `T_0` / (2 `A_s`) = "
            f"{sizing['ratio_union']:.2f} against margin {sizing['margin']:g}, so the sizing "
            f"law's constraint 2 {'holds' if sizing['holds'] else 'fails'} at this tuple. "
            "Characterization, not acceptance."
        )
    elif r.get("searched", True):
        out.append("- **Union window**: not resolved; see the failed window check below.")
    else:
        reason = dirs["up"]["error"]
        if r["clock_path"] and all("error" not in p for p in r["clock_path"].values()):
            reason = "neither direction has three coarse offsets clear of the ring's other edges"
        out.append(
            f"- **Union window**: not searched: {reason}. "
            "No offset sweep ran at this tuple, so `A_s` is not measured for this ring and cell."
        )
    out.append("")
    return out


def _limits_line(r: dict) -> str:
    """The tuple's half-periods, the clock delays its probes measured and
    each direction's sweep limits with what set them."""
    halves, path, dirs = r["ring"]["half_periods"], r["clock_path"], r["directions"]

    def probe(d):
        p = path[d]
        if "error" in p:
            return f"`{d}` unresolved ({p['error']})"
        slew = p["data_slew_at_latch_s"]
        slew_text = _ps(slew, 0) if slew is not None else "unavailable"
        return (
            f"`{d}` {_ps(p['clock_delay_s'])} (clock buffer {_ps(p['clock_buffer_delay_s'])} "
            f"after the pin, data buffer {_ps(p['data_buffer_delay_s'])} after the ring node, "
            f"data edge 10-90 % slew at the latch {slew_text})"
        )

    def swept(d):
        lim = dirs[d]["limits"]
        if not lim["usable"]:
            return f"`{d}` not searched: {lim['reason']}"
        other = lim["other_direction"]
        text = (
            f"`{d}` sweeps {_ps(lim['lo_s'], 0)} to {_ps(lim['hi_s'], 0)}"
            f" (derived {_ps(lim['derived_lo_s'])} to {_ps(lim['derived_hi_s'])}; the "
            f"next `{other}` edge is estimated to reach the latch at least "
            f"{_ps(lim['next_edge_clearance_s'], 0)} after the clock at the lower limit, "
            f"the previous one at least "
            f"{_ps(lim['previous_edge_clearance_s'], 0)} before it at the upper)"
            f", the reference edge's opposite crossings {_ps(lim['half_before_s'])} before "
            f"and {_ps(lim['half_after_s'])} after it"
        )
        caps = [
            side
            for side, flag in (("below", lim["capped_lo"]), ("above", lim["capped_hi"]))
            if flag
        ]
        return text + (f"; the configured extent bounds it {' and '.join(caps)}" if caps else "")

    return (
        f"- **Sweep limits**: loaded half-periods high {_ps(halves['t_high_s'])}, low "
        f"{_ps(halves['t_low_s'])}; clock delay at the latch, the offset at which an edge "
        "and the clock reach it together (probe decks at offset 0): "
        + "; ".join(probe(d) for d in DIRECTIONS)
        + ". "
        + "; ".join(swept(d) for d in DIRECTIONS)
    )


def _direction_lines(direction: str, d: dict) -> list[str]:
    ap = d["aperture"]
    if ap is None:
        if not d["points"]:
            return [f"- **Window `{direction}`**: not searched: {d['error']}"]
        lim = d.get("limits")
        where = (
            f" inside its sweep's limits ({_ps(lim['lo_s'], 0)} to {_ps(lim['hi_s'], 0)}, "
            "clear of the ring's other edges)"
            if lim and lim["usable"]
            else ""
        )
        return [f"- **Window `{direction}`**: not resolved{where}: {d['error']}"]
    setup = -ap["last_clean_capture_offset_s"]
    setup_bracket = sorted(-x for x in ap["capture_bracket_s"])
    hold = ap["first_clean_hold_offset_s"]
    hold_bracket = ap["hold_bracket_s"]
    lines = [
        f"- **Window `{direction}`** (a {'rising' if direction == 'up' else 'falling'} data "
        f"edge): last clean capture at offset {_ps(ap['last_clean_capture_offset_s'], 2)}, "
        f"first clean hold at {_ps(ap['first_clean_hold_offset_s'], 2)}; `A_s` "
        f"{_ps(ap['aperture_s'], 2)} (lower bound {_ps(ap['aperture_inner_s'], 2)}); nominal "
        f"clock-to-Q {_ps(ap['nominal_clk_to_q_s'])}, resolution limit "
        f"{_ps(ap['clk_to_q_limit_s'])}; {ap['n_inside']} offsets inside, "
        f"{len(ap['unresolved_offsets_s'])} never resolved; the largest disturbance of a held "
        f"value inside the window {ap['disturbance_max_v']:.3f} V, of any held value in the "
        f"sweep {ap['hold_disturbance_max_v']:.3f} V. "
        "Maximum loaded Q deviation from the old rail on clean holds: "
        f"{_or_na(ap['q_clean_hold_disturbance_max_v'], 1.0, 6)} V. "
        "Pin-referenced: setup time "
        f"{_ps(setup, 2)} (between {_ps(setup_bracket[0], 2)} and {_ps(setup_bracket[1], 2)}), "
        f"hold time {_ps(hold, 2)} (between {_ps(hold_bracket[0], 2)} and "
        f"{_ps(hold_bracket[1], 2)}); their sum is the width, whatever the clock buffer's "
        "delay does to the split",
    ]
    low = ap["last_clean_capture_offset_s"] - 60e-12
    high = ap["first_clean_hold_offset_s"] + 60e-12
    near = [p for p in d["points"] if low <= p["offset_s"] <= high]
    lines += [
        f"  Points within 60 ps of the window ({len(near)} of {len(d['points'])}; every point "
        "is in `evidence/sampler-aperture.json`):",
        "",
        "| offset (ps) | nominal (ps) | captured | clk-to-Q (ps) | pin-to-Q (ps) | "
        "slave disturbance (V) | Q disturbance (V) | Q valid | `E` sample (fJ) | clean |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for p in near:
        bit = {None: "unresolved", 0: "0", 1: "1"}[p["captured_bit"]]
        lines.append(
            f"| {p['offset_s'] * 1e12:.2f} | {p['nominal_offset_s'] * 1e12:.0f} | {bit} | "
            + _or_na(p["clk_to_q_s"], 1e12, 1)
            + " | "
            + _or_na(p["q_delay_s"], 1e12, 1)
            + " | "
            + _or_na(p["disturbance_v"], 1.0, 3)
            + " | "
            + _or_na(p["q_disturbance_v"], 1.0, 6)
            + f" | {'yes' if p['q_valid'] else 'no'}"
            + f" | {p['energy_sample_j'] * 1e15:.2f} | {p['clean'] or 'inside'} |"
        )
    lines.append("")
    return lines


def _or_na(value, scale: float, digits: int) -> str:
    return f"{value * scale:.{digits}f}" if value is not None else "n/a"


def format_report(report: dict) -> str:
    if report.get("mode") == "mismatch":
        from . import sampler_mismatch

        return sampler_mismatch.format_campaign(report)
    lines = [f"== sg13g2-trng sampler-aperture bench ({report['experiment']}) =="]
    if "reason" in report:
        lines.append(f"ERROR: {report['reason']}")
    elif "skipped" in report:
        lines.append(f"SKIP: {report['skipped']}")
    else:
        lines.append(f"PDK: {report['pdk']['variant']} {report['pdk']['version']}")
        lines.append(f"ngspice: {report['ngspice']}")
        if "scratch_workspace" in report:
            lines.append(f"scratch workspace: {report['scratch_workspace']}")
        for r in report.get("tuples", []):
            if "checks" not in r:
                continue
            union, ring = r["union"], r["ring"]
            a_s = _ps(union["aperture_s"], 2) if union else "n/a"
            ratio = f"{r['sizing']['ratio_union']:.2f}" if r["sizing"] else "n/a"
            lines.append(
                f"  {r['tuple']:<16} T0={_ps(ring['t0_loaded_s'], 1)} "
                f"up={_window_cell(r['directions']['up']['aperture'])} "
                f"down={_window_cell(r['directions']['down']['aperture'])} "
                f"As_union={a_s} T0/(2As)={ratio} "
                f"{'holds' if r['sizing'] and r['sizing']['holds'] else 'FAILS'}"
            )
            ranges = []
            for d in DIRECTIONS:
                limits = r["directions"][d].get("limits")
                if limits:
                    span = (
                        f"{_ps(limits['lo_s'], 0)}..{_ps(limits['hi_s'], 0)}"
                        if limits["usable"]
                        else "not searched"
                    )
                    ranges.append(f"{d}={span}")
            if ranges:
                lines.append(f"  {'':<16} sweep {' '.join(ranges)}")
        for c in report.get("checks", []):
            lines.append(f"  {'PASS' if c['pass'] else 'FAIL'}  {c['name']}: {c['detail']}")
        if report.get("record"):
            lines.append(f"record: {report['record']} ({report['status']})")
    lines.append(f"RESULT: {report['status'].upper()}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    return cli_main(
        argv,
        run_bench,
        format_report,
        prog="python3 -m harness.sampler_aperture",
        description="sampler-aperture bench: run the loaded ring, sweep the data-to-clock "
        "offset for a rising and a falling data edge and extract the paired setup/hold "
        "resolution window at the fixed tuples.",
        timeout_s=DEFAULT_TIMEOUT_S,
        backends=("auto", "local", klt_request.LOCAL_PARALLEL, "batch"),
        options=(
            (
                "--max-workers",
                dict(
                    type=int,
                    help="worker limit staged on every klt request: the fleet's batch pool "
                    "or the local-parallel one",
                ),
            ),
            (
                "--capacity-wait-s",
                dict(
                    type=float,
                    default=None,
                    help="seconds each fleet launch waits out a capacity refusal "
                    "(default 600)",
                ),
            ),
            (
                "--ring",
                dict(default=None, help="a starved-ring netlist to drive the sampler in place "
                "of the one bench.json names (issue #67: a re-sizing candidate)"),
            ),
            (
                "--mismatch",
                dict(
                    action="store_true",
                    help="run the mismatch mode (issue #68): seeded local-mismatch draws of "
                    "the sampler's devices, each window found by a bracketing search",
                ),
            ),
            (
                "--draws",
                dict(
                    type=int,
                    help="mismatch mode: draws per tuple instead of bench.json's mismatch.draws",
                ),
            ),
            (
                "--max-units-per-job",
                dict(
                    type=int,
                    help="batch: split each phase's deck list into fleet jobs of at most "
                    "this many decks, so no job outlives the fleet's whole-job ceiling "
                    "(klt sim merges the shards into one report)",
                ),
            ),
            (
                "--max-concurrent-jobs",
                dict(
                    type=int,
                    help="batch, with --max-units-per-job: shards in flight at once "
                    "(each then waits for capacity on its own)",
                ),
            ),
            (
                "--resume",
                dict(
                    type=Path,
                    metavar="WORKSPACE",
                    help="mismatch mode: the scratch workspace of an earlier run of this "
                    "campaign; each round that left a complete klt report there is replayed "
                    "from it and only the rest run",
                ),
            ),
            (
                "--compare-record",
                dict(
                    metavar="RECORD",
                    help="compare against mismatch evidence in corners/RECORD for every "
                    "selected tuple. Missing evidence stops the run before simulation. "
                    "Reproduction requires a resolved search and matching windows and draw-set digests",
                ),
            ),
        ),
    )


if __name__ == "__main__":
    sys.exit(main())

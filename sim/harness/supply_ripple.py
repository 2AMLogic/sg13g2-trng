"""Supply-ripple bench: does the starved ring lock to a tone on its supply?

BLOCK-SPECIFIC runner on top of the generic core (issue #105).  It
characterizes and accepts nothing: no spec row is checked and no row is
claimed met, and no entropy is claimed.  It is the first bench behind the
``INJ`` row (spec/target-spec.md): "with +-30 mV sinusoidal VDD ripple ...
the H-RAW floor holds or the first health-test trip gates conditioned
output".  A ring that locks to the ripple stops being random, so the bench
asks the question before it, per fixed PVT tuple:

1. **controls**: the same ring with no ripple (``amp = 0``), noise-free and
   with the calibrated noise.  The noise-free control gives the
   free-running period ``T_0`` the tone grid is built on; the noise-on
   control gives the free ring's period jitter ``sigma_1``, which sets the
   noise-on bound of the lock criterion, and must itself read *free*.
2. **tones**: a sinusoidal source in series with VDD, ``amp sin(2 pi f t)``
   with ``f = (n/m) f_0 (1 + delta)``, named ``n:m`` for ``n`` tone cycles
   per ``m`` ring periods in one beat (1:1 is ``f``, 1:2 is ``f/2``, 2:1 is
   ``2f``, 1:5 is ``f/5``), at offsets ``delta`` of the free-running
   frequency.  At the spec's 30 mV every point runs noise-on (the verdict)
   and noise-free (the deterministic control beside it); a large tone is the
   positive control; the lock range against amplitude is swept noise-free at
   the other amplitudes; and the 30 mV decks run again at half the time
   step, ``nt`` and ``na`` unchanged, so every verdict is checked against
   the step.

The ring is a parameter: ``--candidate NAME`` takes a netlist of
``bench.json``'s ``candidates`` table in place of the committed cell and
``--ring PATH`` any netlist defining ``sro_ring``; the calibrated noise
amplitude is the committed cell's own, so another ring needs ``--na``.

**Lock criterion** (stated numerically in every record).  The rising edges
of the ring output at ``VDD/2`` in the window (the first ``periods`` edges
after ``settle_s``) are ``t_k``.  The beat phase of edge ``k`` against the
tone is ``Psi_k = 2 pi m f (t_k - t_0)`` wrapped to ``(-pi, pi]``, which is
constant when the ring runs ``m`` periods per ``n`` tone cycles: the
period's deterministic intra-beat pattern (each of the ``m`` edges of a
beat sits at its own tone phase) is removed by taking each edge's deviation
from the circular mean of its class ``k mod m``.  The ring is **locked**
when the peak deviation over the window is at most a bound: ``Phi_off``
(``criterion.quiet_bound_deg``) for a noise-free deck, whose only departure
from a lock is drift, and ``Phi_on = walk_fraction x 360 sigma_1 sqrt(N)
/ T_0`` for a noise-on deck, a stated fraction of the free ring's expected
random-walk spread over the ``N`` window edges (a free random walk stays
inside 0.4 of its rms spread with probability about 6e-4).  Otherwise it is
**free**.  A frequency error (the mean period against the locked period)
and the peak and rms deviation are recorded beside every verdict, with the
edge times, so a reader recomputes each one.

**Health tests.**  One locked and one free case feed
``verification/health_model.py`` (RCT and APT at the spec's cutoffs) with
sampled bits from a stated model built from the simulated phase, because
one APT window at 8 MHz is 128 us and a transient holds a few hundred ns:
the free case is a random walk of white period jitter at the measured
``sigma_1``, the locked case an AR(1) residual fitted to the simulated beat
phase about its measured class means.  The locked case is a spec-amplitude
noise-on verdict point that locks; when none does, a locked deck of the
large-tone control group stands in, labelled with its amplitude, and when
nothing locks the record says no locked case was available.  Whether the
tests trip is recorded; a balanced periodic lock can pass (spec "Bounded
claims", F7).

**Cost.**  The record gives the measured seconds per deck and what the
``INJ`` row's sweep would cost at that rate, with the deck length a low
tone needs.

Every deck is composed by the core (``runner.compose_deck``) with the
design netlist inlined through the ``extra_subckts`` hook.  A multi-deck
phase goes to the batch fleet as one ``klt sim`` request
(``harness.klt_request``); ``--backend local`` keeps everything on this
host.  The record is append-only under ``sim/supply-ripple/records/`` with
its bundle under ``corners/<id>/``.  The run itself is
``jitter_energy.BenchRun``.

ngspice-47 facts the bench relies on (measured 2026-12-28): ``.options
interp`` writes the exported waveform on the ``tran`` step grid, so a deck
exports ``tstop / tstep`` samples whatever the solver stepped; a
``trnoise`` source at amplitude 0 still breaks the timestep at every
``nt``, so the noise-free deck costs what the noise-on deck does; ``sin(0
0 f)`` is accepted and leaves the node at its DC value.
"""

from __future__ import annotations

import bisect
import hashlib
import importlib.util
import json
import math
import re
import shutil
import sys
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path

from . import corners, entropy as entropy_mod, klt_request, ring_start, runner, sg13g2, synthetic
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
    _object,
    cli_main,
    phase_lines,
    read_wrdata_pairs,
    run_decks,
)
from .strict_json import no_duplicate_keys

SIM_DIR = pdk_mod.SIM_DIR
EXPERIMENT = "supply-ripple"
BENCH_FILENAME = "bench.json"
EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_DRIFT = 0, 1, 2, 3
DEFAULT_TIMEOUT_S = 900
WAVE_FILE = "wave.txt"
TWO_PI = 2.0 * math.pi
NOISE_STATES = ("on", "off")
GROUPS = ("verdict", "control", "range", "halved")
#: How many tone periods a deck must span for a beat to show (the cost line).
MIN_TONE_PERIODS = 10.0
#: Fleet workers per batch job (``klt sim`` runs ``--max-workers
#: $EDA_PHYSICAL_CORES``, eight on a 16-vCPU instance).
FLEET_WORKERS = 8

DESCRIPTION = (
    "supply-ripple characterization deck (issue #105): a lock verdict with "
    "provenance, not a spec check"
)
SUBSET_REASON = (
    "the INJ row's sweep (10 kHz to 200 MHz, dense sets to order 16, eight "
    "noise-on runs per point at the binding corner) is out of scope of issue #105; "
    "this bench states the lock criterion, the verdict at a few tones near f, f/2, "
    "2f and the in-band sub-harmonics, the lock range against amplitude, the "
    "health tests' response and the cost of that sweep"
)
STATISTICAL_CONVENTION = (
    "one shunt-current ngspice trnoise source per ring node at the jitter-energy "
    "bench's calibrated amplitude and interval (its record named in the criterion); "
    "trnoise exposes no seed, so every noise-on deck is a fresh process and runs are "
    "compared by verdict, never by waveform"
)
CLAIM = (
    "CHARACTERIZATION: whether the starved ring locks to a sinusoidal supply "
    "ripple, at the tones, amplitudes and tuple this record names; no spec row "
    "is accepted or claimed and no entropy is claimed"
)


class RippleError(ValueError):
    """A deck or a waveform that cannot yield a lock verdict."""


# --------------------------------------------------------------------------
# phase and lock criterion (pure)
# --------------------------------------------------------------------------


def wrap(angle: float) -> float:
    """``angle`` in radians wrapped to ``(-pi, pi]``."""
    return (angle + math.pi) % TWO_PI - math.pi


def parse_ratio(text: str) -> tuple[int, int]:
    """``"n:m"`` as ``(n, m)``: ``n`` tone cycles per ``m`` ring periods in
    one beat, both positive with no common factor."""
    n, sep, m = str(text).partition(":")
    try:
        n, m = int(n), int(m)
    except ValueError as exc:
        raise BenchError(f"ratio {text!r} must be written n:m") from exc
    if not sep or n < 1 or m < 1 or math.gcd(n, m) != 1:
        raise BenchError(f"ratio {text!r} needs n, m >= 1 with no common factor")
    return n, m


def tone_frequency(f0_hz: float, n: int, m: int, offset: float) -> float:
    """The tone's frequency: ``(n/m) f_0 (1 + offset)``."""
    return f0_hz * n / m * (1.0 + offset)


def in_band(freq_hz: float, band_hz) -> bool:
    return band_hz[0] <= freq_hz <= band_hz[1]


def window_edges(edges, settle_s: float, count: int) -> list[float]:
    """The first ``count`` edges at or after ``settle_s``: the verdict window."""
    kept = [t for t in edges if t >= settle_s][:count]
    if len(kept) < count:
        raise RippleError(
            f"{len(kept)} edges after {settle_s:g} s, the window needs {count}"
        )
    return kept


def _circular_mean(angles) -> float:
    return math.atan2(math.fsum(math.sin(a) for a in angles), math.fsum(math.cos(a) for a in angles))


def phase_deviation(edges, freq_hz: float, n: int, m: int) -> dict:
    """The beat phase of every edge against the tone and how far it leaves
    its class mean: ``Psi_k = 2 pi m f (t_k - t_0)`` wrapped, class means
    over ``k mod m``, and the peak and rms deviation in degrees.  The
    frequency error is the mean period against the locked period
    ``n / (m f)``.  A locked ring shows zero drift and (noise-free) a
    deviation at the numerical floor; a free ring drifts and, with noise,
    random-walks."""
    if len(edges) < 2:
        raise RippleError("need at least two edges in the window")
    if any(b <= a for a, b in zip(edges, edges[1:])):
        raise RippleError("edge times must be strictly increasing")
    t0 = edges[0]
    phases = [wrap(TWO_PI * m * freq_hz * (t - t0)) for t in edges]
    classes = [_circular_mean(phases[k::m]) for k in range(m)]
    deviations = [wrap(p - classes[k % m]) for k, p in enumerate(phases)]
    magnitudes = [abs(d) for d in deviations]
    periods = [b - a for a, b in zip(edges, edges[1:])]
    mean_period = math.fsum(periods) / len(periods)
    return {
        "n_edges": len(edges),
        "mean_period_s": mean_period,
        "locked_period_s": n / (m * freq_hz),
        "frequency_error_rel": mean_period * m * freq_hz / n - 1.0,
        "peak_deviation_deg": math.degrees(max(magnitudes)),
        "rms_deviation_deg": math.degrees(
            math.sqrt(math.fsum(d * d for d in deviations) / len(deviations))
        ),
        "class_means_deg": [math.degrees(c) for c in classes],
        "residuals_rad": deviations,
    }


def lock_verdict(edges, freq_hz: float, n: int, m: int, *, bound_deg: float) -> dict:
    """Locked when the peak deviation is at most ``bound_deg``, else free."""
    d = phase_deviation(edges, freq_hz, n, m)
    residuals = d.pop("residuals_rad")
    d["bound_deg"] = bound_deg
    d["locked"] = d["peak_deviation_deg"] <= bound_deg
    d["verdict"] = "locked" if d["locked"] else "free"
    d["_residuals_rad"] = residuals
    return d


def walk_bound_deg(sigma_1_s: float, period_s: float, count: int, fraction: float) -> float:
    """The noise-on bound: ``fraction`` of the free ring's rms random-walk
    spread over ``count`` edges, ``sqrt(count) x 2 pi sigma_1 / T``, in degrees."""
    return math.degrees(fraction * TWO_PI * sigma_1_s * math.sqrt(count) / period_s)


def ar1_fit(residuals) -> dict:
    """Lag-one autoregression of a zero-mean residual sequence: the
    coefficient ``a`` (clipped to ``[0, 0.999]``) and the innovation std."""
    count = len(residuals)
    if count < 4:
        return {"a": 0.0, "innovation_rad": 0.0, "n": count}
    energy = math.fsum(r * r for r in residuals)
    if energy <= 0.0:
        return {"a": 0.0, "innovation_rad": 0.0, "n": count}
    a = min(0.999, max(0.0, math.fsum(x * y for x, y in zip(residuals, residuals[1:])) / energy))
    std = math.sqrt(energy / (count - 1))
    return {"a": a, "innovation_rad": std * math.sqrt(1.0 - a * a), "n": count}


def lock_range(offsets_locked, offsets_all) -> dict:
    """The lock range of one (ratio, amplitude, noise state) from the
    verdict at each offset: the longest run of adjacent locked offsets on
    the sorted grid, open at an end that reaches the grid's edge."""
    grid = sorted(offsets_all)
    locked = sorted(set(offsets_locked))
    best: list[float] = []
    run: list[float] = []
    for off in locked:
        if run and grid.index(run[-1]) + 1 == grid.index(off):
            run.append(off)
        else:
            run = [off]
        if len(run) > len(best):
            best = list(run)
    if not best:
        return {"offsets_locked": [], "lo": None, "hi": None, "open_lo": False, "open_hi": False}
    return {
        "offsets_locked": locked,
        "lo": best[0],
        "hi": best[-1],
        "open_lo": best[0] == grid[0],
        "open_hi": best[-1] == grid[-1],
    }


def range_text(r: dict) -> str:
    if r["lo"] is None:
        return "no locked offset on the grid"
    lo = "<= " if r["open_lo"] else ""
    hi = ">=" if r["open_hi"] else ""
    return f"[{lo}{r['lo']:+.3%}, {hi}{r['hi']:+.3%}] of f_0"


# --------------------------------------------------------------------------
# sampled bits and the health tests (pure)
# --------------------------------------------------------------------------

_HEALTH = None


def health_module():
    """``verification/health_model.py``, loaded by path: the normative RCT /
    APT model the cocotb bench checks the RTL against."""
    global _HEALTH
    if _HEALTH is None:
        path = pdk_mod.REPO_ROOT / "verification" / "health_model.py"
        spec = importlib.util.spec_from_file_location("sg13g2_trng_health_model", path)
        if spec is None or spec.loader is None:
            raise RippleError(f"cannot load {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _HEALTH = module
    return _HEALTH


def gaussians(domain: str, label: str, seed: int):
    """Endless N(0, 1) samples by Box-Muller from the SHA-256 counter stream
    of :func:`harness.synthetic.uniform_words`: reproducible on every
    Python, never the stdlib ``random``."""
    words = synthetic.uniform_words(domain, label, seed)
    scale = 2.0**-53
    while True:
        w1, w2 = next(words), next(words)
        u1 = ((w1 << 21) | (w2 >> 11)) * scale + 0.5 * scale
        w3, w4 = next(words), next(words)
        u2 = ((w3 << 21) | (w4 >> 11)) * scale
        radius = math.sqrt(-2.0 * math.log(u1))
        yield radius * math.cos(TWO_PI * u2)
        yield radius * math.sin(TWO_PI * u2)


def free_edges(t0_s, period_s, sigma_1_s, count: int, seed: int) -> list[float]:
    """Rising edges of a free ring with white period jitter: each period
    ``T + N(0, sigma_1^2)``."""
    g = gaussians("sg13g2-trng/supply-ripple", "free", seed)
    edges = [t0_s]
    t = t0_s
    for _ in range(count - 1):
        t += period_s + sigma_1_s * next(g)
        edges.append(t)
    return edges


def locked_edges(t0_s, period_s, n: int, class_offsets_s, a: float, innovation_rad: float,
                 count: int, seed: int) -> list[float]:
    """Rising edges of a locked ring: the uniform grid of the locked period,
    each class's measured offset within the beat, and an AR(1) residual
    ``Psi_k = a Psi_{k-1} + eta_k`` in the beat phase, which moves edge
    ``k`` by ``Psi_k T_lock / (2 pi n)``."""
    g = gaussians("sg13g2-trng/supply-ripple", "locked", seed)
    m = len(class_offsets_s)
    scale = period_s / (TWO_PI * n)
    edges = []
    psi = 0.0
    for k in range(count):
        psi = a * psi + innovation_rad * next(g)
        edges.append(t0_s + k * period_s + class_offsets_s[k % m] + psi * scale)
    return edges


def sampled_bits(edges, fs_hz: float, count: int) -> list[int]:
    """The bits an ideal sampler at ``fs_hz`` reads on the ring output: a
    rising edge at ``t_k`` and its falling edge halfway to ``t_{k+1}``; the
    first sample lands half a sample period after the first edge."""
    bits = []
    for j in range(count):
        t = edges[0] + (j + 0.5) / fs_hz
        k = bisect.bisect_right(edges, t) - 1
        high = k >= 0 and t < 0.5 * (edges[k] + edges[k + 1])
        bits.append(1 if high else 0)
    return bits


def health_result(bits, *, fs_hz: float, c_rct: int, c_apt: int, window: int, f_lock_hz=None) -> dict:
    """What ``verification/health_model.py``'s RCT and APT do with ``bits``:
    the first-trip sample of each (``None``: never), the longest run and the
    ones fraction, and for a lock the period of the ideal sampled pattern
    (the denominator of ``f_lock / f_s``)."""
    hm = health_module()
    monitor = hm.HealthMonitor(c_rct=c_rct, c_apt=c_apt, window=window)
    rct_at, apt_at = hm.first_trip(bits, monitor)
    out = {
        "samples": len(bits),
        "fs_hz": fs_hz,
        "c_rct": c_rct,
        "c_apt": c_apt,
        "window": window,
        "rct_first_trip": rct_at,
        "apt_first_trip": apt_at,
        "trips": rct_at is not None or apt_at is not None,
        "longest_run": hm.longest_run(bits),
        "ones_fraction": hm.ones_fraction(bits),
    }
    if f_lock_hz is not None:
        # the ideal sampled pattern repeats every denominator samples; none
        # longer than the stream can show
        ratio = Fraction(f_lock_hz / fs_hz).limit_denominator(len(bits))
        out["beat_ratio"] = f"{ratio.numerator}/{ratio.denominator}"
        out["beat_denominator"] = ratio.denominator
        out["beat_residual_rel"] = float(ratio) - f_lock_hz / fs_hz
    return out


def sweep_cost(bench, f0_hz: float, seconds_per_deck: float, tstop_s: float) -> dict:
    """The ``INJ`` row's sweep at the measured rate: its point count
    (geometric sweep, dense sets to order ``dense_order`` around every
    ``f_osc/m``, ``m f_osc`` and ``f_s/m`` inside the band), the decks at
    ``runs_per_point``, the CPU time at ``seconds_per_deck`` and the fleet
    time at :data:`FLEET_WORKERS` workers; and how a deck must lengthen as
    ``MIN_TONE_PERIODS / f`` below the frequency this deck already covers."""
    band, sw = bench.band_hz, bench.sweep
    decades = math.log10(band[1] / band[0])
    geometric = int(math.floor(decades * sw["points_per_decade"])) + 1
    order = sw["dense_order"]
    sub = [m for m in range(1, order + 1) if in_band(f0_hz / m, band)]
    harmonic = [m for m in range(1, order + 1) if in_band(m * f0_hz, band)]
    clock = [m for m in range(1, order + 1) if in_band(bench.health["fs_hz"] / m, band)]
    dense_points = (len(sub) + len(harmonic) + len(clock)) * sw["dense_points"]
    points = geometric + dense_points
    sweep_decks = points * sw["runs_per_point"]
    cpu_s = sweep_decks * seconds_per_deck
    covered_hz = MIN_TONE_PERIODS / tstop_s
    return {
        "decades": decades,
        "geometric_points": geometric,
        "dense_sets": {"f_osc/m": len(sub), "m f_osc": len(harmonic), "f_s/m": len(clock)},
        "dense_points": dense_points,
        "points": points,
        "sweep_decks": sweep_decks,
        "seconds_per_deck": seconds_per_deck,
        "tstop_s": tstop_s,
        "cpu_hours": cpu_s / 3600.0,
        "fleet_job_hours": cpu_s / (3600.0 * FLEET_WORKERS),
        "deck_covers_down_to_hz": covered_hz,
        "length_factor_at_band_low": (MIN_TONE_PERIODS / band[0]) / tstop_s,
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
    period_s: float
    na_a: float


@dataclass(frozen=True)
class Candidate:
    name: str
    design: Path
    nodes: int
    note: str


@dataclass(frozen=True)
class Tone:
    """One tone deck's stimulus: the ratio, the offset, the amplitude, the
    noise state, whether the time step is halved, and the bench's name for
    the group it belongs to (``verdict`` at the spec amplitude, the
    large-tone ``control``, the noise-free ``range`` sweep, the ``halved``
    twins)."""

    n: int
    m: int
    offset: float
    amplitude_v: float
    noise: bool
    halved: bool
    group: str

    @property
    def ratio(self) -> str:
        return f"{self.n}:{self.m}"

    @property
    def tag(self) -> str:
        sign = "p" if self.offset >= 0 else "m"
        return (
            f"a{round(self.amplitude_v * 1e3):03d}-{self.n}-{self.m}-"
            f"{sign}{round(abs(self.offset) * 1e3):03d}-"
            f"{'n' if self.noise else 'q'}{'h' if self.halved else ''}"
        )


@dataclass(frozen=True)
class Bench:
    design: Path
    fragment: Path
    candidates: tuple[Candidate, ...]
    tuples: tuple[Tuple, ...]
    nt_s: float
    calibration_record: str
    transient: dict[str, float]
    spec_amplitude_v: float
    band_hz: tuple[float, float]
    amplitudes_v: tuple[float, ...]
    range_ratios: tuple[str, ...]
    offsets: dict[str, tuple[float, ...]]
    ratios: tuple[tuple[str, str], ...]
    control: dict
    halve_noise: tuple[str, ...]
    criterion: dict[str, float]
    health: dict
    checks: dict[str, float]
    sweep: dict
    options: tuple[str, ...]
    source: Path
    candidate: Candidate | None = None
    na_override: float | None = None


def _offsets(raw, where: str, source: Path) -> dict[str, tuple[float, ...]]:
    raw = _object(raw, where, source)
    out = {}
    for name, values in raw.items():
        if name.startswith("_"):
            continue
        if not isinstance(values, list) or not values:
            raise BenchError(f"{source}: {where}.{name} must be a non-empty array")
        if any(v != 0 for v in values) and not (
            sorted(values) == values and len(set(values)) == len(values) and 0.0 in values
        ):
            raise BenchError(f"{source}: {where}.{name} must be increasing, distinct, with 0")
        out[name] = tuple(_number(v, f"{where}.{name}", source, positive=_ANY) for v in values)
    if not out:
        raise BenchError(f"{source}: {where} must hold at least one offset set")
    return out


def load_bench(path: Path) -> Bench:
    """Load and validate ``sim/supply-ripple/testbench/bench.json``."""
    path = Path(path)
    try:
        raw = json.loads(path.read_text(), object_pairs_hook=no_duplicate_keys)
    except (OSError, ValueError) as exc:
        raise BenchError(f"{path}: {exc}") from exc
    raw = _exact(
        raw,
        ("design_netlist", "fragment", "candidates", "tuples", "noise", "transient", "ripple",
         "criterion", "health", "checks", "sweep", "options"),
        "top level",
        path,
    )
    base = path.parent.parent
    design = (base / raw["design_netlist"]).resolve()
    fragment = (base / raw["fragment"]).resolve()
    for p in (design, fragment):
        if not p.is_file():
            raise BenchError(f"{path}: {p} is not a file")
    candidates = []
    names = set()
    for i, c in enumerate(raw["candidates"]):
        where = f"candidates[{i}]"
        c = _exact(c, ("name", "design_netlist", "nodes", "note"), where, path)
        if not isinstance(c["name"], str) or not c["name"].strip() or c["name"] in names:
            raise BenchError(f"{path}: {where}.name must be a unique non-blank string")
        names.add(c["name"])
        c_design = (base / c["design_netlist"]).resolve()
        if not c_design.is_file():
            raise BenchError(f"{path}: {c_design} is not a file")
        candidates.append(
            Candidate(c["name"], c_design, _int(c["nodes"], f"{where}.nodes", path, 1), c["note"])
        )
    if not candidates:
        raise BenchError(f"{path}: 'candidates' must be a non-empty array")
    noise = _exact(
        raw["noise"], ("nt_s", "calibration_record", "amplitude_a"), "'noise'", path
    )
    if not isinstance(noise["calibration_record"], str) or not noise["calibration_record"].strip():
        raise BenchError(f"{path}: noise.calibration_record must be a non-blank string")
    amplitudes = _object(noise["amplitude_a"], "'noise'.amplitude_a", path)
    tuples = []
    seen = set()
    for i, t in enumerate(raw["tuples"]):
        t = _exact(t, ("name", "corner", "temp_c", "vdd", "period_s"), f"tuples[{i}]", path)
        if not isinstance(t["name"], str) or not t["name"].strip() or t["name"] in seen:
            raise BenchError(f"{path}: tuples[{i}].name must be a unique non-blank string")
        seen.add(t["name"])
        if t["name"] not in amplitudes:
            raise BenchError(f"{path}: noise.amplitude_a has no amplitude for tuple {t['name']!r}")
        na = _number(amplitudes[t["name"]], f"noise.amplitude_a.{t['name']}", path)
        if not isinstance(t["corner"], str) or not t["corner"].strip():
            raise BenchError(f"{path}: tuples[{i}].corner must be a non-blank string")
        tuples.append(
            Tuple(
                name=t["name"],
                corner=t["corner"],
                temp_c=_number(t["temp_c"], f"tuples[{i}].temp_c", path, positive=_ANY),
                vdd=_number(t["vdd"], f"tuples[{i}].vdd", path),
                period_s=_number(t["period_s"], f"tuples[{i}].period_s", path),
                na_a=na,
            )
        )
    if not tuples:
        raise BenchError(f"{path}: 'tuples' must be a non-empty array")
    extra = set(amplitudes) - seen
    if extra:
        raise BenchError(f"{path}: noise.amplitude_a names unknown tuple(s) {sorted(extra)}")
    tr = _exact(
        raw["transient"], ("tstep_s", "tmax_s", "settle_s", "periods", "margin"), "'transient'", path
    )
    transient = {k: _number(tr[k], f"transient.{k}", path) for k in tr}
    if _int(tr["periods"], "transient.periods", path, 8) != tr["periods"]:
        raise BenchError(f"{path}: transient.periods must be an integer")
    transient["periods"] = int(tr["periods"])
    if transient["margin"] < 1.0:
        raise BenchError(f"{path}: transient.margin must be at least 1")
    rp = _exact(
        raw["ripple"],
        ("spec_amplitude_v", "band_hz", "amplitudes_v", "range_ratios", "offsets", "ratios",
         "control", "halve"),
        "'ripple'",
        path,
    )
    spec_amplitude = _number(rp["spec_amplitude_v"], "ripple.spec_amplitude_v", path)
    band = rp["band_hz"]
    if not isinstance(band, list) or len(band) != 2 or not (0 < band[0] < band[1]):
        raise BenchError(f"{path}: ripple.band_hz must be [lo, hi] with 0 < lo < hi")
    amplitudes_v = tuple(
        _number(v, "ripple.amplitudes_v", path) for v in rp["amplitudes_v"]
    ) if isinstance(rp["amplitudes_v"], list) and rp["amplitudes_v"] else None
    if not amplitudes_v or len(set(amplitudes_v)) != len(amplitudes_v):
        raise BenchError(f"{path}: ripple.amplitudes_v must be distinct positive numbers")
    if spec_amplitude not in amplitudes_v:
        raise BenchError(f"{path}: ripple.amplitudes_v must include spec_amplitude_v")
    if not isinstance(rp["range_ratios"], list) or not rp["range_ratios"]:
        raise BenchError(f"{path}: ripple.range_ratios must be a non-empty array of n:m")
    offsets = _offsets(rp["offsets"], "'ripple'.offsets", path)
    ratios = []
    known = set()
    for i, r in enumerate(rp["ratios"]):
        r = _exact(r, ("n:m", "offsets"), f"ripple.ratios[{i}]", path)
        parse_ratio(r["n:m"])
        if r["n:m"] in known:
            raise BenchError(f"{path}: ripple.ratios names {r['n:m']!r} twice")
        known.add(r["n:m"])
        if r["offsets"] not in offsets:
            raise BenchError(f"{path}: ripple.ratios[{i}].offsets names no offset set")
        ratios.append((r["n:m"], r["offsets"]))
    control = _exact(rp["control"], ("n:m", "offsets"), "'ripple'.control", path)
    parse_ratio(control["n:m"])
    ctrl = {
        "n:m": control["n:m"],
        "offsets": tuple(
            _number(v, "ripple.control.offsets", path, positive=_ANY) for v in control["offsets"]
        ) if isinstance(control["offsets"], list) and control["offsets"] else None,
    }
    if not ctrl["offsets"]:
        raise BenchError(f"{path}: ripple.control.offsets must be a non-empty array")
    halve = _exact(rp["halve"], ("noise",), "'ripple'.halve", path)["noise"]
    if not isinstance(halve, list) or not halve or any(h not in NOISE_STATES for h in halve):
        raise BenchError(f"{path}: ripple.halve.noise must name 'on' and/or 'off'")
    criterion = _exact(raw["criterion"], ("quiet_bound_deg", "walk_fraction"), "'criterion'", path)
    crit = {k: _number(criterion[k], f"criterion.{k}", path) for k in criterion}
    if not 0 < crit["quiet_bound_deg"] < 180 or not 0 < crit["walk_fraction"] < 1:
        raise BenchError(f"{path}: criterion needs 0 < quiet_bound_deg < 180 and 0 < walk_fraction < 1")
    health = _exact(raw["health"], ("fs_hz", "samples", "c_rct", "c_apt", "window"), "'health'", path)
    hl = {
        "fs_hz": _number(health["fs_hz"], "health.fs_hz", path),
        "samples": _int(health["samples"], "health.samples", path, 1),
        "c_rct": _int(health["c_rct"], "health.c_rct", path, 1),
        "c_apt": _int(health["c_apt"], "health.c_apt", path, 1),
        "window": _int(health["window"], "health.window", path, 1),
    }
    if hl["c_apt"] > hl["window"]:
        raise BenchError(f"{path}: health.c_apt must not exceed health.window")
    checks_raw = _exact(
        raw["checks"], ("min_high_fraction", "max_low_fraction", "min_edges"), "'checks'", path
    )
    checks = {k: _number(v, f"checks.{k}", path, positive=False) for k, v in checks_raw.items()}
    if _int(checks_raw["min_edges"], "checks.min_edges", path, 8) != checks_raw["min_edges"]:
        raise BenchError(f"{path}: checks.min_edges must be an integer")
    sweep = _exact(
        raw["sweep"], ("points_per_decade", "dense_points", "dense_order", "runs_per_point"),
        "'sweep'",
        path,
    )
    sw = {k: _int(sweep[k], f"sweep.{k}", path, 1) for k in sweep}
    options = raw["options"]
    if not isinstance(options, list) or not all(isinstance(o, str) and o.strip() for o in options):
        raise BenchError(f"{path}: 'options' must be an array of non-blank strings")
    return Bench(
        design=design,
        fragment=fragment,
        candidates=tuple(candidates),
        tuples=tuple(tuples),
        nt_s=_number(noise["nt_s"], "noise.nt_s", path),
        calibration_record=noise["calibration_record"],
        transient=transient,
        spec_amplitude_v=spec_amplitude,
        band_hz=(float(band[0]), float(band[1])),
        amplitudes_v=amplitudes_v,
        range_ratios=tuple(rp["range_ratios"]),
        offsets=offsets,
        ratios=tuple(ratios),
        control=ctrl,
        halve_noise=tuple(halve),
        criterion=crit,
        health=hl,
        checks=checks,
        sweep=sw,
        options=tuple(options),
        source=path,
    )


def select_candidate(bench: Bench, name: str) -> Bench:
    """The bench measuring candidate ``name``: its design netlist in place
    of the committed cell's."""
    for candidate in bench.candidates:
        if candidate.name == name:
            return replace(bench, design=candidate.design, candidate=candidate)
    known = ", ".join(c.name for c in bench.candidates)
    raise BenchError(f"{bench.source}: unknown candidate {name!r}; known: {known}")


# --------------------------------------------------------------------------
# decks
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DeckJob:
    """One deck the bench composes, runs and reads back: a ``control`` (no
    ripple; ``tone`` is ``None``) or a ``tone`` deck."""

    kind: str
    tb: testbench_mod.Testbench
    point: corners.PvtPoint
    outputs: tuple[str, ...]
    tup: Tuple
    tag: str
    na_a: float
    halved: bool = False
    tone: Tone | None = None
    retain: bool = True

    @property
    def freq_hz(self) -> float:
        return self.tb.params["freq"]

    @property
    def tstop_s(self) -> float:
        return float(self.tb.analyses[0].split()[2])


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


def _testbench(bench: Bench, analyses, measure, params) -> testbench_mod.Testbench:
    """The testbench of one deck.  Every parameter the fragment reads must
    come from ``params`` or be one the harness defines per PVT point."""
    netlist = bench.fragment
    supplied = {*testbench_mod.RESERVED_PVT_PARAMS, *(str(k).lower() for k in params)}
    missing = fragment_parameters(netlist.read_text()) - supplied
    if missing:
        raise BenchError(f"{netlist.name}: no value for parameter(s) {', '.join(sorted(missing))}")
    return testbench_mod.Testbench(
        directory=bench.source.parent,
        name=f"{EXPERIMENT}-{netlist.stem}",
        manifest_bytes=bench.source.read_bytes(),
        netlist=netlist,
        deck_lines=ring_start.start_lines(bench.design.read_text()),
        description=DESCRIPTION,
        claim=CLAIM,
        netlist_provenance="schematic",
        analyses=tuple(analyses),
        measure=dict(measure),
        params=dict(params),
        options=bench.options,
        evidence=BaseExtensions(
            record_kind="characterization",
            data_provenance="simulated: ngspice transient of the ring on a rippling supply, "
            "noise on or off as the deck's na states",
        ),
    )


MEASURE = {
    "i_supply_a": "-mean(i(vvdd))",
    "vout_max_v": "vecmax(v(out))",
    "vout_min_v": "vecmin(v(out))",
}


def _job(bench: Bench, tup: Tuple, tag: str, *, tstop_s, na, amp, freq, halved, tone=None) -> DeckJob:
    tr = bench.transient
    div = 2 if halved else 1
    analyses = [
        f"tran {tr['tstep_s'] / div:g} {tstop_s:g} 0 {tr['tmax_s'] / div:g}",
        f"wrdata {WAVE_FILE} v(out)",
    ]
    corner = _corner(tup.corner)
    tb = _testbench(
        bench, analyses, MEASURE, {"na": na, "nt": bench.nt_s, "amp": amp, "freq": freq}
    )
    point = corners.PvtPoint(
        corner=replace(corner, name=f"{corner.name}-{tag}"), temp_c=tup.temp_c, vdd=tup.vdd
    )
    return DeckJob(
        "control" if tone is None else "tone",
        tb,
        point,
        (WAVE_FILE,),
        tup,
        tag,
        na,
        halved,
        tone,
    )


def deck_tstop_s(bench: Bench, period_s: float, locked_period_s: float) -> float:
    """How long a deck runs: the settle skip plus ``periods`` times the
    longer of the free and the locked period, times the margin, rounded up
    to 1 ps, so the window holds its edges whether the ring locks or not."""
    tr = bench.transient
    stop = tr["settle_s"] + tr["periods"] * max(period_s, locked_period_s) * tr["margin"]
    return math.ceil(stop / 1e-12) * 1e-12


def control_jobs(bench: Bench, tup: Tuple) -> list[DeckJob]:
    """The ring without ripple: noise-free (the free-running period) and
    with the calibrated noise (the free ring's jitter and the criterion's
    own negative control)."""
    stop = deck_tstop_s(bench, tup.period_s, tup.period_s)
    jobs = []
    for noise in (False, True):
        tone = Tone(1, 1, 0.0, 0.0, noise, False, "control")
        jobs.append(
            _job(
                bench, tup, tone.tag, tstop_s=stop, na=tup.na_a if noise else 0.0, amp=0.0,
                freq=1.0 / tup.period_s, halved=False, tone=None,
            )
        )
    return jobs


def verdict_tones(bench: Bench) -> list[Tone]:
    """The tones at the spec amplitude, noise-on and noise-free: the verdict
    points with their deterministic twins."""
    tones = []
    for ratio, offsets_name in bench.ratios:
        n, m = parse_ratio(ratio)
        for off in bench.offsets[offsets_name]:
            for noise in (True, False):
                tones.append(Tone(n, m, off, bench.spec_amplitude_v, noise, False, "verdict"))
    return tones


def control_tones(bench: Bench) -> list[Tone]:
    n, m = parse_ratio(bench.control["n:m"])
    amplitude = max(bench.amplitudes_v)
    return [
        Tone(n, m, off, amplitude, True, False, "control") for off in bench.control["offsets"]
    ]


def range_tones(bench: Bench) -> list[Tone]:
    """The lock range against amplitude, noise-free: every amplitude other
    than the spec's at the range ratios; the spec amplitude's range is the
    verdict points' noise-free twins."""
    tones = []
    for amplitude in bench.amplitudes_v:
        if amplitude == bench.spec_amplitude_v:
            continue
        for ratio in bench.range_ratios:
            n, m = parse_ratio(ratio)
            for off in bench.offsets["range"]:
                tones.append(Tone(n, m, off, amplitude, False, False, "range"))
    return tones


def tone_jobs(bench: Bench, tup: Tuple, f0_hz: float, period_s: float, tones) -> list[DeckJob]:
    """One deck per tone: its frequency from the control's ``f_0``, its
    noise amplitude from the tuple, its length from the locked period."""
    jobs = []
    for tone in tones:
        freq = tone_frequency(f0_hz, tone.n, tone.m, tone.offset)
        stop = deck_tstop_s(bench, period_s, period_s / (1.0 + tone.offset))
        jobs.append(
            _job(
                bench,
                tup,
                tone.tag,
                tstop_s=stop,
                na=tup.na_a if tone.noise else 0.0,
                amp=tone.amplitude_v,
                freq=freq,
                halved=tone.halved,
                tone=tone,
            )
        )
    return jobs


def tone_groups(bench: Bench) -> list[Tone]:
    """Every tone deck of a tuple, in record order: the verdict points
    (noise-on, then their noise-free twins), the large-tone control, the
    range sweep and the halved twins."""
    verdict = verdict_tones(bench)
    halved = [
        replace(t, halved=True, group="halved")
        for t in verdict
        if ("on" if t.noise else "off") in bench.halve_noise
    ]
    ordered = [t for t in verdict if t.noise] + [t for t in verdict if not t.noise]
    return ordered + control_tones(bench) + range_tones(bench) + halved


# --------------------------------------------------------------------------
# reading the decks back
# --------------------------------------------------------------------------


def read_deck(outcome: DeckOutcome, settle_s: float, periods: int) -> dict:
    """The window edges of one deck and its swing; a deck that is not ok,
    or whose window lacks edges, is refused."""
    if outcome.result.status != "ok":
        raise RippleError(
            f"{outcome.job.point.corner_id} is not ok: {outcome.result.message}"
        )
    rows = read_wrdata_pairs(outcome.files[WAVE_FILE])
    time_s, voltage_v = [r[0] for r in rows], [r[1] for r in rows]
    edges = entropy_mod.crossing_times(time_s, voltage_v, outcome.job.tup.vdd / 2)
    window = window_edges(edges, settle_s, periods)
    m = outcome.result.measurements
    deck = hashlib.sha256(Path(outcome.result.deck_path).read_bytes()).hexdigest()
    return {
        "id": outcome.job.point.corner_id,
        "tag": outcome.job.tag,
        "edges": window,
        "n_edges_total": len(edges),
        "high_fraction": m["vout_max_v"] / outcome.job.tup.vdd,
        "low_fraction": m["vout_min_v"] / outcome.job.tup.vdd,
        "i_supply_a": m["i_supply_a"],
        "seconds": outcome.result.seconds,
        "deck_sha256": deck,
        "tstop_s": outcome.job.tstop_s,
    }


def sigma_1_s(edges) -> float:
    return entropy_mod.jitter_variance(edges).sigma_1_fit_s


# --------------------------------------------------------------------------
# the bench
# --------------------------------------------------------------------------


def design_provenance(sim_dir: Path, bench: Bench, design_text: str) -> dict:
    """What the record states about the ring it measured."""
    candidate = bench.candidate
    return {
        "path": bench.design.relative_to(Path(sim_dir).parent).as_posix(),
        "sha256": hashlib.sha256(design_text.encode()).hexdigest(),
        "name": candidate.name if candidate else "bench.json default",
        "note": candidate.note if candidate else "the design netlist bench.json names when no --candidate is given",
        "stages": candidate.nodes if candidate else 5,
    }


def analyse_tuple(bench: Bench, tup: Tuple, decks: list[dict]) -> dict:
    """Everything the record states for one tuple, with its checks: the
    reference, the criterion's numeric bound, every deck's verdict, the lock
    range against amplitude, the halving comparison, the health tests and
    the cost of the spec's sweep."""
    tr, crit = bench.transient, bench.criterion
    by_tag = {d["tag"]: d for d in decks}
    quiet = by_tag["a000-1-1-p000-q"]
    noisy = by_tag["a000-1-1-p000-n"]
    period0 = (quiet["edges"][-1] - quiet["edges"][0]) / (len(quiet["edges"]) - 1)
    f0 = 1.0 / period0
    sigma1 = sigma_1_s(noisy["edges"])
    count = len(quiet["edges"])
    bound_on = walk_bound_deg(sigma1, period0, count, crit["walk_fraction"])
    bound_off = crit["quiet_bound_deg"]
    quiet_v = lock_verdict(quiet["edges"], f0, 1, 1, bound_deg=bound_off)
    noisy_v = lock_verdict(noisy["edges"], f0, 1, 1, bound_deg=bound_on)
    quiet_v.pop("_residuals_rad"), noisy_v.pop("_residuals_rad")

    points = []
    for d in decks:
        job_tone = d.get("tone")
        if job_tone is None:
            continue
        tone = job_tone
        freq = tone_frequency(f0, tone.n, tone.m, tone.offset)
        bound = bound_on if tone.noise else bound_off
        v = lock_verdict(d["edges"], freq, tone.n, tone.m, bound_deg=bound)
        residuals = v.pop("_residuals_rad")
        if tone.noise and v["locked"]:
            v["ar1"] = ar1_fit(residuals)
        points.append(
            {
                "id": d["id"],
                "tag": d["tag"],
                "group": tone.group,
                "ratio": tone.ratio,
                "n": tone.n,
                "m": tone.m,
                "offset": tone.offset,
                "amplitude_v": tone.amplitude_v,
                "noise": tone.noise,
                "halved": tone.halved,
                "freq_hz": freq,
                "in_band": in_band(freq, bench.band_hz),
                "band_hz": list(bench.band_hz),
                "window_edges": count,
                "settle_s": tr["settle_s"],
                "sigma_1_s": sigma_1_s(d["edges"]),
                "high_fraction": d["high_fraction"],
                "low_fraction": d["low_fraction"],
                "seconds": d["seconds"],
                "tstop_s": d["tstop_s"],
                "deck_sha256": d["deck_sha256"],
                **v,
            }
        )
    by_id = {p["tag"]: p for p in points}

    ranges = []
    for amplitude in bench.amplitudes_v:
        for ratio in sorted({r for r, _ in bench.ratios} | set(bench.range_ratios)):
            for noise in (False, True):
                group = [p for p in points if p["amplitude_v"] == amplitude and p["ratio"] == ratio
                         and p["noise"] == noise and p["group"] in ("verdict", "range")]
                if not group:
                    continue
                r = lock_range(
                    [p["offset"] for p in group if p["locked"]], [p["offset"] for p in group]
                )
                r.update(amplitude_v=amplitude, ratio=ratio, noise=noise)
                r["text"] = range_text(r)
                ranges.append(r)

    halving = []
    for p in points:
        if p["group"] != "halved":
            continue
        twin = by_id.get(p["tag"].rstrip("h"))
        halving.append(
            {
                "tag": p["tag"].rstrip("h"),
                "noise": p["noise"],
                "ratio": p["ratio"],
                "offset": p["offset"],
                "verdict_full": twin["verdict"] if twin else None,
                "verdict_halved": p["verdict"],
                "peak_full_deg": twin["peak_deviation_deg"] if twin else None,
                "peak_halved_deg": p["peak_deviation_deg"],
                "same": twin is not None and twin["verdict"] == p["verdict"],
            }
        )

    health, health_note = health_cases(points, period0, bench, sigma1=sigma1, noisy=noisy)

    tone_seconds = [p["seconds"] for p in points]
    cost = sweep_cost(bench, f0, sum(tone_seconds) / len(tone_seconds), decks[0]["tstop_s"])
    cost.update(
        quiet_seconds=quiet["seconds"],
        noisy_seconds=noisy["seconds"],
        decks=len(decks),
        deck_cpu_s=sum(d["seconds"] for d in decks),
        measured_ns_per_s=decks[0]["tstop_s"] * 1e9 / decks[0]["seconds"],
    )
    c = bench.checks
    checks = [
        {
            "name": "oscillates_rail_to_rail",
            "pass": all(
                d["high_fraction"] >= c["min_high_fraction"] and d["low_fraction"] <= c["max_low_fraction"]
                for d in decks
            ),
            "detail": "high min "
            f"{min(d['high_fraction'] for d in decks):.3f} / low max "
            f"{max(d['low_fraction'] for d in decks):.3f} of VDD over {len(decks)} decks",
        },
        {
            "name": "windows_hold_edges",
            "pass": all(d["n_edges_total"] >= c["min_edges"] for d in decks),
            "detail": f"at least {min(d['n_edges_total'] for d in decks)} edges per deck "
            f"(>= {c['min_edges']:g}); every window holds {count}",
        },
        {
            "name": "free_ring_not_locked",
            "pass": not noisy_v["locked"],
            "detail": f"the no-ripple noise-on control against a 1:1 tone at its own mean "
            f"frequency: peak deviation {noisy_v['peak_deviation_deg']:.3f} deg > bound "
            f"{bound_on:.3f} deg -> {noisy_v['verdict']}",
        },
        {
            "name": "quiet_control_at_numerical_floor",
            "pass": quiet_v["peak_deviation_deg"] <= bound_off,
            "detail": f"the no-ripple noise-free control: peak deviation "
            f"{quiet_v['peak_deviation_deg']:.4f} deg <= {bound_off:g} deg",
        },
        {
            "name": "large_tone_locks",
            "pass": any(p["locked"] for p in points if p["group"] == "control"),
            "detail": "the large-tone control ("
            + ", ".join(
                f"{p['amplitude_v'] * 1e3:.0f} mV {p['ratio']} {p['offset']:+.1%}: {p['verdict']} "
                f"({p['peak_deviation_deg']:.2f} deg)" for p in points if p["group"] == "control"
            )
            + ")",
        },
        {
            "name": "halving_preserves_verdicts",
            "pass": bool(halving) and all(h["same"] for h in halving),
            "detail": f"{sum(h['same'] for h in halving)} of {len(halving)} halved decks give "
            "their full-step twin's verdict",
        },
    ]
    return {
        "tuple": tup.name,
        "corner": tup.corner,
        "temp_c": tup.temp_c,
        "vdd": tup.vdd,
        "na_a": tup.na_a,
        "nt_s": bench.nt_s,
        "reference": {
            "period_s": period0,
            "frequency_hz": f0,
            "sigma_1_s": sigma1,
            "quiet": {**quiet_v, "seconds": quiet["seconds"], "deck_sha256": quiet["deck_sha256"]},
            "noisy": {**noisy_v, "seconds": noisy["seconds"], "deck_sha256": noisy["deck_sha256"]},
        },
        "criterion": {
            "quiet_bound_deg": bound_off,
            "walk_bound_deg": bound_on,
            "walk_fraction": crit["walk_fraction"],
            "window_edges": count,
            "settle_s": tr["settle_s"],
            "calibration_record": bench.calibration_record,
            "quiet_resolution_rel": bound_off / (360.0 * count),
        },
        "points": points,
        "lock_ranges": ranges,
        "halving": halving,
        "health": health,
        "health_note": health_note,
        "cost": cost,
        "checks": checks,
    }


def health_cases(points, period0_s: float, bench: Bench, *, sigma1, noisy) -> tuple[list[dict], str]:
    """The cases fed to the health tests and the sentence that says which
    locked case was available.  The locked case is a spec-amplitude noise-on
    verdict point that locks (in-band first, nearest the free-running
    frequency), with its noise-free twin as the balanced periodic control.
    When none locks, a locked deck of the large-tone control group stands
    in, labelled with its amplitude: a lock at that amplitude, not at the
    spec's.  When nothing locks, the free case goes alone and the sentence
    says no locked case was available."""
    spec_mv = bench.spec_amplitude_v * 1e3
    verdict_points = [p for p in points if p["group"] == "verdict"]
    locked = [p for p in verdict_points if p["noise"] and p["locked"]]
    locked.sort(key=lambda p: (not p["in_band"], abs(p["offset"]), p["ratio"]))
    free = health_case("free", None, period0_s, bench, sigma1=sigma1, noisy=noisy)
    if locked:
        case = locked[0]
        twin = next(
            p for p in verdict_points
            if not p["noise"] and p["ratio"] == case["ratio"] and p["offset"] == case["offset"]
        )
        return [health_case("locked", case, period0_s, bench),
                health_case("locked-quiet", twin, period0_s, bench), free], (
            f"the locked case is the {spec_mv:.0f} mV noise-on verdict point {case['ratio']} "
            f"{case['offset']:+.2%} (`{case['id']}`), its noise-free twin the balanced "
            "periodic control"
        )
    controls = sorted(
        (p for p in points if p["group"] == "control" and p["noise"] and p["locked"]),
        key=lambda p: abs(p["offset"]),
    )
    if controls:
        case = controls[0]
        return [health_case("locked-control", case, period0_s, bench), free], (
            f"no {spec_mv:.0f} mV noise-on point locks, so the locked case is the large-tone "
            f"control `{case['id']}` at {case['amplitude_v'] * 1e3:.0f} mV {case['ratio']} "
            f"{case['offset']:+.1%}: a lock at that amplitude, not at the spec's"
        )
    return [free], (
        f"no {spec_mv:.0f} mV noise-on point and no large-tone control locks: no locked case "
        "was available, and the health tests carry the free case alone"
    )


def health_case(kind: str, point: dict | None, period0_s: float, bench: Bench, *, sigma1=None,
                noisy=None) -> dict:
    """One case fed to the health tests, from a stated model built from the
    simulated phase."""
    hl = bench.health
    fs, count = hl["fs_hz"], hl["samples"]
    span_s = count / fs
    seed = 105
    if kind == "free":
        sigma = sigma1 if sigma1 is not None else sigma_1_s(noisy["edges"])
        edges_needed = int(span_s / period0_s) + 4
        edges = free_edges(0.0, period0_s, sigma, edges_needed, seed)
        model = {
            "kind": "random walk: white period jitter at the free ring's measured sigma_1",
            "period_s": period0_s,
            "sigma_1_s": sigma,
            "edges": edges_needed,
        }
        f_lock = None
        source = noisy["id"]
    else:
        residual = kind != "locked-quiet"
        n = point["n"]
        locked_period = point["locked_period_s"]
        fit = point.get("ar1") or {"a": 0.0, "innovation_rad": 0.0}
        classes = [
            math.radians(c) * locked_period / (TWO_PI * n) for c in point["class_means_deg"]
        ]
        edges_needed = int(span_s / locked_period) + 4
        edges = locked_edges(
            0.0, locked_period, n, classes, fit["a"], fit["innovation_rad"], edges_needed,
            seed + (0 if residual else 1),
        )
        model = {
            "kind": "locked grid at the tone's period, measured class offsets and an AR(1) "
            "beat-phase residual fitted to the simulated window"
            if residual else
            "locked grid at the tone's period with the measured class offsets, no residual "
            "(the deterministic twin)",
            "period_s": locked_period,
            "amplitude_v": point["amplitude_v"],
            "ar1_a": fit["a"],
            "ar1_innovation_rad": fit["innovation_rad"],
            "class_offsets_s": classes,
            "edges": edges_needed,
        }
        f_lock = 1.0 / locked_period
        source = point["id"]
    bits = sampled_bits(edges, fs, count)
    result = health_result(
        bits, fs_hz=fs, c_rct=hl["c_rct"], c_apt=hl["c_apt"], window=hl["window"], f_lock_hz=f_lock
    )
    result.update(case=kind, source=source, model=model, seed=seed,
                  clock="first sample half a sample period after the first edge")
    result["_bits"] = "".join(map(str, bits))
    return result


def run_bench(
    sim_dir: Path | None = None,
    workdir: Path | None = None,
    *,
    backend=None,
    tuples=None,
    candidate=None,
    ring=None,
    na=None,
    max_workers=None,
    capacity_wait_s=None,
    max_units_per_job=None,
    max_concurrent_jobs=None,
    halve_noise=None,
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
) -> dict:
    """Run the bench and return its report (see :func:`main`)."""
    if max_workers is not None and (
        isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers < 1
    ):
        raise BenchError(f"max_workers must be a positive integer, got {max_workers!r}")
    if capacity_wait_s is not None and (
        isinstance(capacity_wait_s, bool)
        or not isinstance(capacity_wait_s, (int, float))
        or not math.isfinite(capacity_wait_s)
        or capacity_wait_s < 0
    ):
        raise BenchError(
            f"capacity_wait_s must be a non-negative number of seconds, got {capacity_wait_s!r}"
        )

    def tune(bench: Bench):
        if candidate is not None and ring is not None:
            raise BenchError("--candidate and --ring name two rings; give one")
        if candidate is not None:
            bench = select_candidate(bench, candidate)
        if ring is not None:
            netlist = Path(ring).resolve()
            if not netlist.is_file():
                raise BenchError(f"--ring: {netlist} is not a file")
            if ".subckt sro_ring " not in netlist.read_text():
                raise BenchError(f"--ring: {netlist} does not define sro_ring")
            bench = replace(bench, design=netlist, candidate=None)
        committed = bench.candidate is None or bench.candidate.name == bench.candidates[0].name
        if na is None and not committed:
            raise BenchError(
                "the calibrated noise amplitude is the committed cell's own; give --na for "
                "another ring"
            )
        if na is not None and (
            isinstance(na, bool) or not isinstance(na, (int, float)) or not math.isfinite(na) or na <= 0
        ):
            raise BenchError(f"--na must be a positive amplitude in A, got {na!r}")
        for name, value in (("--max-units-per-job", max_units_per_job),
                            ("--max-concurrent-jobs", max_concurrent_jobs)):
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
                raise BenchError(f"{name} must be a positive integer")
        if max_concurrent_jobs is not None and max_units_per_job is None:
            raise BenchError("--max-concurrent-jobs needs --max-units-per-job")
        if halve_noise is not None:
            wanted = [h.strip() for h in str(halve_noise).split(",")]
            if any(h not in NOISE_STATES for h in wanted) or not wanted:
                raise BenchError(f"--halve-noise must name {' and/or '.join(NOISE_STATES)}")
            bench = replace(bench, halve_noise=tuple(h for h in NOISE_STATES if h in wanted))
        if na is not None:
            bench = replace(
                bench,
                tuples=tuple(replace(t, na_a=float(na)) for t in bench.tuples),
                na_override=float(na),
            )
        return bench

    run = BenchRun(
        EXPERIMENT,
        sim_dir,
        workdir,
        error=RippleError,
        run_decks=run_decks,
        timeout_s=timeout_s,
        backend=backend,
        max_workers=max_workers,
        capacity_wait_s=capacity_wait_s,
        max_units_per_job=max_units_per_job,
        max_concurrent_jobs=max_concurrent_jobs,
        supersedes=supersedes,
        allow_toolchain_drift=allow_toolchain_drift,
        which=which,
        run_point=run_point,
        submitter=submitter,
    )
    if not run.resolve(
        load=load_bench,
        designs=lambda bench: [bench.design],
        tuples=tuples,
        no_write=no_write,
        tune=tune,
        pdk_finder=pdk_finder,
        osdi_support=osdi_support,
        ngspice_version=ngspice_version,
    ):
        return run.report
    bench = run.bench
    design = design_provenance(run.sim_dir, bench, run.design_texts[0])
    design["calibration"] = (
        f"noise amplitude {bench.calibration_record}'s `amplitude used` per tuple"
        if bench.na_override is None else f"--na {bench.na_override:g} A on the command line, unverified"
    )
    run.report["design"] = design

    try:
        results = []
        grid: list[DeckOutcome] = []
        for tup in bench.tuples:
            controls = run.phase("control-" + tup.name, control_jobs(bench, tup))
            grid += controls
            decks = []
            for o, noise in zip(controls, (False, True)):
                d = read_deck(o, bench.transient["settle_s"], bench.transient["periods"])
                d["tone"] = None
                decks.append(d)
            period0 = (decks[0]["edges"][-1] - decks[0]["edges"][0]) / (len(decks[0]["edges"]) - 1)
            tones = tone_groups(bench)
            jobs = tone_jobs(bench, tup, 1.0 / period0, period0, tones)
            outcomes = run.phase("tones-" + tup.name, jobs)
            grid += outcomes
            for o, tone in zip(outcomes, tones):
                d = read_deck(o, bench.transient["settle_s"], bench.transient["periods"])
                d["tone"] = tone
                decks.append(d)
            result = analyse_tuple(bench, tup, decks)
            result["_decks"] = decks
            results.append(result)
        run.report["tuples"] = results
    except (RippleError, klt_request.KltSimError, entropy_mod.TraceError) as exc:
        return run.aborted(exc)
    if run.drift_refused():
        return run.report
    run.judge([c for r in results for c in r["checks"]])
    if no_write:
        for r in results:
            r.pop("_decks", None)
            for h in r["health"]:
                h.pop("_bits", None)
        return run.report

    record = run.build_record(
        grid[0].job.tb,
        [o.job.point for o in grid],
        [o.result for o in grid],
        render_evidence(run.record_id, design, results, run.dispatches, bench),
        statistical_convention=STATISTICAL_CONVENTION,
        subset_reason=SUBSET_REASON,
        pvt_points=[
            corners.PvtPoint(_corner(tup.corner), tup.temp_c, tup.vdd) for tup in bench.tuples
        ],
    )
    payload = [
        (
            run.bundle / "evidence" / f"{EXPERIMENT}.json",
            json.dumps(
                {
                    "record_id": run.record_id,
                    "design": design,
                    "criterion": CRITERION_TEXT,
                    "dispatches": run.dispatches,
                    "toolchain": run.toolchain,
                    "bench": str(bench.source.relative_to(run.sim_dir.parent)),
                    "tuples": _jsonable(results),
                },
                indent=2,
                default=str,
            ),
        )
    ]
    payload += [
        (
            run.bundle / "evidence" / "edges" / f"{d['id']}.txt",
            "".join(f"{t:.9e}\n" for t in d["edges"]),
        )
        for r in results
        for d in r["_decks"]
    ]
    payload += [
        (run.bundle / "evidence" / "bits" / f"{h['case']}-{r['tuple']}.txt", h["_bits"] + "\n")
        for r in results
        for h in r["health"]
    ]
    for r in results:
        r.pop("_decks", None)
        for h in r["health"]:
            h.pop("_bits", None)
    return run.publish(record, payload)


def _jsonable(results: list[dict]) -> list[dict]:
    out = []
    for r in results:
        item = dict(r)
        item.pop("_decks", None)
        item["health"] = [{k: v for k, v in h.items() if k != "_bits"} for h in r["health"]]
        out.append(item)
    return out


# --------------------------------------------------------------------------
# the record
# --------------------------------------------------------------------------


def _sci(value, digits: int = 3) -> str:
    if value is None or not math.isfinite(float(value)):
        return "n/a"
    if value == 0.0:
        return "0"
    return f"{value:.{digits}e}"


def _mhz(hz: float) -> str:
    return f"{hz / 1e6:.3f} MHz"


def _verdict(p: dict) -> str:
    return f"**{p['verdict']}** ({p['peak_deviation_deg']:.2f} deg)"


def _range_cell(records, amplitude: float, ratio: str, noise: bool) -> str:
    for r in records:
        if r["amplitude_v"] == amplitude and r["ratio"] == ratio and r["noise"] == noise:
            return r["text"]
    return "not swept"


def render_evidence(record_id: str, design: dict, results, dispatches, bench: Bench) -> list[str]:
    """The record's evidence as Markdown lines for the core's renderer."""
    from . import HARNESS_VERSION

    r0 = results[0]
    c = r0["criterion"]
    lines = [
        "**CHARACTERIZATION, not acceptance.** A lock verdict with provenance for the INJ row "
        "(spec open item; `ROADMAP.md` Later). No spec row is checked, edited or claimed met, "
        "and no entropy is claimed: a ring that reads free here is not thereby random, and a "
        "health test that does not trip on a locked stream is a finding to record, not to hide.",
        "",
        f"- **Ring**: `{design['name']}` -- {design['note']}",
        f"- **Design**: `{design['path']}`, sha256 `{design['sha256']}` -- {design['stages']} "
        "series-starved `sg13_lv` inverters in the ring (`sro_ring`), one shunt-current `trnoise` "
        "source per node",
        f"- **Harness**: v{HARNESS_VERSION}; bench `sim/{EXPERIMENT}/testbench/bench.json`",
        "- **Stimulus**: `Vrip vdd vddc sin(0 amp freq)` in series with the ideal supply, "
        "`amp` the ripple's amplitude and `freq` the tone, present from time zero; the tone's "
        "phase at time t is `2 pi freq t`; `amp = 0` is the same ring without ripple",
        f"- **Noise**: {design['calibration']}; interval `nt` = {r0['nt_s']:g} s; "
        "noise-on decks are fresh processes (trnoise has no seed), compared by verdict",
        f"- **Lock criterion**: {CRITERION_TEXT} Here N = {c['window_edges']} window edges after "
        f"a {c['settle_s'] * 1e9:g} ns settle; the noise-free bound is "
        f"{c['quiet_bound_deg']:g} deg; the noise-on bound is {c['walk_fraction']:g} x "
        f"360 sigma_1 sqrt(N) / T_0 = {c['walk_bound_deg']:.3f} deg at the free ring's measured "
        "sigma_1 and T_0 (per tuple below). A noise-free deck resolves a detuning of "
        f"Phi_off / (360 N) = {c['quiet_resolution_rel']:.2e} relative: a free ring closer than "
        "that to the tone reads locked in the noise-free deck, whose noise-on twin is then the "
        "verdict. The row's band, 10 kHz to 200 MHz, is applied to every frequency as inside or "
        "outside.",
        "- **Where each phase ran**: " + phase_lines(dispatches),
        "",
    ]
    for r in results:
        ref, cost = r["reference"], r["cost"]
        lines += [
            f"### Tuple `{r['tuple']}`: `{r['corner']}` / {r['temp_c']:g} C / {r['vdd']:.2f} V",
            "",
            f"- **Free-running reference** (no ripple): period {_sci(ref['period_s'])} s "
            f"({_mhz(ref['frequency_hz'])}), noise-on `sigma_1` {_sci(ref['sigma_1_s'])} s; the "
            f"noise-free control's peak phase deviation against its own mean frequency "
            f"{ref['quiet']['peak_deviation_deg']:.4f} deg (the numerical floor); the noise-on "
            f"control so judged: peak {ref['noisy']['peak_deviation_deg']:.3f} deg against the "
            f"{c['walk_bound_deg']:.3f} deg bound -> **{ref['noisy']['verdict']}**",
            "",
            "**Verdict at the spec's 30 mV** (noise-on is the verdict; noise-free is the "
            "deterministic control beside it; halved is the same deck at half the time step, "
            "`nt` and `na` unchanged):",
            "",
            "| ratio | tone | offset | band | noise-on | noise-free | halved on / off | "
            "noise-on freq. error | noise-on sigma_1 (ps) | seconds on / off |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        verdict = [p for p in r["points"] if p["group"] == "verdict"]
        halved = {(h["tag"], h["noise"]): h for h in r["halving"]}
        for p in verdict:
            if not p["noise"]:
                continue
            twin = next(
                q for q in verdict
                if not q["noise"] and q["ratio"] == p["ratio"] and q["offset"] == p["offset"]
            )
            cells = []
            for noise in (True, False):
                h = halved.get((p["tag"], noise))
                cells.append(
                    "not run" if h is None else
                    f"{h['verdict_full']} / {h['verdict_halved']} ({h['peak_full_deg']:.2f} / "
                    f"{h['peak_halved_deg']:.2f} deg)"
                )
            lines.append(
                f"| {p['ratio']} | {_mhz(p['freq_hz'])} | {p['offset']:+.2%} | "
                f"{'inside' if p['in_band'] else 'outside'} | {_verdict(p)} | {_verdict(twin)} | "
                f"{cells[0]} | {p['frequency_error_rel']:+.2e} | {p['sigma_1_s'] * 1e12:.3f} | "
                f"{p['seconds']:.0f} / {twin['seconds']:.0f} |"
            )
        lines += ["", "**Lock range against amplitude** (the longest run of adjacent locked "
                  "offsets on each grid; `<=` / `>=` is open at the grid's edge):", "",
                  "| amplitude | ratio | noise-free | noise-on |", "|---|---|---|---|"]
        for amplitude in bench.amplitudes_v:
            for ratio in sorted({x["ratio"] for x in r["points"] if x["group"] in ("verdict", "range")}):
                on = _range_cell(r["lock_ranges"], amplitude, ratio, True)
                lines.append(
                    f"| {amplitude_v_text(amplitude)} | {ratio} | "
                    f"{_range_cell(r['lock_ranges'], amplitude, ratio, False)} | "
                    f"{on if on != 'not swept' else '--'} |"
                )
        ctrl = [p for p in r["points"] if p["group"] == "control"]
        lines += [
            "",
            "**Large-tone control** (noise-on): "
            + "; ".join(
                f"{p['amplitude_v'] * 1e3:.0f} mV at {p['ratio']} {p['offset']:+.1%} "
                f"({_mhz(p['freq_hz'])}): {_verdict(p)}, freq. error {p['frequency_error_rel']:+.1e}"
                for p in ctrl
            )
            + ". A locked reading here and a free no-ripple control is the criterion's "
            "positive and negative control.",
            "",
            "**Health tests** (`verification/health_model.py`: RCT and APT at the spec's cutoffs, "
            f"C_RCT = {bench.health['c_rct']}, C_APT = {bench.health['c_apt']}, window "
            f"{bench.health['window']}; {bench.health['samples']} samples at f_s = "
            f"{bench.health['fs_hz'] / 1e6:g} MHz = {bench.health['samples'] / bench.health['fs_hz'] * 1e6:.0f} us, "
            f"{bench.health['samples'] // bench.health['window']} APT windows, from a stated model "
            "built from the simulated phase because one APT window is 128 us and a transient holds "
            f"about {r['points'][0]['tstop_s'] * 1e9:.0f} ns). {r['health_note']}:",
            "",
            "| case | source deck | model | samples | first trip RCT / APT | longest run | ones | "
            "ideal pattern |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for h in r["health"]:
            model = (
                f"white period jitter, sigma_1 {_sci(h['model']['sigma_1_s'])} s"
                if h["case"] == "free" else
                f"locked grid at {h['model']['amplitude_v'] * 1e3:.0f} mV, AR(1) a = "
                f"{h['model']['ar1_a']:.3f}, innovation "
                f"{math.degrees(h['model']['ar1_innovation_rad']):.3f} deg"
            )
            pattern = (
                f"period {h['beat_denominator']} samples (f/f_s = {h['beat_ratio']})"
                if "beat_denominator" in h and h["beat_denominator"] <= h["samples"] else
                ("none within the stream" if "beat_denominator" in h else "--")
            )
            lines.append(
                f"| {h['case']} | `{h['source']}` | {model} | {h['samples']} | "
                f"{h['rct_first_trip'] or 'none'} / {h['apt_first_trip'] or 'none'} | "
                f"{h['longest_run']} | {h['ones_fraction']:.3f} | {pattern} |"
            )
        lines += [
            "",
            "A trip is recorded as a trip and no trip as no trip: a balanced periodic lock can "
            "pass RCT and APT (spec \"Bounded claims\", F7), and the stream is a model, not a "
            "transient. Edge times of every deck: `evidence/edges/<deck>.txt`; the bits fed to "
            "the model: `evidence/bits/<case>.txt`; every deck and log under `units/`.",
            "",
            f"**Time per point and the cost of the row's sweep**: this run's decks ran "
            f"{cost['tstop_s'] * 1e9:.0f} ns in {cost['seconds_per_deck']:.0f} s each on a fleet "
            f"worker ({cost['measured_ns_per_s']:.2f} ns of transient per second; noise-free "
            f"control {cost['quiet_seconds']:.0f} s, noise-on control {cost['noisy_seconds']:.0f} s; "
            f"{cost['decks']} decks, {cost['deck_cpu_s'] / 60:.0f} CPU-minutes in all). The INJ "
            f"row's sweep is {cost['geometric_points']} geometric points over "
            f"{cost['decades']:.2f} decades plus {cost['dense_points']} dense points ("
            + ", ".join(f"{k}: {v} sets" for k, v in cost["dense_sets"].items())
            + f") = {cost['points']} points, {cost['sweep_decks']} decks at "
            f"{bench.sweep['runs_per_point']} noise-on runs each: {cost['cpu_hours']:.1f} CPU-hours, "
            f"about {cost['fleet_job_hours']:.1f} fleet job-hours at {FLEET_WORKERS} workers, at "
            "this deck's length. That length holds "
            f"{MIN_TONE_PERIODS:g} tone periods only down to {_mhz(cost['deck_covers_down_to_hz'])}; "
            "below it a deck must grow as "
            f"{MIN_TONE_PERIODS:g}/f, by {cost['length_factor_at_band_low']:.0f}x at the band's "
            "10 kHz, so the low decades of the row's sweep are not reachable by this transient "
            "method as decked here.",
            "",
        ]
    lines += ["### Checks", ""]
    for c in (y for x in results for y in x["checks"]):
        lines.append(f"- {'PASS' if c['pass'] else '**FAIL**'} `{c['name']}`: {c['detail']}")
    lines.append("")
    return lines


def amplitude_v_text(amplitude: float) -> str:
    return f"{amplitude * 1e3:.0f} mV"


CRITERION_TEXT = (
    "the rising edges of the ring output at VDD/2 in the window are t_k; a tone at f is named "
    "n:m for f_osc,i = m f / n (n tone cycles per m ring periods in one beat: 1:1 is f, 1:2 is "
    "f/2, 2:1 is 2f, 1:5 is f/5); the beat phase Psi_k = 2 pi m f (t_k - t_0) wrapped to "
    "(-pi, pi] is constant under an n:m lock, and its deterministic intra-beat pattern is "
    "removed by taking each edge's deviation from the circular mean of its class k mod m; the "
    "ring is locked when the peak deviation over the window is at most a bound, else free."
)


def format_report(report: dict) -> str:
    lines = [f"== sg13g2-trng supply-ripple bench ({report['experiment']}) =="]
    if "design" in report:
        lines.append(f"ring: {report['design']['name']} ({report['design']['path']})")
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
            ref = r["reference"]
            lines.append(
                f"  {r['tuple']:<16} f0={_mhz(ref['frequency_hz'])} sigma1={_sci(ref['sigma_1_s'])} s "
                f"bound_on={r['criterion']['walk_bound_deg']:.3f} deg control={ref['noisy']['verdict']}"
            )
            for p in r["points"]:
                if p["group"] == "verdict" and p["noise"]:
                    lines.append(
                        f"    {p['ratio']} {p['offset']:+.2%} {_mhz(p['freq_hz']):>14} "
                        f"{'in ' if p['in_band'] else 'out'} {p['verdict']:<6} "
                        f"{p['peak_deviation_deg']:6.2f} deg"
                    )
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
        prog="python3 -m harness.supply_ripple",
        description="supply-ripple bench: does the starved ring lock to a tone on its supply? "
        "Lock verdicts at the spec's 30 mV, the lock range against amplitude, the health tests' "
        "response and the cost of the INJ sweep.",
        timeout_s=DEFAULT_TIMEOUT_S,
        options=(
            ("--candidate", dict(default=None, help="a ring of bench.json's candidates to measure")),
            ("--ring", dict(default=None, help="a starved-ring netlist defining sro_ring")),
            ("--na", dict(type=float, default=None, help="calibrated trnoise amplitude in A for a "
                         "ring other than the committed cell")),
            ("--max-workers", dict(type=int, default=None, help="worker limit staged on every fleet request")),
            ("--capacity-wait-s", dict(type=float, default=None, help="seconds each fleet launch "
                                 "waits out a capacity refusal (default 600)")),
            ("--max-units-per-job", dict(type=int, default=None, help="fleet job cap in decks")),
            ("--max-concurrent-jobs", dict(type=int, default=None, help="fleet shards in flight")),
            ("--halve-noise", dict(default=None, help="noise states re-run at half the step: on, off or on,off")),
        ),
    )


if __name__ == "__main__":
    sys.exit(main())

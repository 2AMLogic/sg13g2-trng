"""Jitter-energy bench: the starved delay cell's ``a`` and ``E_cycle``.

BLOCK-SPECIFIC runner on top of the generic core (issue #24, first slice).
It characterizes and accepts nothing: no spec row is checked and no row is
claimed met.  Per fixed PVT tuple it

1. **calibrates** one shunt-current ``trnoise`` source per ring node against
   the ``.noise`` band integral of the delay cell on the same design netlist
   at the same tuple.  The cell is stood at its slewing operating point
   (``testbench/cell.sp``): input at a rail, output held at mid-supply by an
   ideal inductor.  The target is the cell's output-referred ``.noise`` band
   integral over ``[f1, f2]`` divided by the band integral of its output
   impedance squared from ``.ac`` on the same deck -- the current density a
   shunt source needs to reproduce that integral.  ``f1`` sits above the
   flicker corner, so the target is the white part: flicker stays excluded
   as the spec states.
2. **measures what the sources deliver** in a transient of the ring deck
   itself: each source is in series with a 0 V sense source, and the recorded
   sense current gives the delivered density (``jitter.delivered_density``).
   The amplitude is corrected once so the delivered density meets the
   target, and a second sense run after the correction is the recorded
   calibration check: the injected equivalent must reproduce the ``.noise``
   band integral within ``checks.calibration_tolerance`` on the deck that
   runs.
3. **runs the trial protocol**: ``trials`` fresh ngspice processes with the
   sources on, plus the same deck with the sources off (``na=0``).  Each run
   gives period jitter ``sigma_1``, the random-walk rate ``kappa**2``, the
   ring power and ``E_cycle``; the tuple gives ``a`` with a 95 % Student-t
   interval across its trials, placed against the DR-0001 planning window.
4. **checks the unforced start-up** at each tuple (issue #67): the ring deck
   with no ``.ic`` and a supply that ramps up from 0 V, once noise-free and
   once with the sources at the trial amplitude.  A ring that does not start
   unforced is reported as needing a forced initial condition; its trials
   still run, because they keep the ``.ic`` every earlier record used.  The
   trial transient runs ``startup_s`` plus ``startup_periods`` unforced
   periods, so a slower or a three-stage candidate holds as many periods as
   the committed cell (the tuple's ``tstop_s`` when the unforced ring gives
   no period).

``bench.json`` also names the re-sizing sweep's candidate cells
(``candidates``, issue #67): ``--candidate NAME`` measures one of them in
place of the committed cell, with its own stage count, and names it in the
record.  Without the flag the bench measures ``design_netlist``, as before.

``--grid full`` (issue #153) runs the same protocol at all 45 points of the
spec's analog grid (:func:`full_grid`) instead of the three fixed tuples.
Its three phases each cover every tuple in one request, and a tuple that
cannot be measured -- a deck that errors or times out, a ring that does not
oscillate -- is recorded as a failed tuple beside the others instead of
ending the run.  The record names the tuple that needs the most rings.

Every deck is composed by the core (``runner.compose_deck``) with the design
netlist inlined through the ``extra_subckts`` hook, so a fleet-bound deck is
self-contained.  A phase of two or more decks goes to the batch fleet as one
``klt sim`` request (``harness.klt_request``); an explicit ``--backend
local`` keeps everything on this host.  The record is append-only under
``sim/jitter-energy/records/`` with its bundle under ``corners/<id>/``.

The run from the resolved toolchain to the written record is one scaffold,
:class:`BenchRun`, which ``harness.sampler_aperture`` runs on too: what a
bundle retains and how a worker's toolchain is judged is decided here once.

ngspice-47 notes this bench relies on (measured 2026-12-19): ``wrdata``
writes a scale column before every vector; ``onoise_spectrum`` and
``onoise_total`` are amplitude densities (V/sqrt(Hz), V), not V^2/Hz and V^2;
``.noise`` needs an input source with an AC value; ``trnoise na nt`` breaks
the timestep at every ``nt`` and is smooth in between, delivering a white
one-sided density of ``2 na^2 nt`` well below ``1/(2 nt)``.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import functools
import hashlib
import json
import math
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import corners, jitter, klt_request, ring_start, runner, sg13g2
from . import entropy as entropy_mod
from . import pdk as pdk_mod
from . import report as report_mod
from . import testbench as testbench_mod
from . import toolchain as toolchain_mod
from .evidence import BaseExtensions
from .strict_json import no_duplicate_keys

SIM_DIR = pdk_mod.SIM_DIR
EXPERIMENT = "jitter-energy"
BENCH_FILENAME = "bench.json"
EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_DRIFT = 0, 1, 2, 3
DEFAULT_TIMEOUT_S = 1800
KS = (1, 2, 4, 8)
STATES = ("pull_down", "pull_up")
NOISE_FILE = "noise.txt"
AC_FILE = "ac.txt"
WAVE_FILE = "wave.txt"
SENSE_FILE = "sense.txt"
TRAN_MEASURE = {
    "i_supply_a": "-mean(i(vvdd))",
    "vout_max_v": "vecmax(v(out))",
    "vout_min_v": "vecmin(v(out))",
}

REPLAY_NOTE = (
    "trnoise exposes no seed on this ngspice build: its generator is initialised "
    "from the process id (WaGauss), so no trial can be replayed and every trial is "
    "a fresh process. Distinct waveforms are checked; cross-run statistical "
    "independence is unverified (spec open item 5). This is characterization."
)
STATISTICAL_CONVENTION = (
    "one shunt-current ngspice trnoise source per ring node, white, interval nt from "
    "bench.json, amplitude calibrated per tuple against the cell's .noise band "
    "integral; flicker excluded by band and by source; no seed exists for trnoise"
)
SUBSET_REASON = (
    "the three fixed tuples of spec/target-spec.md (Mismatch corner selection) are "
    "the scope of issue #24's first slice; the full 45-point grid, mismatch Monte "
    "Carlo and the sampler aperture are out of scope"
)
GRID_SUBSET_REASON = (
    "the run named some of the 45 points of the analog grid (--grid full --tuples); "
    "mismatch Monte Carlo and the sampler aperture are out of scope"
)
FIXED_GRID, FULL_GRID = "fixed", "full"
GRIDS = (FIXED_GRID, FULL_GRID)
#: Where spec/target-spec.md (open item 3) expects the entropy-binding corner.
EXPECTED_BINDING = ("ss", 125.0, 1.08)
_COUNTS = ("no", "one", "two", "three")
_ALL_TUPLES = "three fixed tuples"
CLAIM = (
    "CHARACTERIZATION: jitter-energy constant a and per-cycle energy E_cycle of the "
    f"candidate starved ring at {_ALL_TUPLES}; no spec row is accepted or claimed"
)
CANDIDATE_CLAIM = (
    "CHARACTERIZATION: jitter-energy constant a and per-cycle energy E_cycle of "
    "candidate cell {name} at {tuples}; no spec row is accepted or claimed"
)


def tuples_phrase(bench: Bench) -> str:
    """How much of the spec's fixed-tuple set this bench runs, for its claim:
    the usual phrase when it is all three, and otherwise the count with the
    names, so a record of one tuple does not claim three."""
    names = [t.name for t in bench.tuples]
    if bench.grid == FULL_GRID:
        size = len(full_grid(bench.tuples))
        if len(names) == size:
            return f"all {size} tuples of the analog grid"
        return f"{len(names)} of the {size} tuples of the analog grid ({', '.join(names)})"
    if len(names) == 3:
        return _ALL_TUPLES
    count = _COUNTS[len(names)] if len(names) < len(_COUNTS) else str(len(names))
    return f"{count} fixed tuple{'' if len(names) == 1 else 's'} ({', '.join(names)})"


DEFAULT_CANDIDATE_NOTE = (
    "the design netlist bench.json names when no --candidate is given"
)


class BenchError(ValueError):
    """The bench configuration or its inputs are malformed."""


# --------------------------------------------------------------------------
# wrdata readers
# --------------------------------------------------------------------------


def _rows(path) -> Iterator[list[str]]:
    """The fields of each data row in turn; blank and ``#`` lines are skipped.

    The file is read a line at a time, so a reader holds one row of text
    beside the numbers it keeps.  Each line still goes through
    ``splitlines``: a form feed and the other separators that file iteration
    reads past end a row too, and ``split`` alone would fold them into the
    neighbouring row.
    """
    with Path(path).open() as handle:
        for physical in handle:
            for line in physical.splitlines():
                fields = line.split()
                if fields and not fields[0].startswith("#"):
                    yield fields


def read_wrdata_pairs(path) -> list[list[float]]:
    """``wrdata f v`` for one real vector: ``[scale, value]`` per row."""
    out = []
    for fields in _rows(path):
        if len(fields) < 2:
            raise jitter.TraceError(f"{path}: malformed wrdata row {' '.join(fields)!r}")
        out.append([float(fields[0]), float(fields[-1])])
    return out


def read_wrdata_real(path, count: int) -> list[list[float]]:
    """``wrdata f v1 .. vn`` for ``count`` real vectors: ``2 * count``
    columns, a scale column preceding every vector after the first; the
    values are the odd columns."""
    out = []
    for fields in _rows(path):
        if len(fields) < 2 * count:
            raise jitter.TraceError(
                f"{path}: expected {2 * count} columns, got {' '.join(fields)!r}"
            )
        out.append([float(fields[0])] + [float(fields[2 * i + 1]) for i in range(count)])
    return out


def read_wrdata_complex(path) -> list[list[float]]:
    """``wrdata f v`` for a complex vector: ``[scale, real, imag]`` per row."""
    out = []
    for fields in _rows(path):
        if len(fields) < 3:
            raise jitter.TraceError(f"{path}: malformed wrdata row {' '.join(fields)!r}")
        out.append([float(fields[0]), float(fields[-2]), float(fields[-1])])
    return out


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Tuple:
    name: str
    corner: str
    temp_c: float
    vdd: float
    tstop_s: float


@dataclass(frozen=True)
class Candidate:
    """One named cell of the re-sizing sweep: a design netlist with the
    committed cell's interface and the ring's stage count."""

    name: str
    design: Path
    nodes: int
    note: str
    #: the control candidate's account of the first record (:func:`_control`);
    #: ``None`` for every other candidate
    control: dict | None = None


@dataclass(frozen=True)
class Bench:
    design: Path
    cell_fragment: Path
    ring_fragment: Path
    startup_fragment: Path
    candidates: tuple[Candidate, ...]
    tuples: tuple[Tuple, ...]
    trials: int
    nodes: int
    nt_s: float
    states: dict[str, float]
    f1_hz: float
    f2_hz: float
    sweep_f1_hz: float
    points_per_decade: int
    tstep_s: float
    tmax_s: float
    startup_s: float
    sense_tstart_s: float
    sense_tstop_s: float
    startup_ramp_s: float
    startup_tstop_s: float
    startup_periods: float
    checks: dict[str, float]
    options: tuple[str, ...]
    source: Path
    #: the candidate cell the bench measures, when ``--candidate`` named one
    candidate: Candidate | None = None
    #: which points ``tuples`` was taken from: ``bench.json``'s fixed tuples
    #: or the spec's whole analog grid (:func:`full_grid`)
    grid: str = FIXED_GRID


_ANY = object()


def _number(value, where: str, source: Path, *, positive: bool = True) -> float:
    # positive: > 0; False: >= 0; jitter.ANY... use _ANY for any finite value.
    if positive is _ANY:
        ok = (
            not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
        )
    else:
        ok = (
            not isinstance(value, bool)
            and isinstance(value, (int, float))
            and math.isfinite(value)
            and (value > 0 if positive else value >= 0)
        )
    if not ok:
        kind = "positive" if positive is True and positive is not _ANY else "finite"
        raise BenchError(f"{source}: {where} must be a finite {kind} number, got {value!r}")
    return float(value)


def _object(value, where: str, source: Path) -> dict:
    if not isinstance(value, dict):
        raise BenchError(f"{source}: {where} must be an object, got {type(value).__name__}")
    return value


def _exact(value, keys: tuple[str, ...], where: str, source: Path, optional=()) -> dict:
    # A `_`-prefixed key is commentary and is never a setting.
    settings = {
        k: v for k, v in _object(value, where, source).items() if not k.startswith("_")
    }
    keys = (*keys, *(k for k in optional if k in settings))
    unknown = sorted(set(settings) - set(keys))
    missing = sorted(set(keys) - set(settings))
    if unknown or missing:
        raise BenchError(
            f"{source}: {where} must hold exactly {', '.join(keys)} "
            f"(unknown: {unknown or 'none'}; missing: {missing or 'none'})"
        )
    return settings


def _int(value, where: str, source: Path, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise BenchError(f"{source}: {where} must be an integer >= {minimum}, got {value!r}")
    return value


def load_bench(path: Path) -> Bench:
    """Load and validate ``sim/jitter-energy/testbench/bench.json``."""
    path = Path(path)
    try:
        raw = json.loads(path.read_text(), object_pairs_hook=no_duplicate_keys)
    except (OSError, ValueError) as exc:
        raise BenchError(f"{path}: {exc}") from exc
    raw = _exact(
        raw,
        (
            "design_netlist",
            "cell_fragment",
            "ring_fragment",
            "startup_fragment",
            "candidates",
            "tuples",
            "trials",
            "nodes",
            "noise",
            "transient",
            "checks",
            "options",
        ),
        "top level",
        path,
    )
    base = path.parent.parent  # paths in bench.json are relative to sim/jitter-energy/
    design = (base / raw["design_netlist"]).resolve()
    cell = (base / raw["cell_fragment"]).resolve()
    ring = (base / raw["ring_fragment"]).resolve()
    startup = (base / raw["startup_fragment"]).resolve()
    for p in (design, cell, ring, startup):
        if not p.is_file():
            raise BenchError(f"{path}: {p} is not a file")
    candidates_raw = raw["candidates"]
    if not isinstance(candidates_raw, list) or not candidates_raw:
        raise BenchError(f"{path}: 'candidates' must be a non-empty array")
    candidate_names: set[str] = set()
    pending = []
    for i, c in enumerate(candidates_raw):
        where = f"candidates[{i}]"
        c = _exact(c, ("name", "design_netlist", "nodes", "note"), where, path, ("control",))
        if not isinstance(c["name"], str) or not c["name"].strip() or c["name"] in candidate_names:
            raise BenchError(f"{path}: {where}.name must be a unique non-blank string")
        candidate_names.add(c["name"])
        if not isinstance(c["note"], str) or not c["note"].strip():
            raise BenchError(f"{path}: {where}.note must be a non-blank string")
        if not isinstance(c["design_netlist"], str) or not c["design_netlist"].strip():
            raise BenchError(f"{path}: {where}.design_netlist must be a non-blank string")
        c_design = (base / c["design_netlist"]).resolve()
        if not c_design.is_file():
            raise BenchError(f"{path}: {c_design} is not a file")
        pending.append((where, c, c_design))
    tuples_raw = raw["tuples"]
    if not isinstance(tuples_raw, list) or not tuples_raw:
        raise BenchError(f"{path}: 'tuples' must be a non-empty array")
    names: set[str] = set()
    tuples = []
    for i, t in enumerate(tuples_raw):
        t = _exact(t, ("name", "corner", "temp_c", "vdd", "tstop_s"), f"tuples[{i}]", path)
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
                tstop_s=_number(t["tstop_s"], f"tuples[{i}].tstop_s", path),
            )
        )
    # The control's account names the bench's tuples, so it is read once
    # they are known; at most one candidate carries it.
    controls = [c.get("control") for _, c, _ in pending]
    if sum(control is not None for control in controls) > 1:
        raise BenchError(f"{path}: at most one candidate may carry a 'control'")
    candidates = [
        Candidate(
            name=c["name"],
            design=c_design,
            nodes=_int(c["nodes"], f"{where}.nodes", path, 1),
            note=c["note"],
            control=(
                _control(c["control"], f"{where}.control", path, names)
                if c.get("control") is not None
                else None
            ),
        )
        for where, c, c_design in pending
    ]
    noise = _exact(
        raw["noise"],
        ("nt_s", "states", "f1_hz", "f2_hz", "sweep_f1_hz", "points_per_decade"),
        "'noise'",
        path,
    )
    states = _object(noise["states"], "'noise'.states", path)
    if set(states) != set(STATES):
        raise BenchError(f"{path}: 'noise'.states must hold exactly {', '.join(STATES)}")
    for key, value in states.items():
        if isinstance(value, bool) or value not in (0, 1):
            raise BenchError(f"{path}: noise.states.{key} must be 0 or 1, got {value!r}")
    f1 = _number(noise["f1_hz"], "noise.f1_hz", path)
    f2 = _number(noise["f2_hz"], "noise.f2_hz", path)
    fs1 = _number(noise["sweep_f1_hz"], "noise.sweep_f1_hz", path)
    if not fs1 < f1 < f2:
        raise BenchError(f"{path}: need sweep_f1_hz < f1_hz < f2_hz")
    transient = _exact(
        raw["transient"],
        (
            "tstep_s",
            "tmax_s",
            "startup_s",
            "sense_tstart_s",
            "sense_tstop_s",
            "startup_ramp_s",
            "startup_tstop_s",
            "startup_periods",
        ),
        "'transient'",
        path,
    )
    tr = {k: _number(transient[k], f"transient.{k}", path) for k in transient}
    checks_raw = _exact(
        raw["checks"],
        (
            "min_periods",
            "control_max_fraction",
            "calibration_tolerance",
            "white_band_max_ratio",
            "max_linearity_residual",
            "min_high_fraction",
            "max_low_fraction",
        ),
        "'checks'",
        path,
    )
    checks = {k: _number(v, f"checks.{k}", path, positive=False) for k, v in checks_raw.items()}
    if not 0.0 < checks["control_max_fraction"] < 1.0:
        raise BenchError(f"{path}: checks.control_max_fraction must lie in (0, 1)")
    options = raw["options"]
    if not isinstance(options, list) or not all(isinstance(o, str) and o.strip() for o in options):
        raise BenchError(f"{path}: 'options' must be an array of non-blank strings")
    return Bench(
        design=design,
        cell_fragment=cell,
        ring_fragment=ring,
        startup_fragment=startup,
        candidates=tuple(candidates),
        tuples=tuple(tuples),
        trials=_int(raw["trials"], "'trials'", path, 1),
        nodes=_int(raw["nodes"], "'nodes'", path, 1),
        nt_s=_number(noise["nt_s"], "noise.nt_s", path),
        states={k: float(v) for k, v in states.items()},
        f1_hz=f1,
        f2_hz=f2,
        sweep_f1_hz=fs1,
        points_per_decade=_int(noise["points_per_decade"], "noise.points_per_decade", path, 10),
        tstep_s=tr["tstep_s"],
        tmax_s=tr["tmax_s"],
        startup_s=tr["startup_s"],
        sense_tstart_s=tr["sense_tstart_s"],
        sense_tstop_s=tr["sense_tstop_s"],
        startup_ramp_s=tr["startup_ramp_s"],
        startup_tstop_s=tr["startup_tstop_s"],
        startup_periods=tr["startup_periods"],
        checks=checks,
        options=tuple(options),
        source=path,
    )


def _control(raw, where: str, source: Path, tuples: set[str]) -> dict:
    """The control candidate's account of the first record: what it measured
    at the bench's tuples, the tolerance the control must reproduce
    `E_cycle` and the period within, and how far above the first record's
    noise-off level a noise-off run may lie."""
    c = _exact(
        raw,
        ("record", "reproduction_tolerance", "noise_off_max_multiple", "tuples"),
        where,
        source,
    )
    if not isinstance(c["record"], str) or not c["record"].strip():
        raise BenchError(f"{source}: {where}.record must be a non-blank string")
    tolerance = _number(c["reproduction_tolerance"], f"{where}.reproduction_tolerance", source)
    if tolerance >= 1.0:
        raise BenchError(f"{source}: {where}.reproduction_tolerance must lie in (0, 1)")
    multiple = _number(c["noise_off_max_multiple"], f"{where}.noise_off_max_multiple", source)
    if multiple <= 1.0:
        raise BenchError(f"{source}: {where}.noise_off_max_multiple must exceed 1")
    rows = c["tuples"]
    if not isinstance(rows, list) or not rows:
        raise BenchError(f"{source}: {where}.tuples must be a non-empty array")
    measured: dict[str, dict] = {}
    keys = ("name", "a", "a_interval", "e_cycle_j", "period_s", "noise_off_sigma_1_s")
    for j, row in enumerate(rows):
        at = f"{where}.tuples[{j}]"
        row = _exact(row, keys, at, source)
        name = row["name"]
        if not isinstance(name, str) or name not in tuples:
            raise BenchError(f"{source}: {at}.name must name a tuple of the bench")
        if name in measured:
            raise BenchError(f"{source}: {at}.name names {name!r} twice")
        interval = row["a_interval"]
        if not isinstance(interval, list) or len(interval) != 2:
            raise BenchError(f"{source}: {at}.a_interval must be [lo, hi]")
        lo, hi = (_number(v, f"{at}.a_interval", source, positive=_ANY) for v in interval)
        if lo > hi:
            raise BenchError(f"{source}: {at}.a_interval must be ordered [lo, hi]")
        measured[name] = {
            "a": _number(row["a"], f"{at}.a", source, positive=_ANY),
            "a_interval": [lo, hi],
            "e_cycle_j": _number(row["e_cycle_j"], f"{at}.e_cycle_j", source),
            "period_s": _number(row["period_s"], f"{at}.period_s", source),
            "noise_off_sigma_1_s": _number(
                row["noise_off_sigma_1_s"], f"{at}.noise_off_sigma_1_s", source, positive=False
            ),
        }
    return {
        "record": c["record"],
        "reproduction_tolerance": tolerance,
        "noise_off_max_multiple": multiple,
        "tuples": measured,
    }


def first_record(bench: Bench) -> dict | None:
    """The first record's account, as the control candidate carries it, or
    ``None`` when no candidate does."""
    return next((c.control for c in bench.candidates if c.control is not None), None)


def select_candidate(bench: Bench, name: str) -> Bench:
    """The bench measuring candidate ``name``: its design netlist in place of
    the committed cell's and its stage count as the node count."""
    for candidate in bench.candidates:
        if candidate.name == name:
            return replace(bench, design=candidate.design, nodes=candidate.nodes, candidate=candidate)
    raise BenchError(
        f"{bench.source}: unknown candidate {name!r}; known: "
        + ", ".join(c.name for c in bench.candidates)
    )


def full_grid(fixed: tuple[Tuple, ...]) -> tuple[Tuple, ...]:
    """The spec's analog grid as bench tuples: the five process corners
    crossed with the three temperatures and the three supplies, 45 points.

    A point that is one of ``fixed`` (``bench.json``'s tuples) keeps that
    tuple's name and ``tstop_s``, so the first record's account still finds
    it by name; every other point is named after its coordinates
    (``fs_-40c_1.08v``) and falls back to the longest fixed ``tstop_s``."""
    sg13g2.register_corners()
    known = {(t.corner, t.temp_c, t.vdd): t for t in fixed if t.name}
    longest = max(t.tstop_s for t in fixed)
    return tuple(
        known.get((p.corner.name, p.temp_c, p.vdd))
        or Tuple(p.corner_id, p.corner.name, p.temp_c, p.vdd, longest)
        for p in corners.build_grid(
            corners.resolve_corners(["mos"]),
            corners.DEFAULT_TEMPERATURES_C,
            corners.supply_points(),
        )
    )


def select_grid(bench: Bench, grid: str) -> Bench:
    """The bench over ``grid``: its own fixed tuples, or all 45 points."""
    if grid not in GRIDS:
        raise BenchError(f"unknown grid {grid!r}; choose one of {', '.join(GRIDS)}")
    if grid == FIXED_GRID:
        return bench
    return replace(bench, tuples=full_grid(bench.tuples), grid=FULL_GRID)


# --------------------------------------------------------------------------
# decks
# --------------------------------------------------------------------------


def design_hook(design_texts):
    """``extra_subckts`` hook: the OSDI prelude, then every design netlist's
    own lines, so each deck is self-contained and fleet-portable."""

    def hook(pdk) -> list[str]:
        lines = list(sg13g2.osdi_prelude(pdk))
        for text in design_texts:
            lines += text.splitlines()
        return lines

    return hook


@dataclass(frozen=True)
class DeckJob:
    """One deck the bench composes, runs and reads back."""

    kind: str  # calibration-noise | calibration-ac | sense | control | trial
    tb: testbench_mod.Testbench
    point: corners.PvtPoint
    outputs: tuple[str, ...]
    tup: Tuple
    label: str = ""


def _corner(name: str) -> corners.Corner:
    sg13g2.register_corners()
    try:
        return corners.resolve_corners([name])[0]
    except corners.CornerSelectionError as exc:
        raise BenchError(f"{EXPERIMENT}: {exc}") from exc


def _testbench(bench: Bench, netlist: Path, name: str, analyses, measure, params):
    return testbench_mod.Testbench(
        directory=bench.source.parent,
        name=name,
        # bench.json stands in for the core's tb.json: its bytes are what the
        # record's manifest hash names.
        manifest_bytes=bench.source.read_bytes(),
        netlist=netlist,
        # The unforced start-up and the cell's own decks take no start line.
        deck_lines=(
            ring_start.start_lines(bench.design.read_text())
            if netlist == bench.ring_fragment
            else ()
        ),
        description="jitter-energy characterization deck (issue #24): a measured value "
        "with provenance, not a spec check",
        claim=(
            CLAIM.replace(_ALL_TUPLES, tuples_phrase(bench))
            if bench.candidate is None
            else CANDIDATE_CLAIM.format(name=bench.candidate.name, tuples=tuples_phrase(bench))
        ),
        netlist_provenance="schematic",
        analyses=tuple(analyses),
        measure=dict(measure),
        params=dict(params),
        options=bench.options,
        evidence=BaseExtensions(
            record_kind="characterization",
            data_provenance="simulated: ngspice transient noise calibrated against .noise",
        ),
    )


def calibration_jobs(bench: Bench, tup: Tuple) -> list[DeckJob]:
    """``.noise`` and ``.ac`` decks of the cell, one pair per transition state."""
    corner = _corner(tup.corner)
    sweep = f"dec {bench.points_per_decade} {bench.sweep_f1_hz:g} {bench.f2_hz:g}"
    jobs = []
    for state in STATES:
        for short, analyses, outputs, measure in (
            (
                "noise",
                (
                    f"noise v(out) Ical {sweep}",
                    "setplot noise1",
                    f"wrdata {NOISE_FILE} frequency onoise_spectrum",
                    "setplot noise2",
                ),
                (NOISE_FILE,),
                {"noise_total_v": "onoise_total"},
            ),
            ("ac", (f"ac {sweep}", f"wrdata {AC_FILE} frequency v(out)"), (AC_FILE,), {}),
        ):
            tb = _testbench(
                bench,
                bench.cell_fragment,
                f"{EXPERIMENT}-calibration-{short}",
                analyses,
                measure,
                {"vin_frac": bench.states[state]},
            )
            point = corners.PvtPoint(
                corner=replace(corner, name=f"{corner.name}-cal-{state}-{short}"),
                temp_c=tup.temp_c,
                vdd=tup.vdd,
            )
            jobs.append(DeckJob(f"calibration-{short}", tb, point, outputs, tup, label=state))
    return jobs


def _tran_analyses(bench: Bench, tstop_s: float, tstart_s: float, *, sense: bool) -> list[str]:
    lines = [f"tran {bench.tstep_s:g} {tstop_s:g} {tstart_s:g} {bench.tmax_s:g}"]
    if sense:
        # The sources sit inside the ring instance ``Xr`` (ring.sp), so their
        # expanded names are ``v.xr.vsen<n>``.
        lines.append(
            f"wrdata {SENSE_FILE} "
            + " ".join(f"i(v.xr.vsen{i})" for i in range(1, bench.nodes + 1))
        )
    else:
        lines.append(f"wrdata {WAVE_FILE} v(out)")
    return lines


def sense_job(bench: Bench, tup: Tuple, na: float, tag: str) -> DeckJob:
    corner = _corner(tup.corner)
    tb = _testbench(
        bench,
        bench.ring_fragment,
        f"{EXPERIMENT}-sense",
        _tran_analyses(bench, bench.sense_tstop_s, bench.sense_tstart_s, sense=True),
        {"i_supply_a": TRAN_MEASURE["i_supply_a"]},
        {"na": na, "nt": bench.nt_s},
    )
    point = corners.PvtPoint(
        corner=replace(corner, name=f"{corner.name}-sense-{tag}"), temp_c=tup.temp_c, vdd=tup.vdd
    )
    return DeckJob("sense", tb, point, (SENSE_FILE,), tup, label=tag)


def startup_jobs(bench: Bench, tup: Tuple, na: float) -> list[DeckJob]:
    """The unforced start-up decks of the ring: no ``.ic`` and a supply
    that ramps up (``testbench/ring_startup.sp``), from time zero to
    ``startup_tstop_s``.  ``startup-quiet`` has the sources off, the
    deterministic deck; ``startup-noise`` has them at ``na``, the physical
    case."""
    corner = _corner(tup.corner)
    analyses = [
        f"tran {bench.tstep_s:g} {bench.startup_tstop_s:g} 0 {bench.tmax_s:g}",
        f"wrdata {WAVE_FILE} v(out)",
    ]
    params = {"nt": bench.nt_s, "t_ramp": bench.startup_ramp_s, "t_stop": bench.startup_tstop_s}
    jobs = []
    for kind, amplitude in (("startup-quiet", 0.0), ("startup-noise", na)):
        tb = _testbench(
            bench,
            bench.startup_fragment,
            f"{EXPERIMENT}-{kind}",
            analyses,
            {},
            {"na": amplitude, **params},
        )
        point = corners.PvtPoint(
            corner=replace(corner, name=f"{corner.name}-{kind}"), temp_c=tup.temp_c, vdd=tup.vdd
        )
        jobs.append(DeckJob(kind, tb, point, (WAVE_FILE,), tup))
    return jobs


def transient_jobs(bench: Bench, tup: Tuple, na: float) -> list[DeckJob]:
    """The noise-off control and ``trials`` noise-on runs of the ring."""
    corner = _corner(tup.corner)
    analyses = _tran_analyses(bench, tup.tstop_s, bench.startup_s, sense=False)
    control = DeckJob(
        "control",
        _testbench(
            bench,
            bench.ring_fragment,
            f"{EXPERIMENT}-control",
            analyses,
            TRAN_MEASURE,
            {"na": 0.0, "nt": bench.nt_s},
        ),
        corners.PvtPoint(
            corner=replace(corner, name=f"{corner.name}-control"), temp_c=tup.temp_c, vdd=tup.vdd
        ),
        (WAVE_FILE,),
        tup,
    )
    trial_tb = _testbench(
        bench,
        bench.ring_fragment,
        f"{EXPERIMENT}-trial",
        analyses,
        TRAN_MEASURE,
        {"na": na, "nt": bench.nt_s},
    )
    trials = [
        DeckJob(
            "trial",
            trial_tb,
            corners.PvtPoint(corner=corner, temp_c=tup.temp_c, vdd=tup.vdd, sample_seed=i),
            (WAVE_FILE,),
            tup,
            label=f"trial {i}",
        )
        for i in range(1, bench.trials + 1)
    ]
    return [control, *trials]


# --------------------------------------------------------------------------
# running a list of decks
# --------------------------------------------------------------------------


@dataclass
class DeckOutcome:
    job: DeckJob
    result: runner.PointResult
    #: The deck's declared outputs as files on disk, name -> path: for a
    #: ``klt`` run the file ``klt`` collected under the run's ``klt``
    #: directory, for a local run the file in the deck's own directory.
    #: Nothing is copied.  A name without a file on disk is absent here and
    #: named on ``result`` as a missing output.
    files: dict[str, Path] = field(default_factory=dict)


def _collect(job: DeckJob, result: runner.PointResult, paths: dict) -> DeckOutcome:
    """``job``'s declared outputs among ``paths`` (name -> where the file was
    collected).  A requested name whose path is not a file on disk is a
    missing output, whatever else the result says."""
    files = {}
    missing = []
    for name in job.outputs:
        path = paths.get(name)
        if path is not None and path.is_file():
            files[name] = path
        else:
            missing.append(name)
    if missing:
        result.status = "error"
        result.message = "; ".join(
            filter(None, [result.message, "missing output(s): " + ", ".join(missing)])
        )
    return DeckOutcome(job, result, files)


def _delivered(outcome: klt_request.UnitOutcome | None, names) -> dict[str, Path]:
    """Where ``klt sim`` collected a unit's declared ``names``: each name the
    report lists as an output and the worker did not report missing.  A unit
    the report does not have delivered nothing; whether the file is on disk
    is :func:`_collect`'s to check."""
    if outcome is None:
        return {}
    return {
        name: path
        for name, path in outcome.outputs.items()
        if name in names and name not in outcome.missing_outputs
    }


def job_seed(job) -> int | None:
    """The seed a deck job carries: ``job.seed`` where the bench's job
    defines one (the sampler-aperture bench's mismatch mode), else ``None``."""
    return getattr(job, "seed", None)


def run_local(
    jobs, pdk, workdir, *, hook, timeout_s, run_point=runner.run_point, freeze_fragment=False
):
    """One ``ngspice -b`` per deck, each in its own directory."""
    staging = {"freeze_fragment": True} if freeze_fragment else {}
    out = []
    for job in jobs:
        directory = Path(workdir) / job.point.corner_id
        result = run_point(
            job.tb,
            pdk,
            job.point,
            directory,
            timeout_s=timeout_s,
            num_threads=1,
            extra_subckts=hook,
            seed=job_seed(job),
            **staging,
        )
        out.append(_collect(job, result, {name: directory / name for name in job.outputs}))
    return out


def _stage_klt(
    jobs,
    pdk,
    workdir,
    *,
    hook,
    timeout_s,
    routing,
    max_workers=None,
    max_units_per_job=None,
    max_concurrent_jobs=None,
    job_timeout_s=None,
    capacity_wait_s=None,
):
    """Stage every deck of one ``klt sim`` request and compose it: the same
    decks in the same order for the same jobs, so a request composed again
    for a resumed run is the one submitted before, byte for byte.
    ``capacity_wait_s`` is how long a batch launch waits out a capacity
    refusal (``klt_request``'s default when ``None``)."""
    workdir = Path(workdir)
    wait = (
        klt_request.DEFAULT_CAPACITY_WAIT_S
        if capacity_wait_s is None or routing.backend != klt_request.BATCH
        else capacity_wait_s
    )
    staged = [
        runner.stage_point(
            job.tb, pdk, job.point, workdir, portable=True, extra_subckts=hook,
            seed=job_seed(job),
        )
        for job in jobs
    ]
    units = [
        klt_request.DeckUnit(job.point.corner_id, Path(deck.deck_path.name), job.outputs)
        for job, deck in zip(jobs, staged)
    ]
    request = klt_request.build_request(
        units,
        pdk=pdk,
        timeout_s=timeout_s,
        capacity_wait_s=wait,
        max_units_per_job=max_units_per_job,
        max_concurrent_jobs=max_concurrent_jobs,
        job_timeout_s=job_timeout_s,
    )
    request["backend"] = routing.backend
    if max_workers is not None:
        request["options"]["max_workers"] = max_workers
    return staged, units, request


def _grade_klt(jobs, staged, units, entries, outdir, dispatch, *, timeout_s):
    """Every unit of one ``klt sim`` report graded from the collected
    streams, the same whether the report was just submitted or read back."""
    out = []
    for job, deck, unit in zip(jobs, staged, units):
        outcome = klt_request.read_unit(entries, outdir, unit.id)
        if outcome is None:
            result = runner.PointResult(
                point=job.point,
                status="error",
                **deck.refs,
                message=f"klt sim report has no unit for {unit.id}",
            )
        elif outcome.deck_sha256 and outcome.deck_sha256 != deck.deck_sha256:
            deck.log_path.write_text(outcome.output)
            result = runner.PointResult(
                point=job.point,
                status="error",
                **deck.refs,
                message=f"klt sim ran a different deck for {unit.id}: report deck_sha256 "
                f"{outcome.deck_sha256}, retained deck {deck.deck_sha256}",
            )
        elif outcome.timed_out or outcome.exit_code is None:
            deck.log_path.write_text(outcome.output)
            result = runner.PointResult(
                point=job.point,
                status="error",
                seconds=outcome.seconds,
                **deck.refs,
                message=(
                    f"ngspice timed out after {timeout_s}s"
                    if outcome.timed_out
                    else f"klt sim did not run {unit.id}: "
                    f"{outcome.message or 'engine never launched'}"
                ),
            )
        else:
            result = runner.result_from_output(
                deck, outcome.output, outcome.exit_code, outcome.seconds
            )
        result.dispatch = dict(dispatch)
        out.append(_collect(job, result, _delivered(outcome, job.outputs)))
    return out


def run_klt(
    jobs,
    pdk,
    workdir,
    *,
    hook,
    timeout_s,
    routing,
    submitter=None,
    max_workers=None,
    max_units_per_job=None,
    max_concurrent_jobs=None,
    job_timeout_s=None,
    capacity_wait_s=None,
):
    """Every deck as one ``klt sim`` deck-list request; each unit is graded
    from the captured streams and its declared outputs are read where
    ``klt`` collected them, not copied.  A job cap splits the list into
    fleet jobs that ``klt sim`` merges back into the one report read here.
    ``capacity_wait_s`` is how long a batch launch waits out a capacity
    refusal (``klt_request``'s default when ``None``).  A fleet report with
    decks of a lost job raises ``klt_request.KltInterrupted``: the phase is
    unfinished, and nothing may be submitted on part of it."""
    workdir = Path(workdir)
    wait = (
        klt_request.DEFAULT_CAPACITY_WAIT_S
        if capacity_wait_s is None or routing.backend != klt_request.BATCH
        else capacity_wait_s
    )
    staged, units, request = _stage_klt(
        jobs, pdk, workdir, hook=hook, timeout_s=timeout_s, routing=routing,
        max_workers=max_workers, max_units_per_job=max_units_per_job,
        max_concurrent_jobs=max_concurrent_jobs, job_timeout_s=job_timeout_s,
        capacity_wait_s=capacity_wait_s,
    )
    request_path = workdir / klt_request.REQUEST_FILENAME
    request_path.write_text(klt_request.request_text(request))
    outdir = workdir / klt_request.ARTIFACTS_DIRNAME
    submit = klt_request.submit if submitter is None else submitter
    local_pdk = (
        {"pdk_root": pdk.path.parent} if routing.backend == klt_request.LOCAL_PARALLEL else {}
    )
    report = submit(
        request_path,
        backend=routing.backend,
        outdir=outdir,
        capacity_wait_s=wait,
        **local_pdk,
    )
    dispatch = klt_request.dispatch_record(routing, report, capacity_wait_s=wait)
    entries = klt_request.units_by_id(report)
    if routing.backend == klt_request.BATCH:
        klt_request.check_coverage(report, entries)
        lost = klt_request.lost_units(report, entries)
        if lost:
            raise klt_request.KltInterrupted(lost, outdir / klt_request.REPORT_FILENAME)
    return (
        _grade_klt(jobs, staged, units, entries, outdir, dispatch, timeout_s=timeout_s),
        dispatch,
    )


def _retained_capacity_wait(request_path: Path):
    """The capacity wait of the request an earlier submission retained, or
    ``None`` when there is no readable one."""
    try:
        return json.loads(request_path.read_text())["batch"]["capacity_wait_s"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def replay_klt(
    jobs,
    pdk,
    workdir,
    *,
    hook,
    timeout_s,
    routing,
    max_workers=None,
    max_units_per_job=None,
    max_concurrent_jobs=None,
    job_timeout_s=None,
):
    """The report an earlier submission of this phase left in ``workdir``,
    graded exactly as :func:`run_klt` grades a fresh one -- or ``None`` when
    there is none to replay (then the phase is run).

    The decks are first staged and the request composed in a directory of
    their own.  The retained request must equal it byte for byte, and every
    retained deck and stimulus its counterpart, whether or not the report is
    complete: another campaign's phase is refused before anything in
    ``workdir`` is written, cleared or submitted.  Every file the grading
    reads must then have the SHA-256 the report states
    (``klt_request.replay_fault``), and every deck a ``klt sim --resume``
    reused must be traced to the fleet job that ran it
    (``klt_request.unaccounted_units``).

    A fleet phase is also refused when ``klt`` recorded a job that no report
    names (``klt_request.check_recorded_jobs``) or a report's shards do not
    cover its results (``klt_request.check_coverage``).  A report with decks
    of a lost job is incomplete although it names every deck, so it is not
    replayed (``klt_request.lost_units``).

    The one value taken from the retained request is its capacity wait: it
    only says how long that submission waited for the fleet, so a campaign
    may be resumed with a longer one, and the dispatch record keeps the
    wait the replayed submission really had."""
    workdir = Path(workdir)
    request_path = workdir / klt_request.REQUEST_FILENAME
    stage = functools.partial(
        _stage_klt, jobs, pdk, hook=hook, timeout_s=timeout_s, routing=routing,
        max_workers=max_workers, max_units_per_job=max_units_per_job,
        max_concurrent_jobs=max_concurrent_jobs,
        job_timeout_s=job_timeout_s,
        capacity_wait_s=_retained_capacity_wait(request_path),
    )
    with tempfile.TemporaryDirectory(prefix="klt-replay-") as scratch:
        staged, _, request = stage(Path(scratch))
        if (
            request_path.is_file()
            and request_path.read_text() != klt_request.request_text(request)
        ):
            raise klt_request.KltReplayError(
                f"{request_path}: the retained request is not this phase's (the decks, "
                "timeout or job caps differ); resuming would mix another campaign's "
                "round into this one"
            )
        for path in sorted(Path(scratch).rglob("*")):
            retained = workdir / path.relative_to(scratch)
            if (
                path.is_file()
                and retained.is_file()
                and retained.read_bytes() != path.read_bytes()
            ):
                raise klt_request.KltReplayError(
                    f"{retained}: the retained file is not this phase's (the design, the "
                    "PDK or the bench differs); resuming would mix another campaign's "
                    "round into this one"
                )
    batch = routing.backend == klt_request.BATCH
    if batch:
        klt_request.check_recorded_jobs(request_path)
    report = klt_request.retained_report(request_path, [job.point.corner_id for job in jobs])
    if report is None:
        return None
    entries = klt_request.units_by_id(report)
    priors = list(klt_request.prior_reports(request_path).values()) if batch else []
    if batch:
        klt_request.check_coverage(report, entries)
        for prior in priors:
            klt_request.check_coverage(prior)
        if klt_request.lost_units(report, entries):
            return None
    outdir = workdir / klt_request.ARTIFACTS_DIRNAME
    for job, deck in zip(jobs, staged):
        fault = klt_request.replay_fault(
            entries, outdir, job.point.corner_id, deck_sha256=deck.deck_sha256, deck_dir=workdir,
            include=f"{testbench_mod.FROZEN_DIRNAME}/{job.tb.netlist.name}",
        )
        if fault:
            raise klt_request.KltReplayError(
                f"{outdir}: cannot replay {job.point.corner_id}: {fault}"
            )
    if batch:
        unknown = klt_request.unaccounted_units(report, priors, units=entries)
        if unknown:
            raise klt_request.KltReplayError(
                f"{outdir}: {len(unknown)} deck(s) reused from an earlier submission are in no "
                f"retained report of the job that ran them ({', '.join(unknown[:3])}"
                f"{', ...' if len(unknown) > 3 else ''}); keep that submission's report as "
                f"klt-report-prior-<n>.json beside {request_path.name}"
            )
    staged, units, _ = stage(workdir)
    dispatch = klt_request.dispatch_record(
        routing, report, capacity_wait_s=request["batch"]["capacity_wait_s"]
    )
    dispatch["replayed"] = True
    return (
        _grade_klt(jobs, staged, units, entries, outdir, dispatch, timeout_s=timeout_s),
        dispatch,
    )


def replay_decks(
    jobs,
    pdk,
    workdir,
    *,
    backend=None,
    hook,
    timeout_s,
    max_workers=None,
    max_units_per_job=None,
    max_concurrent_jobs=None,
    job_timeout_s=None,
):
    """:func:`replay_klt` under the routing :func:`run_decks` would give the
    same decks: ``None`` for a phase that would run locally or that left no
    complete report.  A phase that would run locally but left a ``klt``
    request is another campaign's."""
    routing = klt_request.route(len(jobs), backend)
    if routing.backend not in (klt_request.BATCH, klt_request.LOCAL_PARALLEL):
        request_path = Path(workdir) / "klt" / klt_request.REQUEST_FILENAME
        if request_path.is_file():
            raise klt_request.KltReplayError(
                f"{request_path}: this run would simulate the phase locally, but it was "
                "submitted through klt; resume with the backend of the earlier run"
            )
        return None
    return replay_klt(
        jobs,
        pdk,
        Path(workdir) / "klt",
        hook=hook,
        timeout_s=timeout_s,
        routing=routing,
        max_workers=max_workers,
        max_units_per_job=(
            max_units_per_job if routing.backend == klt_request.BATCH else None
        ),
        max_concurrent_jobs=(
            max_concurrent_jobs if routing.backend == klt_request.BATCH else None
        ),
        job_timeout_s=job_timeout_s if routing.backend == klt_request.BATCH else None,
    )


def run_decks(
    jobs,
    pdk,
    workdir,
    *,
    hook,
    timeout_s,
    backend=None,
    run_point=runner.run_point,
    submitter=None,
    which=shutil.which,
    freeze_fragment=False,
    max_workers=None,
    capacity_wait_s=None,
    max_units_per_job=None,
    max_concurrent_jobs=None,
    job_timeout_s=None,
):
    """Route and run one phase: a single deck stays on this host, two or more
    go to the fleet as one request unless ``backend`` says otherwise.  A job
    cap (``max_units_per_job``) lets ``klt sim`` split a fleet phase into
    jobs that each fit the fleet's whole-job ceiling."""
    routing = (
        klt_request.Routing(backend, "flag", backend)
        if backend == klt_request.LOCAL_PARALLEL
        else klt_request.route(len(jobs), backend)
    )
    if routing.backend in (klt_request.BATCH, klt_request.LOCAL_PARALLEL):
        if which(klt_request.KLT) is None:
            raise klt_request.KltMissing(
                klt_request.KLT, f"the {routing.backend} backend requires klt"
            )
        return run_klt(
            jobs,
            pdk,
            Path(workdir) / "klt",
            hook=hook,
            timeout_s=timeout_s,
            routing=routing,
            submitter=submitter,
            max_workers=max_workers,
            capacity_wait_s=capacity_wait_s,
            max_units_per_job=max_units_per_job if routing.backend == klt_request.BATCH else None,
            max_concurrent_jobs=(
                max_concurrent_jobs if routing.backend == klt_request.BATCH else None
            ),
            job_timeout_s=job_timeout_s if routing.backend == klt_request.BATCH else None,
        )
    return (
        run_local(
            jobs, pdk, workdir, hook=hook, timeout_s=timeout_s,
            run_point=run_point, freeze_fragment=freeze_fragment,
        ),
        klt_request.dispatch_record(routing),
    )


# --------------------------------------------------------------------------
# calibration and trials
# --------------------------------------------------------------------------


def _interp_loglog(x, xs, ys) -> list[float]:
    """``ys`` at ``xs`` interpolated (linear in log-log) onto ``x``."""
    if len(xs) != len(ys) or len(xs) < 2:
        raise jitter.TraceError("need at least two points to interpolate")
    if not x:
        raise jitter.TraceError("the target grid of the interpolation is empty")
    if any(b <= a for a, b in zip(xs, xs[1:])) or min(ys) <= 0 or min(xs) <= 0:
        raise jitter.TraceError(
            "interpolation needs increasing positive abscissae and positive values"
        )
    if x[0] < xs[0] * (1 - 1e-6) or x[-1] > xs[-1] * (1 + 1e-6):
        raise jitter.TraceError("the target grid leaves the source sweep")
    out, j = [], 0
    for value in x:
        while j + 2 < len(xs) and xs[j + 1] < value:
            j += 1
        t = (math.log(value) - math.log(xs[j])) / (math.log(xs[j + 1]) - math.log(xs[j]))
        out.append(math.exp(math.log(ys[j]) + t * (math.log(ys[j + 1]) - math.log(ys[j]))))
    return out


def calibrate(bench: Bench, outcomes: list[DeckOutcome]) -> dict:
    """The target density and the ``trnoise`` amplitude for one tuple, from
    its ``.noise`` and ``.ac`` decks."""
    by = {(o.job.label, o.job.kind): o for o in outcomes}
    states = {}
    for state in STATES:
        noise, ac = by[(state, "calibration-noise")], by[(state, "calibration-ac")]
        for o in (noise, ac):
            if o.result.status != "ok":
                raise jitter.TraceError(f"{o.job.point.corner_id} is not ok: {o.result.message}")
        n_rows, a_rows = (
            read_wrdata_pairs(noise.files[NOISE_FILE]),
            read_wrdata_complex(ac.files[AC_FILE]),
        )
        if not n_rows:
            raise jitter.TraceError(f"{noise.job.point.corner_id}: the noise export is empty")
        f = [r[0] for r in n_rows]
        # ngspice-47 prints the spectrum as an amplitude density (V/sqrt(Hz)).
        sv = [r[1] ** 2 for r in n_rows]
        # The .ac and .noise sweeps of the same `dec` line differ by a small
        # fraction of a point in frequency; interpolate the impedance onto the
        # noise grid (log-log; the grids agree to better than 0.1 %).
        z2 = _interp_loglog(f, [r[0] for r in a_rows], [r[1] ** 2 + r[2] ** 2 for r in a_rows])
        band = [i for i, x in enumerate(f) if bench.f1_hz <= x <= bench.f2_hz]
        if len(band) < 4:
            raise jitter.TraceError("fewer than four sweep points fall in the calibration band")
        density = jitter.equivalent_density(
            [sv[i] for i in band], [z2[i] for i in band], [f[i] for i in band]
        )
        spots = {}
        for target in (bench.sweep_f1_hz, 1e7, bench.f1_hz, 1e9, 1e10, bench.f2_hz):
            i = min(range(len(f)), key=lambda k: abs(f[k] - target))
            spots[f"{f[i]:.3e}"] = sv[i] / z2[i] if z2[i] > 0 else float("nan")
        in_band = [v for key, v in spots.items() if bench.f1_hz <= float(key) <= bench.f2_hz]
        flat = max(in_band) / min(in_band) if in_band and min(in_band) > 0 else float("inf")
        states[state] = {
            "noise_band_integral_v2": jitter.band_integral(
                [f[i] for i in band], [sv[i] for i in band]
            ),
            "impedance_band_integral_ohm2_hz": jitter.band_integral(
                [f[i] for i in band], [z2[i] for i in band]
            ),
            "ngspice_onoise_total_v": noise.result.measurements.get("noise_total_v"),
            "equivalent_density_a2_hz": density,
            "density_by_frequency_a2_hz": spots,
            "band_flatness_ratio": flat,
        }
    target = math.fsum(s["equivalent_density_a2_hz"] for s in states.values()) / len(states)
    if target <= 0.0:
        raise jitter.TraceError("the .noise decks give no positive noise density to inject")
    return {
        "band_hz": [bench.f1_hz, bench.f2_hz],
        "states": states,
        "target_density_a2_hz": target,
        "amplitude_a": jitter.amplitude_for_density(target, bench.nt_s),
    }


def delivered(bench: Bench, outcome: DeckOutcome) -> dict:
    """The one-sided density each node's source actually delivered."""
    if outcome.result.status != "ok":
        raise jitter.TraceError(
            f"{outcome.job.point.corner_id} is not ok: {outcome.result.message}"
        )
    rows = read_wrdata_real(outcome.files[SENSE_FILE], bench.nodes)
    time_s = [r[0] for r in rows]
    densities = [
        jitter.delivered_density(time_s, [r[i + 1] for r in rows], bench.nt_s)
        for i in range(bench.nodes)
    ]
    ordered = sorted(densities)
    mid = len(ordered) // 2
    median = ordered[mid] if len(ordered) % 2 else 0.5 * (ordered[mid - 1] + ordered[mid])
    return {"by_node_a2_hz": densities, "median_a2_hz": median}


def trial_stats(edges, vdd: float, supply_a: float, temp_c: float, ks=KS) -> dict:
    """``sigma_1``, ``kappa**2``, power, ``E_cycle`` and ``a`` of one run."""
    stats = entropy_mod.jitter_variance(edges, ks)
    period, sigma1 = stats.mean_period_s, stats.sigma_1_fit_s
    power = vdd * supply_a
    kappa2 = jitter.random_walk_rate(sigma1, period)
    return {
        "period_s": period,
        "n_periods": stats.n_edges - 1,
        "sigma_1_s": sigma1,
        "sigma_period_s": stats.sigma_period_s,
        "sigma_k_s": {str(k): v for k, v in stats.sigma_k_s.items()},
        "linearity_residual": stats.linearity_residual,
        "power_w": power,
        "kappa2_s": kappa2,
        "e_cycle_j": jitter.ring_energy(power, period),
        "a": jitter.jitter_energy_constant(kappa2, power, temp_c + 273.15),
    }


def edges_digest(edges) -> str:
    """Digest of a run's edge times (replay detection across trials)."""
    return hashlib.sha256("\n".join(f"{t:.6e}" for t in edges).encode()).hexdigest()


def startup_summary(
    time_s,
    voltage_v,
    vdd: float,
    ramp_s: float,
    *,
    min_edges: int = 8,
    high_fraction: float = 0.9,
    low_fraction: float = 0.1,
) -> dict:
    """Whether a ring started with no forced initial condition, from the
    output waveform of a deck whose supply ramped up over ``ramp_s``.

    A rising crossing of ``vdd/2`` after the ramp is an edge (the nodes follow
    the mid-supply level up with the ramp, so a crossing during it is not
    one).  The ring started when it holds ``min_edges`` edges and its output
    after the ramp reaches both rails; chatter around one level is not a
    start.  ``period_s`` is the mean spacing of the trailing half of the
    edges, ``None`` with fewer than four.
    """
    if not (math.isfinite(vdd) and vdd > 0 and math.isfinite(ramp_s) and ramp_s >= 0):
        raise ValueError("startup_summary needs a positive vdd and a non-negative ramp_s")
    time_s = [float(t) for t in time_s]
    voltage_v = [float(v) for v in voltage_v]
    if len(time_s) != len(voltage_v):
        raise jitter.TraceError("time and voltage differ in length")
    edges = [
        t for t in entropy_mod.crossing_times(time_s, voltage_v, vdd / 2) if t >= ramp_s
    ]
    after = [v for t, v in zip(time_s, voltage_v) if t >= ramp_s]
    if len(after) < 2:
        raise jitter.TraceError("truncated start-up waveform: need two samples at or after the ramp")
    high = max(after) / vdd
    low = min(after) / vdd
    rail_to_rail = high >= high_fraction and low <= low_fraction
    half = len(edges) // 2
    period = (edges[-1] - edges[half]) / (len(edges) - 1 - half) if len(edges) >= 4 else None
    return {
        "started": len(edges) >= min_edges and rail_to_rail,
        "rail_to_rail": rail_to_rail,
        "n_edges": len(edges),
        "first_edge_s": edges[0] if edges else None,
        "period_s": period,
        "high_fraction": high,
        "low_fraction": low,
    }


def startup_result(bench: Bench, outcome: DeckOutcome) -> dict:
    """One unforced start-up deck as the record states it: the summary of
    its waveform, or why it could not give one."""
    summary = {
        "started": False,
        "rail_to_rail": False,
        "n_edges": 0,
        "first_edge_s": None,
        "period_s": None,
        "high_fraction": 0.0,
        "low_fraction": 0.0,
        "deck_sha256": _deck_sha(outcome),
        "error": None,
    }
    if outcome.result.status != "ok":
        summary["error"] = outcome.result.message or "no start-up result"
        return summary
    try:
        rows = read_wrdata_pairs(outcome.files[WAVE_FILE])
        # Allow for wrdata rounding the last timestamp to text.
        stop = bench.startup_tstop_s
        last = rows[-1][0] if rows else 0.0
        if last < stop and not math.isclose(last, stop, rel_tol=1e-8):
            raise jitter.TraceError(
                f"truncated start-up waveform: ends at {last:g} s, expected {stop:g} s"
            )
        result = startup_summary(
            [r[0] for r in rows], [r[1] for r in rows], outcome.job.tup.vdd, bench.startup_ramp_s
        )
    except ValueError as exc:
        summary["error"] = str(exc)
    else:
        summary.update(result)
    return summary


def _started_text(s: dict) -> str:
    if s["error"]:
        return f"the deck failed ({s['error']})"
    if s["started"]:
        return (
            f"the ring started, its first rising edge {s['first_edge_s'] * 1e9:.1f} ns after "
            f"time zero, {s['n_edges']} edges, period {_ps(s['period_s'])}, swing high "
            f"{s['high_fraction']:.3f} / low {s['low_fraction']:.3f} of VDD"
        )
    return (
        f"the ring did not start: {s['n_edges']} edge{'' if s['n_edges'] == 1 else 's'} of VDD/2 "
        f"after the ramp, output within {s['low_fraction']:.3f} to {s['high_fraction']:.3f} of VDD"
    )


def startup_check(startup: dict) -> dict:
    """Grade the unforced start-up: the ring must start with no forced
    initial condition when it carries the bench's noise equivalent, and both
    decks must have run.  A noise-free ring that ran and did not start is a
    finding, not a failure."""
    noise, quiet = startup["startup-noise"], startup["startup-quiet"]
    passed = noise["started"] and not quiet["error"]
    if noise["error"] or quiet["error"]:
        why = " -- a start-up deck gave no result"
    else:
        why = "" if passed else " -- it needs a forced initial condition"
    return {
        "name": "starts_unforced_with_noise",
        "pass": passed,
        "detail": f"no .ic, supply ramp: with the calibrated noise {_started_text(noise)}; "
        f"noise-free {_started_text(quiet)}{why}",
    }


def trial_tstop(bench: Bench, tup: Tuple, startup: dict) -> float:
    """How long the trial decks run: ``startup_s`` plus ``startup_periods``
    times the period the unforced ring runs at, rounded up to 1 ns.  The
    noise deck's period is preferred; the tuple's own ``tstop_s`` stands when
    neither unforced deck gives one."""
    period = next(
        (s["period_s"] for s in (startup["startup-noise"], startup["startup-quiet"]) if s["period_s"]),
        None,
    )
    if period is None:
        return tup.tstop_s
    return math.ceil((bench.startup_s + bench.startup_periods * period) / 1e-9) * 1e-9


def _ring_run(outcome: DeckOutcome, tup: Tuple) -> tuple[dict, list[float]]:
    if outcome.result.status != "ok":
        raise jitter.TraceError(
            f"{outcome.job.point.corner_id} is not ok: {outcome.result.message}"
        )
    rows = read_wrdata_pairs(outcome.files[WAVE_FILE])
    edges = entropy_mod.crossing_times([r[0] for r in rows], [r[1] for r in rows], tup.vdd / 2)
    m = outcome.result.measurements
    st = trial_stats(edges, tup.vdd, m["i_supply_a"], tup.temp_c)
    st["high_fraction"], st["low_fraction"] = m["vout_max_v"] / tup.vdd, m["vout_min_v"] / tup.vdd
    return st, edges


def _deck_sha(outcome: DeckOutcome) -> str:
    path = outcome.result.deck_path
    return (
        hashlib.sha256(Path(path).read_bytes()).hexdigest() if path and Path(path).is_file() else ""
    )


def analyse_tuple(
    bench: Bench,
    tup: Tuple,
    calibration: dict,
    before: dict,
    control: DeckOutcome,
    trials: list[DeckOutcome],
    after: DeckOutcome,
    startup: dict | None = None,
) -> dict:
    """Everything the record states for one tuple, with its checks.
    ``startup`` is the unforced start-up decks' results (``startup_result``
    by deck kind); without them no start-up is stated or graded."""
    c_stats, _ = _ring_run(control, tup)
    runs = []
    for outcome in trials:
        st, edges = _ring_run(outcome, tup)
        runs.append(
            {
                "run": outcome.job.point.sample_seed,
                "corner_id": outcome.job.point.corner_id,
                "deck_sha256": _deck_sha(outcome),
                "edges": edges,
                "edges_sha256": edges_digest(edges),
                "seconds": outcome.result.seconds,
                "stats": st,
            }
        )
    sigmas = [r["stats"]["sigma_1_s"] for r in runs]
    a_interval = jitter.mean_interval([r["stats"]["a"] for r in runs])
    if len(runs) < 2:  # one trial has a mean and no interval
        a_interval.update(sd=None, se=None, t=None, lo=None, hi=None)
    pooled_sigma1_sq = math.fsum(s * s for s in sigmas) / len(sigmas)
    pooled = {
        k: math.fsum(r["stats"]["sigma_k_s"][k] ** 2 for r in runs) / len(runs)
        for k in map(str, KS)
    }
    if pooled_sigma1_sq <= 0.0 or min(pooled.values()) <= 0.0:
        raise jitter.TraceError(
            f"the noise-on trials at {tup.name} are exactly periodic: no jitter to measure"
        )
    residual = max(abs(pooled[str(k)] - k * pooled_sigma1_sq) / (k * pooled_sigma1_sq) for k in KS)
    xs = [math.log(k) for k in KS]
    ys = [math.log(pooled[str(k)]) for k in KS]
    xbar, ybar = math.fsum(xs) / len(xs), math.fsum(ys) / len(ys)
    exponent = math.fsum((x - xbar) * (y - ybar) for x, y in zip(xs, ys)) / math.fsum(
        (x - xbar) ** 2 for x in xs
    )
    period = math.fsum(r["stats"]["period_s"] for r in runs) / len(runs)
    power = math.fsum(r["stats"]["power_w"] for r in runs) / len(runs)
    energy = jitter.ring_energy(power, period)
    target = calibration["target_density_a2_hz"]
    ratios = [jitter.density_ratio(d, target) for d in after["by_node_a2_hz"]]
    worst = max(abs(r - 1.0) for r in ratios)
    before_ratio = jitter.density_ratio(before["median_a2_hz"], target)
    c = bench.checks
    checks = [
        {
            "name": "oscillates_rail_to_rail",
            "pass": (
                c_stats["high_fraction"] >= c["min_high_fraction"]
                and c_stats["low_fraction"] <= c["max_low_fraction"]
                and c_stats["n_periods"] >= c["min_periods"]
                and all(
                    r["stats"]["high_fraction"] >= c["min_high_fraction"]
                    and r["stats"]["low_fraction"] <= c["max_low_fraction"]
                    and r["stats"]["n_periods"] >= c["min_periods"]
                    for r in runs
                )
            ),
            "detail": (
                f"control high {c_stats['high_fraction']:.3f} / low {c_stats['low_fraction']:.3f} of VDD, "
                f"{c_stats['n_periods']} periods; trials high "
                f"{min(r['stats']['high_fraction'] for r in runs):.3f} / low "
                f"{max(r['stats']['low_fraction'] for r in runs):.3f}, at least "
                f"{min(r['stats']['n_periods'] for r in runs)} periods"
            ),
        },
        jitter.noise_off_control(c_stats["sigma_1_s"], sigmas, c["control_max_fraction"]),
        {
            "name": "trials_distinct",
            "pass": len({r["edges_sha256"] for r in runs}) == len(runs),
            "detail": f"{len({r['edges_sha256'] for r in runs})} distinct edge-time digests in {len(runs)} trials",
        },
        {
            "name": "trial_count",
            "pass": len(runs) >= 8,
            "detail": f"{len(runs)} noise-on trials (the spec asks for at least 8)",
        },
        {
            "name": "white_jitter_accumulation",
            "pass": residual <= c["max_linearity_residual"],
            "detail": f"pooled sigma_k^2 = k sigma_1^2 residual {residual:.3f} "
            f"(<= {c['max_linearity_residual']:g}); accumulation exponent {exponent:.2f}",
        },
        {
            "name": "calibration_reproduces_noise_band",
            "pass": worst <= c["calibration_tolerance"],
            "detail": (
                f"delivered/target per node {', '.join(f'{r:.3f}' for r in ratios)}; worst "
                f"|ratio - 1| {worst:.3f} (<= {c['calibration_tolerance']:g}); before the "
                f"amplitude correction the ratio was {before_ratio:.3f}"
            ),
        },
    ]
    for state in STATES:
        flat = calibration["states"][state]["band_flatness_ratio"]
        checks.append(
            {
                "name": f"{state}_band_is_white",
                "pass": flat <= c["white_band_max_ratio"],
                "detail": f"equivalent density max/min over the band {flat:.3f} "
                f"(<= {c['white_band_max_ratio']:g})",
            }
        )
    if startup is not None:
        checks.append(startup_check(startup))
    first = first_record(bench)
    ref = first["tuples"].get(tup.name) if first else None
    if ref is not None:
        limit = first["noise_off_max_multiple"] * ref["noise_off_sigma_1_s"]
        checks.append(
            {
                "name": "noise_off_at_first_record_level",
                "pass": c_stats["sigma_1_s"] <= limit,
                "detail": f"noise-off sigma_1 {_sci(c_stats['sigma_1_s'], 3)} s <= {_sci(limit, 3)} s "
                f"({first['noise_off_max_multiple']:g} x the first record's "
                f"{_sci(ref['noise_off_sigma_1_s'], 3)} s at this tuple, {first['record']})",
            }
        )
        if bench.candidate is not None and bench.candidate.control is not None:
            tolerance = first["reproduction_tolerance"]
            e_deviation = energy / ref["e_cycle_j"] - 1.0
            t_deviation = period / ref["period_s"] - 1.0
            checks.append(
                {
                    "name": "control_reproduces_first_record",
                    "pass": max(abs(e_deviation), abs(t_deviation)) <= tolerance,
                    "detail": f"`E_cycle` {_fj(energy)} against the recorded "
                    f"{_fj(ref['e_cycle_j'])} ({e_deviation:+.3%}), period {_ps(period)} against "
                    f"the recorded {_ps(ref['period_s'])} ({t_deviation:+.3%}); both within "
                    f"{tolerance:.1%} of {first['record']}",
                }
            )
            lo, hi = ref["a_interval"]
            checks.append(
                {
                    "name": "control_a_within_recorded_interval",
                    "pass": lo <= a_interval["mean"] <= hi,
                    "detail": f"`a` {a_interval['mean']:.2f} against the recorded 95 % interval "
                    f"[{lo:.2f}, {hi:.2f}] of {first['record']}",
                }
            )
    return {
        "tuple": tup.name,
        "corner": tup.corner,
        "temp_c": tup.temp_c,
        "vdd": tup.vdd,
        "trial_tstop_s": tup.tstop_s,
        "startup": startup,
        "calibration": calibration,
        "delivered_before_correction": before,
        "delivered": after,
        "calibration_ratios": ratios,
        "control": {
            "stats": c_stats,
            "deck_sha256": _deck_sha(control),
            "seconds": control.result.seconds,
        },
        "runs": runs,
        "a": a_interval,
        "pooled": {
            "sigma_1_s": math.sqrt(pooled_sigma1_sq),
            "sigma_k_sq_s2": pooled,
            "linearity_residual": residual,
            "accumulation_exponent": exponent,
            "period_s": period,
            "power_w": power,
            "e_cycle_j": energy,
            "kappa2_s": jitter.random_walk_rate(math.sqrt(pooled_sigma1_sq), period),
        },
        "planning": jitter.planning_window(a_interval["mean"], energy, tup.temp_c + 273.15, power),
        "first_record": {"record": first["record"], **ref} if (first and ref) else None,
        "checks": checks,
    }


# --------------------------------------------------------------------------
# one tuple's chain, phase by phase
# --------------------------------------------------------------------------


def sense_jobs(bench: Bench, tup: Tuple, na0: float) -> list[DeckJob]:
    """The first sense deck and, riding with it, the unforced start-up decks:
    they give the trial transient its length, and they take the ideal
    amplitude, which the correction moves by a few per cent."""
    return [sense_job(bench, tup, na0, "a"), *startup_jobs(bench, tup, na0)]


@dataclass
class TrialPlan:
    """What the sense phase settles for one tuple's trials."""

    tup: Tuple  # the bench's own
    trial_tuple: Tuple  # the same with the trial transient's length
    calibration: dict
    before: dict
    startup: dict
    na: float


def plan_trials(
    bench: Bench, tup: Tuple, calibration: dict, sensed: list[DeckOutcome]
) -> TrialPlan:
    """Correct the source amplitude once from what the first sense deck
    delivered, and set the trial length from the unforced ring's period."""
    startup = {o.job.kind: startup_result(bench, o) for o in sensed[1:]}
    before = delivered(bench, sensed[0])
    ratio = jitter.density_ratio(before["median_a2_hz"], calibration["target_density_a2_hz"])
    if ratio <= 0.0:
        raise jitter.TraceError(
            f"{sensed[0].job.point.corner_id}: the sense trace carries no noise, so the source "
            "amplitude cannot be corrected"
        )
    na = calibration["amplitude_a"] * math.sqrt(min(4.0, max(0.25, 1.0 / ratio)))
    calibration["amplitude_used_a"] = na
    trial_tuple = replace(tup, tstop_s=trial_tstop(bench, tup, startup))
    return TrialPlan(tup, trial_tuple, calibration, before, startup, na)


def trial_phase_jobs(bench: Bench, plan: TrialPlan) -> list[DeckJob]:
    """The control, the trials and the sense deck that checks the corrected
    amplitude."""
    return [
        *transient_jobs(bench, plan.trial_tuple, plan.na),
        sense_job(bench, plan.tup, plan.na, "b"),
    ]


def measure_tuple(bench: Bench, plan: TrialPlan, outcomes: list[DeckOutcome]) -> dict:
    """One tuple's result from its trial phase (:func:`trial_phase_jobs`)."""
    after = delivered(bench, outcomes[-1])
    control = next(o for o in outcomes if o.job.kind == "control")
    trials = [o for o in outcomes if o.job.kind == "trial"]
    result = analyse_tuple(
        bench, plan.trial_tuple, plan.calibration, plan.before, control, trials, after, plan.startup
    )
    result["startup"].update(
        ramp_s=bench.startup_ramp_s,
        window_s=bench.startup_tstop_s,
        startup_skip_s=bench.startup_s,
        periods_target=bench.startup_periods,
        tuple_tstop_s=plan.tup.tstop_s,
    )
    result["_outcomes"] = outcomes
    return result


def failed_tuple(tup: Tuple, phase: str, exc: Exception) -> dict:
    """The result of a tuple the bench could not measure: where its chain
    stopped and why, as a failed check, with no number in place of one."""
    reason = str(exc) or type(exc).__name__
    return {
        "tuple": tup.name,
        "corner": tup.corner,
        "temp_c": tup.temp_c,
        "vdd": tup.vdd,
        "failed": {"phase": phase, "reason": reason},
        "runs": [],
        "checks": [
            {
                "name": "tuple_measured",
                "pass": False,
                "detail": f"not measured, the {phase} phase gave no usable result: {reason}",
            }
        ],
    }


def _not_run(bench: Bench, tup: Tuple, reason: str) -> list[DeckOutcome]:
    """A failed tuple's trials that never ran, as error results, so the
    record's grid still holds every requested point."""
    return [
        DeckOutcome(job, runner.PointResult(point=job.point, status="error", message=reason))
        for job in transient_jobs(bench, tup, 0.0)
    ]


def run_fixed(run: BenchRun, bench: Bench) -> list[dict]:
    """The chain tuple by tuple, three phases each; the first tuple that
    cannot be measured ends the run."""
    results = []
    for tup in bench.tuples:
        calibration = calibrate(
            bench, run.phase("cal-" + tup.name, calibration_jobs(bench, tup))
        )
        sensed = run.phase(
            "sense-a-" + tup.name, sense_jobs(bench, tup, calibration["amplitude_a"])
        )
        plan = plan_trials(bench, tup, calibration, sensed)
        outcomes = run.phase("tran-" + tup.name, trial_phase_jobs(bench, plan))
        results.append(measure_tuple(bench, plan, outcomes))
    return results


def run_full(run: BenchRun, bench: Bench) -> list[dict]:
    """The same chain with each phase covering every tuple in one request.
    A tuple that cannot be measured leaves the later phases and is recorded
    as failed (:func:`failed_tuple`); the others go on.  A phase the fleet
    returned no report for still ends the run (``--resume`` continues it)."""
    failed: dict[str, dict] = {}

    def phase(name: str, jobs: dict[str, list], read: Callable) -> dict:
        """Run ``jobs`` (tuple name -> decks) as one phase and ``read`` each
        tuple's own outcomes, setting the unreadable tuples aside."""
        if not jobs:
            return {}
        outcomes: dict[str, list] = {key: [] for key in jobs}
        for o in run.phase(name, [j for group in jobs.values() for j in group]):
            outcomes[o.job.tup.name].append(o)
        out = {}
        for tup in bench.tuples:
            if tup.name not in jobs:
                continue
            try:
                out[tup.name] = read(tup, outcomes[tup.name])
            except (jitter.TraceError, ValueError) as exc:
                failed[tup.name] = failed_tuple(tup, name, exc)
                failed[tup.name]["_outcomes"] = (
                    outcomes[tup.name]
                    if name == "tran"
                    else _not_run(bench, tup, f"not run: the {name} phase failed")
                )
        return out

    calibrations = phase(
        "cal",
        {t.name: calibration_jobs(bench, t) for t in bench.tuples},
        lambda tup, outcomes: calibrate(bench, outcomes),
    )
    by_name = {t.name: t for t in bench.tuples}
    plans = phase(
        "sense-a",
        {n: sense_jobs(bench, by_name[n], c["amplitude_a"]) for n, c in calibrations.items()},
        lambda tup, outcomes: plan_trials(bench, tup, calibrations[tup.name], outcomes),
    )
    measured = phase(
        "tran",
        {n: trial_phase_jobs(bench, plan) for n, plan in plans.items()},
        lambda tup, outcomes: measure_tuple(bench, plans[tup.name], outcomes),
    )
    return [measured.get(t.name) or failed[t.name] for t in bench.tuples]


def rings_for(a: float, r: dict) -> float:
    """How many rings (unrounded) the 8.0 MHz raw floor needs at constant
    ``a`` with tuple ``r``'s own energy and ring power."""
    if a <= 0.0:
        return math.inf
    p = r["pooled"]
    window = jitter.planning_window(a, p["e_cycle_j"], r["temp_c"] + 273.15, p["power_w"])
    return jitter.RAW_RATE_FLOOR_HZ / window["f_s_max_ring_hz"]


def _rings_interval(r: dict) -> list | None:
    """Tuple ``r``'s ring counts at the upper and the lower end of its
    interval of ``a`` (``None`` for a count without bound), or ``None`` when
    a single trial gave no interval."""
    lo, hi = r["a"]["lo"], r["a"]["hi"]
    if lo is None:
        return None
    return [math.ceil(rings_for(hi, r)), math.ceil(rings_for(lo, r)) if lo > 0 else None]


def _interval_text(a: dict) -> str:
    return "unavailable" if a["lo"] is None else f"[{a['lo']:.2f}, {a['hi']:.2f}]"


def binding_summary(results: list[dict]) -> dict | None:
    """Which measured tuple needs the most rings, and what could displace it:
    the tuples whose own 95 % interval of ``a`` reaches the binding tuple's
    count, and the ones that were not measured.  ``None`` when nothing was."""
    measured = [r for r in results if not r.get("failed")]
    if not measured:
        return None
    needed = {r["tuple"]: rings_for(r["a"]["mean"], r) for r in measured}
    top = max(measured, key=lambda r: needed[r["tuple"]])
    passing = [r for r in measured if all(c["pass"] for c in r["checks"])]
    top_passing = max(passing, key=lambda r: needed[r["tuple"]], default=None)
    return {
        "tuple": top["tuple"],
        "point": [top["corner"], top["temp_c"], top["vdd"]],
        "is_expected": (top["corner"], top["temp_c"], top["vdd"]) == EXPECTED_BINDING,
        "passes_every_check": top in passing,
        "rings_exact": needed[top["tuple"]],
        "rings": math.ceil(needed[top["tuple"]]),
        "rings_interval": _rings_interval(top),
        "expected": next(
            (
                {"tuple": r["tuple"], "rings_exact": needed[r["tuple"]]}
                for r in measured
                if (r["corner"], r["temp_c"], r["vdd"]) == EXPECTED_BINDING
            ),
            None,
        ),
        "within_interval": [
            r["tuple"]
            for r in measured
            if r is not top
            and r["a"]["lo"] is not None
            and rings_for(r["a"]["lo"], r) >= needed[top["tuple"]]
        ],
        "no_interval": [r["tuple"] for r in measured if r["a"]["lo"] is None],
        "binding_among_passing": top_passing["tuple"] if top_passing else None,
        "not_measured": [r["tuple"] for r in results if r.get("failed")],
    }


def fleet_time(run: BenchRun) -> dict | None:
    """The fleet time of a run: every batch phase's jobs as their own reports
    state them, and the total in instance-hours.  The total is ``None`` when
    a job reported no time; the whole result is when no phase was a batch."""
    jobs = []
    by_id = {}
    for dispatch in run.dispatches:
        if dispatch.get("resolved") != klt_request.BATCH:
            continue
        directory = run.workspace / dispatch["phase"] / "klt"
        path = (
            directory / dispatch["prior_report"]
            if dispatch.get("prior_report")
            else directory / klt_request.ARTIFACTS_DIRNAME / klt_request.REPORT_FILENAME
        )
        report = json.loads(path.read_text()) if path.is_file() else None
        times = klt_request.job_times(report) or [
            {"job_id": None, "instance_type": None, "elapsed_seconds": None}
        ]
        for job in times:
            # A split job can appear in both an earlier report and the
            # finished one. Keep its furthest reported elapsed time once.
            job_id = job["job_id"]
            if job_id and job_id in by_id:
                existing = by_id[job_id]
                elapsed = job["elapsed_seconds"]
                previous = existing["elapsed_seconds"]
                if elapsed is not None and (previous is None or elapsed > previous):
                    existing["elapsed_seconds"] = elapsed
                existing["instance_type"] = existing["instance_type"] or job["instance_type"]
                continue
            entry = {"phase": dispatch["phase"], **job}
            jobs.append(entry)
            if job_id:
                by_id[job_id] = entry
    if not jobs:
        return None
    unknown = [j for j in jobs if j["elapsed_seconds"] is None]
    known = math.fsum(j["elapsed_seconds"] for j in jobs if j["elapsed_seconds"] is not None)
    return {
        "jobs": jobs,
        "known_instance_hours": known / 3600.0,
        "unknown_jobs": len(unknown),
        "instance_hours": None if unknown else known / 3600.0,
    }


# --------------------------------------------------------------------------
# the bench
# --------------------------------------------------------------------------


def _retain(directory: Path, name: str, text: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text)
    return path


def _toolchain(pdk, ngspice: str, allow_drift: bool):
    pins = toolchain_mod.load_pins(SIM_DIR)
    drifts = toolchain_mod.check(pdk.version, ngspice, sys.version.split()[0], pins)
    return drifts, toolchain_mod.summary(drifts, pins, allowed=allow_drift)


def _worker_drift(tc_summary: dict, dispatch: dict) -> list:
    """Check klt's reported engine and, for fleet runs, the worker's PDK --
    every shard's own for a split run."""
    backend = dispatch.get("resolved")
    if backend not in (klt_request.BATCH, klt_request.LOCAL_PARALLEL):
        return []
    if dispatch.get("returned_results") is False:
        return []  # an earlier submission whose every job was lost: no worker to hold
    worker_pins = dict(tc_summary["pins"])
    worker_pins.pop("python_min", None)
    if backend != klt_request.BATCH:
        worker_pins.pop("pdk_version", None)
    engine = str(dispatch.get("engine_version") or "")
    if engine.split(".", 1)[0].isdigit():
        engine = f"ngspice-{engine}"
    if backend != klt_request.BATCH:
        return toolchain_mod.check("", engine, "", worker_pins)
    drifts = []
    for release in klt_request.worker_pdk_releases(dispatch):
        drifts.extend(d for d in toolchain_mod.check(release, engine, "", worker_pins) if d not in drifts)
    return drifts


# --------------------------------------------------------------------------
# the run scaffold the characterization benches share
# --------------------------------------------------------------------------


@dataclass
class BenchRun:
    """One bench run: the steps every characterization bench takes.

    Construct it with how the run executes (the backend, the timeout and
    what stands in for the tools).  :meth:`resolve` loads the bench, checks
    the prerequisites and the toolchain pins, and allocates the scratch
    workspace and the record; :meth:`phase` runs one phase and retains what
    it executed; :meth:`drift_refused` judges every phase's worker
    toolchain; :meth:`judge` judges the checks; :meth:`build_record` and
    :meth:`publish` write the record and finalize the bundle.  The bench
    keeps its own phases, analysis, record grid, evidence payload and
    rendering, and names in ``error`` the exception its decks raise: the
    scaffold raises it for a retention problem and the bench catches it
    around its phases.
    """

    experiment: str
    sim_dir: Path | None
    workdir: Path | None
    error: type[Exception]
    run_decks: Callable
    timeout_s: int
    backend: str | None = None
    max_workers: int | None = None
    capacity_wait_s: float | None = None
    max_units_per_job: int | None = None
    max_concurrent_jobs: int | None = None
    job_timeout_s: float | None = None
    supersedes: str = ""
    allow_toolchain_drift: bool = False
    which: Callable = shutil.which
    run_point: Callable = runner.run_point
    submitter: Callable | None = None
    #: The scratch workspace of an earlier run of the same campaign (a
    #: refused or interrupted one): reused instead of a fresh one, and a
    #: phase that left a complete ``klt`` report there is replayed from it
    #: rather than submitted again.
    resume: Path | None = None

    ok: bool = field(init=False, default=False)
    report: dict = field(init=False)
    experiment_dir: Path = field(init=False)
    bench: object = field(init=False)
    pdk: object = field(init=False)
    ngspice: str = field(init=False)
    toolchain: dict = field(init=False)
    design_texts: list[str] = field(init=False)
    hook: Callable = field(init=False)
    started: _dt.datetime = field(init=False)
    git: dict = field(init=False)
    workspace: Path = field(init=False)
    record_id: str | None = field(init=False)
    bundle: Path | None = field(init=False)
    dispatches: list[dict] = field(init=False)
    #: The phases a resumed run replayed from the earlier workspace, in order.
    replayed: list[str] = field(init=False)

    def __post_init__(self) -> None:
        self.sim_dir = Path(self.sim_dir or SIM_DIR)
        self.experiment_dir = self.sim_dir / self.experiment
        self.dispatches = []
        self.replayed = []
        self.report = {"experiment": self.experiment, "status": "fail", "exit": EXIT_FAIL}

    def resolve(
        self,
        *,
        load: Callable,
        designs: Callable,
        tuples=None,
        no_write=False,
        tune: Callable | None = None,
        validate: Callable | None = None,
        prepare_workspace: Callable | None = None,
        pdk_finder=sg13g2.find_sg13g2_pdk,
        osdi_support=None,
        ngspice_version=runner.ngspice_version,
    ) -> bool:
        """Load the bench, check the prerequisites and the pins, then
        allocate the workspace and reserve the record.  ``designs`` names the
        loaded bench's design netlists and ``tune`` is the bench's own
        adjustment of it. ``validate`` checks the selected configuration
        before the run acquires resources. An unknown tuple or a failed
        validation raises. ``prepare_workspace`` checks campaign identity
        before a record is reserved. ``False`` ends the run here with the
        reason in the report."""
        report = self.report
        try:
            bench = load(self.experiment_dir / testbench_mod.TESTBENCH_DIRNAME / BENCH_FILENAME)
            if tune is not None:
                bench = tune(bench)
        except BenchError as exc:
            report["reason"] = str(exc)
            report["exit"] = EXIT_USAGE
            return False
        if tuples:
            wanted = (
                tuples
                if isinstance(tuples, (list, tuple))
                else [t.strip() for t in str(tuples).split(",")]
            )
            unknown = [t for t in wanted if t not in {x.name for x in bench.tuples}]
            if unknown or not wanted:
                raise BenchError(
                    f"unknown tuple(s) {', '.join(unknown)}; known: "
                    f"{', '.join(x.name for x in bench.tuples)}"
                )
            bench = replace(bench, tuples=tuple(x for x in bench.tuples if x.name in wanted))
        if validate is not None:
            validate(bench)
        self.bench = bench
        report["bench"] = str(bench.source)
        report["tuples"] = [t.name for t in bench.tuples]

        try:
            pre = sg13g2.prerequisites(
                self.sim_dir, which=self.which, pdk_finder=pdk_finder, osdi_support=osdi_support
            )
            self.pdk = pre["pdk"]
            self.ngspice = ngspice_version()
            drifts, self.toolchain = _toolchain(self.pdk, self.ngspice, self.allow_toolchain_drift)
        except (pdk_mod.PdkConfigError, toolchain_mod.PinsError, runner.NgspiceMissing) as exc:
            report["reason"] = str(exc)
            report["exit"] = EXIT_USAGE
            return False
        except sg13g2.PrerequisiteMissing as exc:
            report["skipped"] = exc.reason
            report["exit"] = EXIT_OK if no_write else EXIT_FAIL
            return False
        if drifts and not self.allow_toolchain_drift:
            report["reason"] = toolchain_mod.format_drifts(drifts)
            report["exit"] = EXIT_DRIFT
            return False
        report["pdk"] = self.pdk.provenance()
        report["ngspice"] = self.ngspice
        report["toolchain"] = self.toolchain

        self.design_texts = [Path(p).read_text() for p in designs(bench)]
        self.hook = design_hook(self.design_texts)
        self.started = _dt.datetime.now(_dt.timezone.utc)
        self.git = report_mod.git_provenance(self.sim_dir.parent)
        parent = self.workdir or self.experiment_dir / "_build"
        if self.resume is not None and not Path(self.resume).is_dir():
            raise BenchError(f"--resume: {self.resume} is not a scratch workspace")
        self.record_id, self.bundle = None, None
        self.workspace = (
            Path(self.resume)
            if self.resume is not None
            else report_mod.create_workspace(parent, "bench")
        )
        report["scratch_workspace"] = str(self.workspace)
        if self.resume is not None:
            report["resumed_from"] = str(self.workspace)
        if prepare_workspace is not None:
            try:
                prepare_workspace(self)
            except klt_request.KltReplayError as exc:
                self.aborted(exc)
                return False
        if not no_write:
            self.record_id, self.bundle = report_mod.reserve_record_id(
                self.sim_dir.parent, self.experiment_dir, self.started, self.git
            )
            report["record_id"] = self.record_id
        report["started_utc"] = self.started.isoformat()
        return True

    def phase(self, name: str, jobs) -> list[DeckOutcome]:
        """Run one phase and retain what it executed in the bundle: each
        deck with the stimulus it included (``units/frozen/``), its log and
        the ``klt`` request and report.  A resumed run first replays the
        phase from a complete report the earlier run left in the workspace;
        only a phase without one is run."""
        request_path = self.workspace / name / "klt" / klt_request.REQUEST_FILENAME
        replayed = None
        if self.resume is not None:
            replayed = replay_decks(
                jobs,
                self.pdk,
                self.workspace / name,
                backend=self.backend,
                hook=self.hook,
                timeout_s=self.timeout_s,
                max_workers=self.max_workers,
                max_units_per_job=self.max_units_per_job,
                max_concurrent_jobs=self.max_concurrent_jobs,
                job_timeout_s=self.job_timeout_s,
            )
            if replayed is not None:
                self.replayed.append(name)
            else:
                self._refuse_another_grid(name, len(jobs))
                klt_request.preserve_attempt(request_path)
                outdir = request_path.parent / klt_request.ARTIFACTS_DIRNAME
                if outdir.exists():
                    shutil.rmtree(outdir)
        outcomes, dispatch = replayed or self.run_decks(
            jobs,
            self.pdk,
            self.workspace / name,
            hook=self.hook,
            timeout_s=self.timeout_s,
            backend=self.backend,
            run_point=self.run_point,
            submitter=self.submitter,
            which=self.which,
            freeze_fragment=True,
            max_workers=self.max_workers,
            capacity_wait_s=self.capacity_wait_s,
            max_units_per_job=self.max_units_per_job,
            max_concurrent_jobs=self.max_concurrent_jobs,
            job_timeout_s=self.job_timeout_s,
        )
        priors = klt_request.prior_reports(request_path) if self.resume is not None else {}
        for prior, report in priors.items():
            # The reports of this phase's earlier submissions: their jobs ran
            # decks of it, so they are recorded and held to the pins too.
            earlier = klt_request.dispatch_record(
                klt_request.Routing(
                    dispatch["resolved"], dispatch["source"], dispatch["requested"]
                ),
                report,
            )
            if dispatch["resolved"] == klt_request.BATCH:
                pdks = klt_request.supplied_pdks(report)
                earlier["returned_results"] = bool(pdks)
                if "worker_pdks" in earlier:
                    earlier["worker_pdks"] = pdks
            self.dispatches.append({"phase": name, "prior_report": prior, **earlier})
        self.dispatches.append({"phase": name, **dispatch})
        if self.bundle is not None:
            self._retain_phase(name, outcomes)
        return outcomes

    def _refuse_another_grid(self, name: str, n_decks: int) -> None:
        """Refuse to start a phase the resumed workspace does not know while
        it holds phases this run has not come to: the phases of a campaign
        run in order, so they are another campaign's (another ``--grid`` or
        ``--tuples``)."""
        if klt_request.route(n_decks, self.backend).backend == klt_request.LOCAL:
            return
        known = {
            path.parent.parent.name
            for path in self.workspace.glob(f"*/klt/{klt_request.REQUEST_FILENAME}")
        }
        others = known - {dispatch["phase"] for dispatch in self.dispatches}
        if name not in known and others:
            raise klt_request.KltReplayError(
                f"{self.workspace}: no retained request for phase {name}, but for "
                f"{', '.join(sorted(others))}: the workspace is another campaign's"
            )

    def _retain_phase(self, name: str, outcomes) -> None:
        units = self.bundle / "units"
        frozen = units / testbench_mod.FROZEN_DIRNAME
        frozen.mkdir(parents=True, exist_ok=True)
        for o in outcomes:
            job = o.job
            # A bench job may decline retention (``retain = False``): the
            # sampler-aperture mismatch mode keeps its reference decks and
            # not every probe of its searches.
            if not getattr(job, "retain", True):
                continue
            if o.result.deck_path and Path(o.result.deck_path).is_file():
                deck_path = Path(o.result.deck_path)
                fragment = deck_path.parent / frozen.name / job.tb.netlist.name
                if not fragment.is_file():
                    raise self.error(f"{name}: missing staged stimulus {fragment.name}")
                destination = frozen / fragment.name
                contents = fragment.read_bytes()
                if not destination.exists():
                    destination.write_bytes(contents)
                elif destination.read_bytes() != contents:
                    raise self.error(f"{name}: staged stimulus changed: {fragment.name}")
                o.result.deck_path = units / (job.point.corner_id + ".spice")
                shutil.copyfile(deck_path, o.result.deck_path)
                o.result.deck = o.result.deck_path.name
            log = (
                Path(o.result.log_path or "").read_text()
                if o.result.log_path and Path(o.result.log_path).is_file()
                else ""
            )
            if log:
                o.result.log_path = _retain(units, job.point.corner_id + ".log", log)
                o.result.log = o.result.log_path.name
        request = self.workspace / name / "klt" / klt_request.REQUEST_FILENAME
        klt_dir = self.workspace / name / "klt" / klt_request.ARTIFACTS_DIRNAME
        if request.is_file():
            shutil.copyfile(request, units / f"{name}-{klt_request.REQUEST_FILENAME}")
            fleet_report = klt_dir / klt_request.REPORT_FILENAME
            if fleet_report.is_file():
                shutil.copyfile(fleet_report, units / f"{name}-{klt_request.REPORT_FILENAME}")
            for prior in klt_request.prior_reports(request) if self.resume is not None else ():
                shutil.copyfile(request.parent / prior, units / f"{name}-{prior}")

    def aborted(self, exc: Exception) -> dict:
        """End the run on a phase that failed: the reason goes on the report
        and a reserved bundle is marked incomplete."""
        self.report["reason"] = f"{type(exc).__name__}: {exc}"
        if self.bundle is not None:
            report_mod.mark_incomplete(self.bundle, self.report["reason"])
        return self.report

    def drift_refused(self) -> bool:
        """Judge every phase's worker toolchain against the pins.  ``True``
        ends the run with ``EXIT_DRIFT`` and an incomplete bundle.  Under
        ``--allow-toolchain-drift`` each mismatch is instead recorded against
        its phase."""
        drift = [
            (dispatch["phase"], mismatch)
            for dispatch in self.dispatches
            for mismatch in _worker_drift(self.toolchain, dispatch)
        ]
        if not drift:
            return False
        if not self.allow_toolchain_drift:
            source = (
                "klt local-parallel"
                if self.backend == klt_request.LOCAL_PARALLEL
                else "fleet worker"
            )
            self.report["reason"] = f"{source} toolchain drift: " + "; ".join(
                f"{name}: {mismatch}" for name, mismatch in drift
            )
            self.report["exit"] = EXIT_DRIFT
            if self.bundle is not None:
                report_mod.mark_incomplete(self.bundle, self.report["reason"])
            return True
        worker = toolchain_mod.summary(
            [mismatch for _, mismatch in drift], self.toolchain["pins"], allowed=True
        )
        for (name, _), mismatch in zip(drift, worker["drift"]):
            mismatch["phase"] = name
        self.toolchain = {**self.toolchain, "conforms": False, "worker": worker}
        self.report["toolchain"] = self.toolchain
        return False

    def judge(self, checks: list[dict]) -> None:
        """Judge the bench's checks: the report's status and exit code, and
        whether a record may say ``characterized``."""
        self.ok = all(c["pass"] for c in checks)
        self.report["checks"] = checks
        self.report["status"] = "pass" if self.ok else "fail"
        self.report["exit"] = EXIT_OK if self.ok else EXIT_FAIL

    def build_record(
        self,
        tb: testbench_mod.Testbench,
        points,
        results,
        lines: list[str],
        *,
        statistical_convention: str = "",
        subset_reason: str = "",
        pvt_points=None,
    ) -> dict:
        """The core's record over the bench's grid, with the bench's evidence
        lines and a status of ``characterized`` only when every check
        passed."""
        record = report_mod.build_record(
            tb,
            self.pdk,
            points,
            results,
            self.ngspice,
            self.sim_dir.parent,
            self.record_id,
            self.started.isoformat(),
            (_dt.datetime.now(_dt.timezone.utc) - self.started).total_seconds(),
            statistical_convention=statistical_convention,
            subset_reason=subset_reason,
            supersedes=self.supersedes,
            git=self.git,
            extensions=tb.evidence,
            allow_unswept_axes=True,
            toolchain=self.toolchain,
            evidence_dir=self.bundle,
            pvt_points=pvt_points,
        )
        record["status"] = "characterized" if (self.ok and record["status"] != "error") else "fail"
        record["_evidence_lines"] = lines
        return record

    def publish(self, record: dict, evidence=()) -> dict:
        """Write the evidence payload under the bundle, then the append-only
        record, then finalize the bundle, so a record never names a bundle
        that lacks its evidence.  ``evidence`` is ``(path, text)`` pairs."""
        for path, text in evidence:
            _retain(path.parent, path.name, text)
        self.report["record"] = record["record_id"]
        self.report["status"] = record["status"]
        self.report["exit"] = EXIT_OK if record["status"] == "characterized" else EXIT_FAIL
        try:
            report_mod.write_record(record, self.experiment_dir)
        except report_mod.RecordExists as exc:
            self.report["reason"] = str(exc)
            self.report["exit"] = EXIT_FAIL
            return self.report
        _retain(self.bundle, "design-snapshot.sp", "\n".join(self.design_texts))
        report_mod.finalize_bundle(self.bundle)
        return self.report


def cli_main(
    argv: list[str] | None,
    run: Callable,
    render: Callable,
    *,
    prog: str,
    description: str,
    timeout_s: int,
    backends=("auto", "local", "batch"),
    options=(),
) -> int:
    """The command line both benches share: parse the options, run the bench,
    print its report or the usage error, and return the exit code.
    ``options`` adds a bench's own arguments after ``--backend`` as
    ``(flag, argparse keywords)`` pairs, each passed to ``run`` under its
    dest."""
    parser = argparse.ArgumentParser(prog=prog, description=description)
    parser.add_argument("--sim-dir", default=None, help="simulate a different sim/ tree")
    parser.add_argument("--workdir", default=None, help="parent for the scratch workspace")
    local_parallel = (
        ", local uses ngspice directly, and local-parallel runs klt requests on this host"
        if klt_request.LOCAL_PARALLEL in backends
        else ""
    )
    parser.add_argument(
        "--backend",
        choices=tuple(backends),
        default="auto",
        help="where each phase runs: auto keeps one deck local and sends a "
        "multi-deck phase to the fleet (default)" + local_parallel,
    )
    own = []
    for flag, keywords in options:
        parser.add_argument(flag, **keywords)
        own.append(flag[2:].replace("-", "_"))
    parser.add_argument("--tuples", default=None, help="comma-separated tuple names to run")
    parser.add_argument("--no-write", action="store_true", help="record nothing")
    parser.add_argument("--allow-toolchain-drift", action="store_true")
    parser.add_argument("--timeout-s", type=int, default=timeout_s)
    parser.add_argument("--supersedes", default="", help="record id this run replaces")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args(argv)
    try:
        report = run(
            args.sim_dir,
            args.workdir,
            backend=None if args.backend == "auto" else args.backend,
            tuples=args.tuples,
            no_write=args.no_write,
            allow_toolchain_drift=args.allow_toolchain_drift,
            timeout_s=args.timeout_s,
            supersedes=args.supersedes,
            **{dest: getattr(args, dest) for dest in own},
        )
    except (BenchError, FileNotFoundError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    elif report["exit"] == EXIT_USAGE and "reason" in report:
        print(f"error: {report['reason']}", file=sys.stderr)
    else:
        print(render(report))
    return report["exit"]


def _prepare_campaign(run: BenchRun) -> None:
    """Pin the whole run before calibration. Later requests depend on earlier
    measurements and may not even exist when a run is interrupted. A changed
    fleet capacity wait is allowed, as in :func:`replay_klt`."""
    bench = run.bench
    path = run.workspace / "jitter-campaign.json"
    settings = {
        "grid": bench.grid,
        "tuples": [t.name for t in bench.tuples],
        "candidate": bench.candidate.name if bench.candidate else None,
        "trials": bench.trials,
        "backend": run.backend or klt_request.BATCH,  # every phase has at least three decks
        "timeout_s": run.timeout_s,
        "max_workers": run.max_workers,
        "max_units_per_job": run.max_units_per_job,
        "max_concurrent_jobs": run.max_concurrent_jobs,
        "job_timeout_s": run.job_timeout_s,
        "pdk": [run.pdk.variant, run.pdk.version],
        "inputs": {
            key: hashlib.sha256(getattr(bench, key).read_bytes()).hexdigest()
            for key in ("source", "design", "cell_fragment", "ring_fragment", "startup_fragment")
        },
    }
    if run.resume is None:
        path.write_text(json.dumps(settings, indent=2) + "\n")
        return
    if run.backend == klt_request.LOCAL:
        raise klt_request.KltReplayError(
            "--resume requires fleet reports and cannot be used with --backend local"
        )
    try:
        original = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise klt_request.KltReplayError(
            f"{path}: cannot verify the original campaign ({exc})"
        ) from exc
    if not isinstance(original, dict):
        raise klt_request.KltReplayError(f"{path}: invalid campaign settings")
    changed = [k for k, v in settings.items() if k not in original or original[k] != v]
    if changed:
        raise klt_request.KltReplayError(
            f"{path}: workspace is another campaign's (changed settings: {', '.join(changed)})"
        )


def run_bench(
    sim_dir: Path | None = None,
    workdir: Path | None = None,
    *,
    backend=None,
    trials=None,
    tuples=None,
    candidate=None,
    grid=FIXED_GRID,
    max_workers=None,
    max_units_per_job=None,
    max_concurrent_jobs=None,
    job_timeout_s=None,
    capacity_wait_s=None,
    resume=None,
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
    """Run the three phases and return the bench report (see :func:`main`).
    ``candidate`` names a cell of ``bench.json``'s ``candidates``;
    ``grid`` is ``fixed`` (the three tuples of ``bench.json``) or ``full``
    (all 45 points, :func:`run_full`); ``max_units_per_job``,
    ``max_concurrent_jobs`` and ``job_timeout_s`` split a fleet phase into
    jobs and bound them, and ``resume`` is the scratch workspace of an
    earlier run of the same campaign, whose finished phases are replayed;
    ``max_workers`` is the worker limit staged on every fleet request, so a
    ten-deck phase need not run two-wide; ``capacity_wait_s`` is how long
    each fleet launch waits out a capacity refusal before the run fails."""
    if trials is not None and (
        isinstance(trials, bool) or not isinstance(trials, int) or trials < 1
    ):
        raise BenchError(f"trials must be a positive integer, got {trials!r}")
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

    for name, value in (
        ("max_units_per_job", max_units_per_job),
        ("max_concurrent_jobs", max_concurrent_jobs),
    ):
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 1
        ):
            raise BenchError(f"{name} must be a positive integer, got {value!r}")
    if max_concurrent_jobs is not None and max_units_per_job is None:
        raise BenchError("max_concurrent_jobs needs max_units_per_job")
    if job_timeout_s is not None and not (math.isfinite(job_timeout_s) and job_timeout_s > 0):
        raise BenchError(f"job_timeout_s must be a positive number, got {job_timeout_s!r}")

    def tune(bench: Bench):
        bench = select_grid(bench, grid)
        if candidate is not None:
            bench = select_candidate(bench, candidate)
        return replace(bench, trials=trials) if trials is not None else bench

    run = BenchRun(
        EXPERIMENT,
        sim_dir,
        workdir,
        error=jitter.TraceError,
        run_decks=run_decks,
        timeout_s=timeout_s,
        backend=backend,
        max_workers=max_workers,
        capacity_wait_s=capacity_wait_s,
        max_units_per_job=max_units_per_job,
        max_concurrent_jobs=max_concurrent_jobs,
        job_timeout_s=job_timeout_s,
        supersedes=supersedes,
        allow_toolchain_drift=allow_toolchain_drift,
        which=which,
        run_point=run_point,
        submitter=submitter,
        resume=Path(resume) if resume is not None else None,
    )
    if not run.resolve(
        load=load_bench,
        designs=lambda bench: [bench.design],
        tuples=tuples,
        no_write=no_write,
        tune=tune,
        prepare_workspace=_prepare_campaign,
        pdk_finder=pdk_finder,
        osdi_support=osdi_support,
        ngspice_version=ngspice_version,
    ):
        return run.report
    bench = run.bench
    design = design_provenance(run.sim_dir, bench, run.design_texts[0])
    run.report["design"] = design

    try:
        results = (run_full if bench.grid == FULL_GRID else run_fixed)(run, bench)
        run.report["tuples"] = results
    except (jitter.TraceError, klt_request.KltSimError) as exc:
        return run.aborted(exc)
    if run.drift_refused():
        return run.report
    run.judge([c for r in results for c in r["checks"]])
    grid_lines = []
    if bench.grid == FULL_GRID:
        run.report["binding"] = binding_summary(results)
        run.report["fleet_time"] = fleet_time(run)
        grid_lines = render_grid(results, run.report["binding"], run.report["fleet_time"])
        resumed = replayed_lines(run.replayed, run.workspace.name if resume else None)
        grid_lines += ["", resumed] if resumed else []
    if no_write:
        for r in results:
            r.pop("_outcomes", None)
        return run.report

    # The record: the trials as the grid, everything else as evidence lines.
    trial_tb = next(o for o in results[0]["_outcomes"] if o.job.kind == "trial").job.tb
    points = [o.job.point for r in results for o in r["_outcomes"] if o.job.kind == "trial"]
    trial_results = [o.result for r in results for o in r["_outcomes"] if o.job.kind == "trial"]
    record = run.build_record(
        trial_tb,
        points,
        trial_results,
        render_evidence(
            run.record_id, design, results, bench.nt_s, run.dispatches,
            scope=scope_text(bench), grid_lines=grid_lines,
        ),
        statistical_convention=STATISTICAL_CONVENTION,
        subset_reason=SUBSET_REASON if bench.grid == FIXED_GRID else GRID_SUBSET_REASON,
    )
    for r in results:
        r.pop("_outcomes", None)
    evidence_dir = run.bundle / "evidence"
    payload = [
        (
            evidence_dir / "jitter-energy.json",
            json.dumps(
                {
                    "record_id": run.record_id,
                    "design": design,
                    "dispatches": run.dispatches,
                    "replay_note": REPLAY_NOTE,
                    **(
                        {
                            "grid": bench.grid,
                            "binding": run.report["binding"],
                            "fleet_time": run.report["fleet_time"],
                        }
                        if bench.grid == FULL_GRID
                        else {}
                    ),
                    "tuples": _jsonable(results),
                },
                indent=2,
                default=str,
            ),
        )
    ]
    payload += [
        (
            evidence_dir / "edges" / f"{trial['corner_id']}.txt",
            "".join(f"{t:.9e}\n" for t in trial.pop("edges")),
        )
        for r in results
        for trial in r["runs"]
    ]
    return run.publish(record, payload)


def _jsonable(value):
    out = []
    for r in value:
        item = dict(r)
        item["runs"] = [{k: v for k, v in run.items() if k != "edges"} for run in r["runs"]]
        out.append(item)
    return out


# --------------------------------------------------------------------------
# the record
# --------------------------------------------------------------------------


def _sci(value: float, digits: int = 3) -> str:
    if value is None or not math.isfinite(float(value)):
        return "n/a"
    if value == 0.0:
        return "0"
    return f"{value:.{digits}e}"


def _ps(value: float) -> str:
    return f"{value * 1e12:.3f} ps" if value else "0"


def _fj(value: float) -> str:
    return f"{value * 1e15:.3f} fJ"


def _uw(value: float) -> str:
    return f"{value * 1e6:.3f} uW"


def design_provenance(sim_dir: Path, bench: Bench, design_text: str) -> dict:
    """What the record states about the cell it measured: the design
    netlist's path and digest, the candidate it is and the ring's size."""
    candidate = bench.candidate
    return {
        "path": bench.design.relative_to(Path(sim_dir).parent).as_posix(),
        "sha256": hashlib.sha256(design_text.encode()).hexdigest(),
        "name": candidate.name if candidate else "bench.json default",
        "note": candidate.note if candidate else DEFAULT_CANDIDATE_NOTE,
        "stages": bench.nodes,
    }


def scope_text(bench: Bench) -> str:
    """The record's ``Scope`` line: what this run covers and what it does not."""
    if bench.grid == FIXED_GRID:
        return FIXED_SCOPE
    return (
        f"characterization only, at {tuples_phrase(bench)} (process tt, ff, ss, fs, sf; "
        "-40, 25, 125 C; 1.08, 1.20, 1.32 V); mismatch Monte Carlo, the sampler aperture and "
        "any entropy or rate claim are out of scope. The ring count `N`, the liveness cutoffs "
        "and every spec row stand as they were. No passive family is instantiated (MOS-only "
        "decks)."
    )


def _point(r: dict) -> str:
    return f"`{r['corner']}` / {r['temp_c']:g} C / {r['vdd']:.2f} V"


def render_grid(results: list[dict], binding: dict | None, time: dict | None) -> list[str]:
    """The full-grid record's own section: the binding tuple, every tuple's
    ring count, and the fleet time the run used."""
    by_name = {r["tuple"]: r for r in results}

    def named(names) -> str:
        return ", ".join(_point(by_name[n]) for n in names)

    failed = [r for r in results if r.get("failed")]
    lines = ["### Rings needed across the grid", ""]
    if binding is None:
        lines.append("- **Binding tuple**: none, no tuple was measured")
    else:
        top = by_name[binding["tuple"]]
        if binding["rings_interval"] is None:
            span = "no interval: one trial"
        else:
            low, high = binding["rings_interval"]
            span = (
                f"{low} to {high if high is not None else 'unbounded'} over the 95 % interval "
                "of `a`"
            )
        lines.append(
            f"- **Binding tuple (most rings)**: {_point(top)}, **{binding['rings']} rings** "
            f"({binding['rings_exact']:.2f} before rounding up; {span}) for the "
            "8.0 MHz raw floor at one ring's measured power. "
            + (
                "This is the tuple the spec expects to bind"
                if binding["is_expected"]
                else "This is **not** the tuple the spec expects to bind"
            )
            + " (`mos_ss` / 125 C / 1.08 V, open item 3)"
            + (
                f", which needs {binding['expected']['rings_exact']:.2f} before rounding up"
                if binding["expected"] and not binding["is_expected"]
                else ""
            )
            + "."
        )
        if not binding["passes_every_check"]:
            other = binding["binding_among_passing"]
            lines.append(
                "- The binding tuple fails at least one bench check, so its count is not a "
                "clean measurement; among the tuples that pass every check "
                + (f"the most rings are needed at {named([other])}." if other else "there is none.")
            )
        near = binding["within_interval"]
        lines.append(
            "- **How firmly it is named**: "
            + (
                f"{len(near)} other tuple(s) reach its count within their own 95 % interval of "
                f"`a`, so {binding['rings_exact']:.2f} is the largest mean, not a resolved "
                f"maximum: {named(near)}."
                if near
                else "no other tuple reaches its count within its own 95 % interval of `a`."
                if not binding["no_interval"]
                else "not resolved."
            )
            + (
                f" {len(binding['no_interval'])} tuple(s) had one trial and so no interval."
                if binding["no_interval"]
                else ""
            )
        )
    lines.append(
        "- **Not measured**: "
        + (
            f"{named([r['tuple'] for r in failed])}. No ring count exists there, so a tuple in "
            "this list could be the binding one."
            if failed
            else f"none; all {len(results)} tuples gave a ring count."
        )
    )
    if time is None:
        lines.append("- **Instance-hours**: none, no phase ran on the batch fleet")
    else:
        total = time["instance_hours"]
        kinds = sorted({j["instance_type"] or "type not reported" for j in time["jobs"]})
        lines.append(
            "- **Instance-hours**: "
            + (
                f"{total:.2f}"
                if total is not None
                else f"at least {time['known_instance_hours']:.2f} ({time['unknown_jobs']} job(s) "
                "reported no time)"
            )
            + f" over {len(time['jobs'])} fleet job(s) ({', '.join(kinds)}): the sum of each "
            "job's `elapsed_seconds` in the retained `klt` reports, one instance per job. That "
            "clock runs from the runner's start to its last status write, so instance boot and "
            "any launch a Spot reclaim ended are not in it."
        )
    lines += [
        "",
        "| Tuple | `a` (mean) | `a` 95 % interval | `E_cycle` | period | rings needed "
        "[over the interval] | before rounding | checks |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        if r.get("failed"):
            lines.append(f"| {_point(r)} | not measured | | | | | | **FAIL** `tuple_measured` |")
            continue
        a, p = r["a"], r["pooled"]
        bad = [c["name"] for c in r["checks"] if not c["pass"]]
        span = _rings_interval(r)
        over = (
            "no interval"
            if span is None
            else f"{span[0]} to {span[1] if span[1] is not None else 'unbounded'}"
        )
        mark = " **(binding)**" if binding and r["tuple"] == binding["tuple"] else ""
        lines.append(
            f"| {_point(r)}{mark} | {a['mean']:.2f} | {_interval_text(a)} | "
            f"{_fj(p['e_cycle_j'])} | {_ps(p['period_s'])} | {r['planning']['rings_needed']} "
            f"[{over}] | "
            f"{rings_for(a['mean'], r):.2f} | "
            + ("pass" if not bad else "**FAIL** " + ", ".join(f"`{n}`" for n in bad))
            + " |"
        )
    return lines


FIXED_SCOPE = (
    "the three fixed tuples of the spec; the full 45-point grid, mismatch "
    "Monte Carlo, the sampler aperture and any entropy or rate claim are out of scope. "
    "No passive family is instantiated (MOS-only decks)."
)


def render_evidence(
    record_id: str, design: dict, results, nt_s: float, dispatches,
    *, scope: str = FIXED_SCOPE, grid_lines=(),
) -> list[str]:
    """The record's evidence as Markdown lines for the core's renderer;
    ``design`` is :func:`design_provenance`'s account of the measured cell,
    ``scope`` the run's :func:`scope_text` and ``grid_lines`` a full-grid
    run's own section (:func:`render_grid`)."""
    from . import HARNESS_VERSION

    everything, results = results, [r for r in results if not r.get("failed")]
    # A tuple that failed calibration never had its start-up decks submitted.
    no_startup = [r for r in everything if r.get("failed") and r["failed"]["phase"] == "cal"]
    started_at = (
        f"at {len(everything) - len(no_startup)} of {len(everything)} tuples (not at "
        + ", ".join(_point(r) for r in no_startup)
        + ", where calibration failed)"
        if no_startup
        else "at every tuple"
    )
    startup_lines = (
        [
            f"- **Start-up**: {started_at} the ring also ran with no `.ic`, its supply "
            "ramping up from 0 V, noise-free and with the calibrated noise; the trials "
            "themselves keep the `.ic` every earlier record used, and their transient holds "
            f"{results[0]['startup']['periods_target']:g} periods after the start-up skip "
            "at the period the unforced ring runs at",
        ]
        if results and all(r.get("startup") for r in results)
        else []
    )
    lines = [
        "**CHARACTERIZATION, not acceptance.** Measured values with provenance for the "
        "jitter-energy gate (spec open item 1). No spec row is checked, edited or claimed "
        "met; `Q_H0`, `f_s,max` and the rate table they feed stay planning estimates (spec "
        "open item 8).",
        "",
        f"- **Candidate**: `{design['name']}` -- {design['note']}",
        f"- **Design**: `{design['path']}`, sha256 `{design['sha256']}` -- {design['stages']} "
        "series-starved `sg13_lv` inverters in the ring (the delay cell `sro_cell`), one "
        "shunt-current `trnoise` source per node",
        f"- **Harness**: v{HARNESS_VERSION}; bench `sim/jitter-energy/testbench/bench.json`",
        f"- **Noise-source settings**: one `trnoise` current source per node "
        f"({design['stages']} nodes), white, interval "
        f"`nt` = {nt_s:g} s, amplitude per tuple below; flicker excluded by band (the "
        "target is the `.noise` integral above the flicker corner) and by source (a "
        "two-argument `trnoise` has no 1/f term)",
        "- **Calibration**: the cell stood at its slewing operating point (input at a rail, "
        "output held at mid-supply); target = `.noise` output band integral / `.ac` output-"
        "impedance-squared band integral, mean of the pull-down and pull-up states; the "
        "delivered density is measured from 0 V sense sources in a transient of the ring "
        "deck itself, the amplitude corrected once, and checked again",
        *startup_lines,
        f"- **Replay and independence**: {REPLAY_NOTE}",
        "- **Where each phase ran**: " + phase_lines(dispatches),
        f"- **Scope**: {scope}",
        "",
        *([*grid_lines, ""] if grid_lines else []),
        "### Summary per tuple",
        "",
        "| Tuple | `a` (mean) | `a` 95 % interval | `E_cycle` | ring power | period | "
        "`sigma_1` | `kappa^2` (s) | trials | calibration (worst) | control `sigma_1` (s) | "
        "unforced start, noise / noise-free | "
        "8.0 MHz floor vs planning window | `f_s,max` at 0.5 mW | `a` needed for 8.0 Mbit/s | "
        "rings needed at measured power | ring power at that count |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in everything:
        if r.get("failed"):
            lines.append(
                f"| {_point(r)} | **not measured** ({r['failed']['phase']} phase)" + " |" * 16
            )
            continue
        p, a, pl = r["pooled"], r["a"], r["planning"]
        worst = max(abs(x - 1.0) for x in r["calibration_ratios"])
        inside = "**inside**" if pl["floor_inside"] else "**outside**"
        lines.append(
            f"| `{r['corner']}` / {r['temp_c']:g} C / {r['vdd']:.2f} V | {a['mean']:.2f} | "
            f"{_interval_text(a)} | {_fj(p['e_cycle_j'])} | {_uw(p['power_w'])} | "
            f"{_ps(p['period_s'])} | {_ps(p['sigma_1_s'])} | {_sci(p['kappa2_s'], 2)} | "
            f"{a['n']} | {worst:.3f} | {_sci(r['control']['stats']['sigma_1_s'], 2)} | "
            f"{_start_cell(r.get('startup'))} | "
            f"{inside} (`f_s,max` {pl['f_s_max_planning_hz'] / 1e6:.2f} MHz vs 8.0) | "
            f"{pl['f_s_max_planning_hz'] / 1e6:.2f} MHz | {pl['a_needed']:.2f} | "
            f"{pl['rings_needed']} | {_uw(pl['power_at_count_w'])} |"
        )
    lines += [
        "",
        "`a` intervals are 95 % Student-t intervals across the trials of a tuple (statistical "
        "only: they do not carry the calibration tolerance or the switched-vs-static "
        'calibration error, spec open item 12). The planning window is DR-0001 "First-cut '
        'sizing": `f_s,max = a k_B T P / (M Q_H0 E_cycle^2)` at P = 0.5 mW, `M = 1.5`, '
        '`Q_H0 = 3.96e-3`; "a needed" is the constant the 8.0 Mbit/s raw floor asks for at '
        "the measured `E_cycle` and that power. The DR's window is 2-3.5 at 1.5 fF per stage "
        "in five stages and 5.6-9.6 at 2.5 fF; the measured `E_cycle` says which row applies.",
        "",
    ]
    for r in everything:
        lines += _failed_lines(r) if r.get("failed") else _tuple_lines(r)
    lines += ["### Checks", ""]
    for r in everything:
        # A grid's checks each name their tuple: 45 tuples repeat every name.
        where = f" ({_point(r)})" if grid_lines else ""
        for c in r["checks"]:
            lines.append(
                f"- {'PASS' if c['pass'] else '**FAIL**'} `{c['name']}`{where}: {c['detail']}"
            )
    lines.append("")
    return lines


def _start_cell(startup: dict | None) -> str:
    """The summary table's start-up cell: when the unforced ring's first
    rising edge came, with the noise and without it."""
    if startup is None:
        return "not run"
    cells = []
    for kind in ("startup-noise", "startup-quiet"):
        first = startup[kind]["first_edge_s"]
        cells.append("no" if first is None else f"{first * 1e9:.1f} ns")
    return " / ".join(cells)


def _startup_lines(r: dict) -> list[str]:
    s = r["startup"]
    out = [
        f"- **Start-up (no `.ic`, supply ramp over {s['ramp_s'] * 1e9:g} ns, "
        f"{s['window_s'] * 1e9:g} ns deck)**:",
    ]
    for kind, label in (("startup-noise", "with the calibrated noise"), ("startup-quiet", "noise-free")):
        out.append(f"  - {label}: {_started_text(s[kind])}")
    out.append(
        f"  - trial transient {r['trial_tstop_s'] * 1e9:g} ns: the {s['startup_skip_s'] * 1e9:g} ns "
        "start-up skip plus "
        + (
            f"{s['periods_target']:g} unforced periods, rounded up to 1 ns"
            if r["trial_tstop_s"] != s["tuple_tstop_s"]
            else "the tuple's own `tstop_s` (the unforced ring gave no period)"
        )
    )
    out.append("")
    return out


def _first_record_line(r: dict) -> str:
    """How this tuple stands against the first record: every cell's noise-off
    level, and for the control its `E_cycle`, period and `a`."""
    p, a, ref = r["pooled"], r["a"], r["first_record"]
    out = (
        f"- **Against the first record `{ref['record']}`**: noise-off `sigma_1` "
        f"{_sci(r['control']['stats']['sigma_1_s'], 3)} s beside the recorded "
        f"{_sci(ref['noise_off_sigma_1_s'], 3)} s"
    )
    if not any(c["name"] == "control_reproduces_first_record" for c in r["checks"]):
        return out + "; not the control, so no reproduction is asked of this cell"
    lo, hi = ref["a_interval"]
    return (
        out
        + f"; control `E_cycle` {_fj(p['e_cycle_j'])} beside the recorded {_fj(ref['e_cycle_j'])}, "
        f"period {_ps(p['period_s'])} beside the recorded {_ps(ref['period_s'])}, `a` "
        f"{a['mean']:.2f} within the recorded 95 % interval [{lo:.2f}, {hi:.2f}]"
    )


def phase_lines(dispatches) -> str:
    """One clause per phase giving the execution backend and any fleet job ID
    (every shard's, for a phase ``klt sim`` split into several jobs)."""
    if not dispatches:
        return "not recorded"
    phases = []
    for dispatch in dispatches:
        backend = dispatch.get("resolved")
        if backend == klt_request.BATCH and dispatch.get("shard_count"):
            jobs = ", ".join(dispatch.get("job_ids") or []) or "(no job ids reported)"
            execution = f"batch jobs {jobs} ({dispatch['shard_count']} shards)"
        elif backend == klt_request.BATCH:
            execution = f"batch job {dispatch.get('job_id') or '(no job id reported)'}"
        elif backend == klt_request.LOCAL_PARALLEL:
            execution = "`klt sim --backend local-parallel`"
        else:
            execution = "local `ngspice -b` on the submitting host"
        phases.append(
            f"{dispatch.get('phase', '?')}: {execution}"
            + (" (replayed from the earlier run's report)" if dispatch.get("replayed") else "")
            + (
                " (an earlier submission of this phase)"
                if dispatch.get("prior_report")
                else ""
            )
        )
    return "; ".join(phases)


def replayed_lines(replayed, workspace) -> str:
    """How a resumed run states what it did not run again: the phases
    replayed from the earlier workspace's reports, in order; empty for a
    run that was not resumed."""
    if workspace is None:
        return ""
    if not replayed:
        return (
            f"Resumed from the scratch workspace `{workspace}`; no phase of it was "
            "replayed, so every phase ran in this run."
        )
    return (
        f"Resumed from the scratch workspace `{workspace}` of an earlier run of this "
        f"campaign: its phases {', '.join(replayed)} were replayed from the `klt` "
        "reports they left there (each deck's sha256 checked against the report; no "
        "deck of them ran again), and every later phase ran in this run."
    )


def _failed_lines(r: dict) -> list[str]:
    return [
        f"### Tuple `{r['tuple']}`: {_point(r)}",
        "",
        f"- **Not measured**: the {r['failed']['phase']} phase gave no usable result: "
        f"{r['failed']['reason']}",
        "",
    ]


def _tuple_lines(r: dict) -> list[str]:
    p, cal = r["pooled"], r["calibration"]
    out = [
        f"### Tuple `{r['tuple']}`: `{r['corner']}` / {r['temp_c']:g} C / {r['vdd']:.2f} V",
        "",
        f"- **Calibration**: band [{cal['band_hz'][0]:.0e}, {cal['band_hz'][1]:.0e}] Hz",
    ]
    for state, s in cal["states"].items():
        out.append(
            f"  - {state}: `.noise` band integral {_sci(s['noise_band_integral_v2'])} V^2 "
            f"(ngspice `onoise_total` {s['ngspice_onoise_total_v']:.3e} V rms), impedance "
            f"band integral {_sci(s['impedance_band_integral_ohm2_hz'])} ohm^2 Hz, equivalent "
            f"density {_sci(s['equivalent_density_a2_hz'])} A^2/Hz, band max/min "
            f"{s['band_flatness_ratio']:.3f}; density by frequency (A^2/Hz): "
            + ", ".join(f"{k}: {_sci(v, 2)}" for k, v in s["density_by_frequency_a2_hz"].items())
        )
    out.append(
        f"  - target density {_sci(cal['target_density_a2_hz'])} A^2/Hz; ideal amplitude "
        f"{_sci(cal['amplitude_a'])} A; delivered before the correction "
        f"{_sci(r['delivered_before_correction']['median_a2_hz'])} A^2/Hz; amplitude used "
        f"{_sci(cal['amplitude_used_a'])} A; delivered after the correction per node "
        + ", ".join(_sci(x, 2) for x in r["delivered"]["by_node_a2_hz"])
        + " A^2/Hz (ratio to target: "
        + ", ".join(f"{x:.3f}" for x in r["calibration_ratios"])
        + ")"
    )
    out.append(
        f"- **Result**: `a` = {r['a']['mean']:.2f}, 95 % interval {_interval_text(r['a'])} "
        f"over {r['a']['n']} trial{'' if r['a']['n'] == 1 else 's'}; `E_cycle` = {_fj(p['e_cycle_j'])}; "
        f"ring power {_uw(p['power_w'])}; period {_ps(p['period_s'])}; `sigma_1` "
        f"{_ps(p['sigma_1_s'])}; `kappa^2` {_sci(p['kappa2_s'])} s; pooled `sigma_k` "
        + ", ".join(f"k={k}: {_ps(math.sqrt(v))}" for k, v in p["sigma_k_sq_s2"].items())
        + f"; accumulation exponent {p['accumulation_exponent']:.2f} (1 = white)"
    )
    pl = r["planning"]
    out.append(
        f"- **Planning window (DR-0001)**: measured `a` {r['a']['mean']:.2f} against "
        f"`a` needed {pl['a_needed']:.2f} at the measured `E_cycle` and 0.5 mW; `f_s,max` "
        f"{pl['f_s_max_planning_hz'] / 1e6:.2f} MHz at 0.5 mW, "
        f"{pl['f_s_max_ring_hz'] / 1e6:.2f} MHz for one ring at its measured power "
        f"({pl['rings_needed']} rings for the floor, {_uw(pl['power_at_count_w'])} together). "
        "The 8.0 MHz floor is "
        + (
            "**inside** the window at this tuple."
            if pl["floor_inside"]
            else "**outside** the window at this tuple."
        )
        + " Characterization, not acceptance."
    )
    c = r["control"]["stats"]
    out.append(
        f"- **Noise-off control**: `sigma_1` {_sci(c['sigma_1_s'])} s over {c['n_periods']} "
        f"periods, swing high {c['high_fraction']:.3f} / low {c['low_fraction']:.3f} of VDD, "
        f"deck sha256 `{r['control']['deck_sha256']}`"
    )
    if r.get("first_record"):
        out.append(_first_record_line(r))
    if r.get("startup"):
        out += _startup_lines(r)
    out += [
        "- **Transient-noise trials** (each a fresh ngspice process; the process id is not "
        "reported by the fleet runner; simulator build, runner version and PDK revision are "
        "in Environment, the design revision in its git line; sample clock: none, the ring "
        "is free-running and no sampler is in this slice; analog tuple: the corner's `mos_*` "
        "section with the temperature and supply in the heading, no passive section "
        "instantiated):",
        "",
        "| run | deck sha256 | edges | period | `sigma_1` | `sigma_k` (ps) | residual | power | "
        "`E_cycle` | `a` | edges sha256 |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for run in r["runs"]:
        s = run["stats"]
        out.append(
            f"| {run['run']} | `{run['deck_sha256'][:16]}` | {s['n_periods']} | "
            f"{_ps(s['period_s'])} | {_ps(s['sigma_1_s'])} | "
            + ", ".join(f"{k}: {_ps(v)}" for k, v in s["sigma_k_s"].items())
            + f" | {s['linearity_residual']:.3f} | {_uw(s['power_w'])} | {_fj(s['e_cycle_j'])} | "
            f"{s['a']:.2f} | `{run['edges_sha256'][:16]}` |"
        )
    out += [
        "",
        "Edge times of every run: `evidence/edges/<run>.txt` in the bundle; every "
        "deck and log under `units/`.",
        "",
    ]
    return out


def format_report(report: dict) -> str:
    lines = [f"== sg13g2-trng jitter-energy bench ({report['experiment']}) =="]
    if "design" in report:
        lines.append(f"candidate: {report['design']['name']} ({report['design']['path']})")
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
            if r.get("failed"):
                lines.append(f"  {r['tuple']:<16} NOT MEASURED: {r['failed']['reason']}")
                continue
            p = r["pooled"]
            lines.append(
                f"  {r['tuple']:<16} a={r['a']['mean']:.2f} {_interval_text(r['a'])} "
                f"E_cycle={_fj(p['e_cycle_j'])} P={_uw(p['power_w'])} T0={_ps(p['period_s'])} "
                f"sigma1={_ps(p['sigma_1_s'])} floor "
                f"{'inside' if r['planning']['floor_inside'] else 'outside'}"
            )
        for c in report.get("checks", []):
            lines.append(f"  {'PASS' if c['pass'] else 'FAIL'}  {c['name']}: {c['detail']}")
        if report.get("binding"):
            b = report["binding"]
            lines.append(f"binding tuple: {b['tuple']}, {b['rings']} rings ({b['rings_exact']:.2f})")
        if report.get("record"):
            lines.append(f"record: {report['record']} ({report['status']})")
    lines.append(f"RESULT: {report['status'].upper()}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    return cli_main(
        argv,
        run_bench,
        format_report,
        prog="python3 -m harness.jitter_energy",
        description="jitter-energy bench: calibrate the noise equivalent, run the "
        "transient-noise trials and characterize a and E_cycle at the fixed tuples.",
        timeout_s=DEFAULT_TIMEOUT_S,
        options=(
            ("--trials", dict(type=int, default=None, help="noise-on trials per tuple")),
            (
                "--candidate",
                dict(default=None, help="a cell of bench.json's candidates to measure in "
                "place of the committed cell"),
            ),
            (
                "--grid",
                dict(choices=GRIDS, default=FIXED_GRID, help="the three fixed tuples (default) "
                "or all 45 points of the analog grid, each phase one request"),
            ),
            (
                "--max-workers",
                dict(type=int, default=None, help="worker limit staged on every fleet request"),
            ),
            (
                "--max-units-per-job",
                dict(type=int, default=None, help="split a fleet phase into jobs of at most "
                "this many decks"),
            ),
            (
                "--max-concurrent-jobs",
                dict(type=int, default=None, help="fleet jobs in flight at once (needs "
                "--max-units-per-job)"),
            ),
            (
                "--job-timeout-s",
                dict(type=float, default=None, help="one fleet job's whole wall bound, in "
                "place of klt's serial one"),
            ),
            (
                "--resume",
                dict(default=None, help="the scratch workspace of an earlier fleet run of the same "
                "campaign: its finished phases are replayed, not run again"),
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
        ),
    )


if __name__ == "__main__":
    sys.exit(main())

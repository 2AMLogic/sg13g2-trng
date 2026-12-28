"""Sampler-aperture bench, mismatch mode (issue #68): how the local
mismatch of the sampler's own devices moves its resolution window.

BLOCK-SPECIFIC campaign on top of the sampler-aperture bench
(:mod:`harness.sampler_aperture`), whose decks, waveform readers and
resolution criterion it shares.  It characterizes and accepts nothing.
Per fixed PVT tuple it runs

1. **a control search** with mismatch off: the same search as the draws,
   under the tuple's plain corner, which must land on the windows of the
   control record (``bench.json``'s ``mismatch.control_record``) within the
   search step;
2. **a negative control**: the first ``control_draws`` seeds again with
   ``mm_ok = 0`` on every device, which must show no spread between seeds;
3. **``draws`` seeded draws** of the sampler's 28 ``sg13_lv`` devices under
   the corner's ``*_mismatch`` twin section.  The ring that drives the
   cell is in every deck with ``mm_ok = 0``, so its 20 devices stay
   nominal and the spread measured is the sampler's alone;
4. **a recorded repeat**: the first ``repeat_draws`` seeds drawn a second
   time, each from a second reference deck of the same seed and section,
   which must give its draw's window and draw-set digest again (the
   ``mm_ok = 0`` control cannot show a seed replaying, since nothing is
   drawn there).

Each draw owns one reference deck (the loaded ring and the cell, no
sampling edge, seeded): it gives the draw its own data edges and loaded
period, and its log carries ngspice's seed acknowledgement and the expanded
deck (``listing e``).  Every probe of the draw is placed by that
reference's edge, so each offset is ``t_data - t_clk`` against the draw's
own data edge, and must report the same draw-set digest (the sha256 of the
sampler's device cards as listed) as its reference.

The window of each draw and data direction is found by a bracketing search
(:class:`WindowSearch`) instead of a full offset sweep: one round probes a
coarse grid around the control record's window, then each round halves the
bracket of each edge until both are one search step wide.  A grid that holds
no clean capture or no clean hold is widened in that direction, up to a
stated limit per draw (:func:`search_limit_s`), so the search follows a
window that moved past the grid (issue #104); a search still without an edge
at the limit is reported as having reached the limit.  A round is one
submission for every stream, so the searches advance together.

Per tuple and direction the resolved draws' window positions and widths are
fitted with a normal (:func:`normal_fit`): mean and sigma with confidence
intervals and a check of the tail, with the draws at the limit entering as a
lower bound on sigma.  With ``--compare-record`` every search both this
campaign and an earlier record resolved is compared (:func:`compare_earlier`).

Draws whose output never settles or whose search ends any other way are
counted and listed in the record, never dropped.  The record says it is
characterization and does not replace the 1000-draw campaign the
``CORNERS`` row requires.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import statistics
from dataclasses import dataclass, replace
from pathlib import Path

from . import corners, klt_request, runner, sg13g2
from . import sampler_aperture as bench_mod
from .jitter_energy import BenchRun, _corner, phase_lines, replayed_lines
from .sampler_aperture import (
    CLK_TO_Q_DEGRADATION,
    DIRECTIONS,
    EXPERIMENT,
    NEW_BIT,
    NOMINAL_MM,
    ApertureError,
    BenchError,
    MismatchConfig,
    Point,
    Tuple,
    coarse_search_offsets,
    read_reference,
    read_sweep,
    reference_job,
    sweep_jobs,
)

EVIDENCE_NAME = f"{EXPERIMENT}-mismatch.json"
MODE = "mismatch"

#: ``mm_ok`` of a mismatch draw: the sampler draws, the ring does not.
DRAW_MM = {"ring_mm": 0, "s_mm": 1}
#: ``mm_ok`` of the negative control: nobody draws.
NO_MM = {"ring_mm": 0, "s_mm": 0}

#: How ``listing e`` names a subcircuit instance's device (lower-case):
#: ``n.xs.<instance>.nsg13_lv_nmos ...`` inside the sampler (``Xs`` in
#: ring.sp) and ``n.xr.<cell>.<instance>.nsg13_lv_*`` inside the ring.
SAMPLER_DEVICE = re.compile(r"^n\.xs\.[a-z0-9_]+\.nsg13_lv_[np]mos\b")
RING_DEVICE = re.compile(r"^n\.xr\.[a-z0-9_]+\.[a-z0-9_]+\.nsg13_lv_[np]mos\b")
_DRAWN = re.compile(r"delvto=\s*([-+0-9.eE]+)\s+factuo=\s*([-+0-9.eE]+)")
_MODEL_CARD = re.compile(r"^\s*\d+ : \.model\s")
_TRUNCATION_WARNING = re.compile(r"^Warning: output of command 'listing' will be truncated\s*$")

#: The sampler's device count (design/sampler/README.md): every draw's
#: listing must show exactly this many sampler devices.
SAMPLER_DEVICES = 28

CONTROL = "control"
NEGATIVE = "negative"
DRAW = "draw"
REPEAT = "repeat"

#: How the repeat's decks are told from the draw's own: the same section
#: under a corner renamed with this suffix, so no deck id collides.
REPEAT_SUFFIX = "-r"

STATISTICAL_CONVENTION = (
    "seeded local mismatch of the sampler's devices only: every deck of draw k "
    "carries ngspice `.options seed=<N> seedinfo` with N = base_seed + k, applied "
    "before any subcircuit is expanded, so the sampler's 28 sg13_lv devices under "
    "the corner's mos_*_mismatch section draw the same w, l, delvto and factuo for "
    "the same deck on the same ngspice build, and `listing e` prints them "
    "evaluated. The draw-set digest is the sha256 of the sampler's 28 device cards "
    "(n.xs.*) as listed, and every deck of a draw (its reference and all its "
    "probes) must report the same digest. The ring's 20 devices carry mm_ok=0 and "
    "stay nominal; the negative control gives the sampler mm_ok=0 too. An unseeded "
    "statistical run would be seeded from the process id and is never recorded."
)
SCOPE_NOTE = (
    "CHARACTERIZATION, not acceptance, and a first campaign only: it does not "
    "replace the 1000-draw Monte Carlo per selected tuple that the CORNERS row "
    "of spec/target-spec.md requires (spec open item 3). No spec row is checked, "
    "edited or claimed met."
)
SUBSET_REASON = (
    "the three fixed tuples of spec/target-spec.md (Mismatch corner selection) are "
    "the scope of issue #68; the full 45-point grid, the 1000-draw Monte Carlo per "
    "selected tuple that the CORNERS row requires, the ring count N and any entropy "
    "or rate claim are out of scope"
)
RESOLUTION_RULE = (
    "per draw and direction: the nominal clock-to-Q is the fastest new-value "
    "capture of the draw's coarse round that is verified at Q, and the resolution "
    f"limit is {CLK_TO_Q_DEGRADATION:g} x that; a capture is resolved when the "
    "slave storage node has entered and stays within 0.1 of VDD of its final rail "
    "within the limit and the loaded Q pin toggled to the new rail or stayed in "
    "the old rail's band. Anything else at a probed offset is inside the window."
)
SEARCH_LIMIT_NOTE = (
    "a search whose coarse grid holds no clean capture (the setup edge lies below "
    "it) or no clean hold (the hold edge lies above it) follows the window: each "
    "widening round extends the grid at the coarse step in that direction by twice "
    "the previous reach, starting at `prior_s`, up to a stated limit of the loaded "
    "half-period less the slew of the neighbouring ring edge of the other kind "
    "(`T_0` / 2 - slew; about 150 ps for `down` and 400 ps for `up` nominal, 310 "
    "and 710 ps slow hot, 80 and 250 ps fast cold), beyond which that edge meets "
    "the sampling clock and a capture is no longer attributable to the intended "
    "edge; the limit is symmetric about the data edge. A search still without an "
    "edge at the limit is reported as having reached the limit and counted, never "
    "dropped"
)
FIT_NOTE = (
    "The fit is a normal to the resolved draws' window positions (centre, measured) "
    "and widths: mean and sigma with 95 % confidence intervals (Student's t for the "
    "mean, chi-square for sigma). Tail check: the largest |z| and the probability "
    "that a normal sample of this size goes that far, the draws beyond the fitted 2 "
    "and 3 sigma against the normal's expectation, the excess kurtosis against its "
    "large-sample standard error, and Lilliefors' Kolmogorov-Smirnov statistic "
    "against its 5 % critical value. A draw that reached the search limit has no "
    "measured window; its position is known only to lie beyond the limit, so it "
    "enters the fit only as that limit value, and the sigma over both is reported "
    "as a lower bound on the population's sigma (the resolved draws alone would "
    "bias it low). Its width is unknown and enters nothing."
)


def retention_note(evidence_dir: str = "evidence") -> str:
    return (
        "The bundle keeps each reference deck and a trimmed log for it (its seed "
        "acknowledgement, the expanded device cards that are the draw set, and its "
        "measurements; the per-instance `.model` cards, which carry no draw, and the "
        "listing's repeated truncation warnings are dropped). Probe decks are not "
        "kept: each is its reference's deck with another `t_clk`; every probe's "
        f"measured values and draw-set digest are in `{evidence_dir}/{EVIDENCE_NAME}`, "
        "and each round's `klt` report names every probe deck's sha256."
    )


# --------------------------------------------------------------------------
# draw sets (pure)
# --------------------------------------------------------------------------


def sampler_cards(devices) -> tuple[str, ...]:
    """The sampler's device cards among an expanded listing's cards."""
    return tuple(card for card in devices if SAMPLER_DEVICE.match(card))


def ring_cards(devices) -> tuple[str, ...]:
    """The ring's device cards among an expanded listing's cards."""
    return tuple(card for card in devices if RING_DEVICE.match(card))


def draw_digest(devices) -> str:
    """sha256 of the sampler's device cards (the draw set); empty for none."""
    return runner.draw_set_sha256(sampler_cards(devices))


def ring_at_nominal(devices) -> bool | None:
    """Do the ring's device cards all show ``delvto = 0`` and ``factuo = 1``
    (an ``mm_ok = 0`` ring under a ``*_mismatch`` section)?  ``None`` when
    the listing shows no ring device at all."""
    cards = ring_cards(devices)
    if not cards:
        return None
    for card in cards:
        match = _DRAWN.search(card)
        if match is None or float(match.group(1)) != 0.0 or float(match.group(2)) != 1.0:
            return False
    return True


def trim_seed_log(text: str) -> str:
    """A seeded deck's log without the listing's per-instance ``.model``
    cards (they carry no draw) and its repeated truncation warnings: the
    seed acknowledgement, the expanded device cards (the draw set), the
    operating point and the measurements stay."""
    kept, dropped = [], 0
    for line in text.splitlines():
        if _MODEL_CARD.match(line):
            dropped += 1
            continue
        if _TRUNCATION_WARNING.match(line):
            continue
        kept.append(line)
    if dropped:
        kept.append(
            f"* harness.sampler_mismatch: {dropped} per-instance .model cards of the "
            "expanded listing dropped from this retained copy (they carry no draw)"
        )
    return "\n".join(kept) + "\n"


# --------------------------------------------------------------------------
# the search (pure)
# --------------------------------------------------------------------------


#: How a search that does not bracket widens its grid: each widening round
#: reaches ``prior_s`` x :data:`WIDEN_GROWTH` ** (round - 1) further, so a
#: window a little past the grid is caught in one round and one far past it
#: in a few, each round being one fleet submission.
WIDEN_GROWTH = 2


class WindowSearch:
    """One bracketing search for a resolution window of one data direction.

    Probes sit at nominal offsets on the ``search_step_s`` grid.  The first
    round probes the coarse grid (:func:`coarse_search_offsets`), which
    reaches ``prior_s`` beyond the control record's boundaries; the fastest
    new-value capture of that round sets the resolution limit.  When the
    coarse grid holds no clean capture the setup edge lies below it, and
    when it holds no clean hold the hold edge lies above it: given the
    offsets the search may reach (``limit_lo_s`` to ``limit_hi_s``, the
    range in which a capture is still attributable to the intended ring
    edge, issue #104) the search then **follows the window**: each widening
    round extends the grid at the coarse step in the direction it is
    wanted, by ``prior_s`` x 2 ** (round - 1), up to the limit.  Once both
    edges are inside the grid every later round halves the bracket of each
    edge: the setup edge between the last clean capture and the next probed
    offset, the hold edge between the offset before the first clean hold
    and the hold itself, until both are one search step wide.  A search
    ends ``resolved``; ``at_limit`` when an edge is still beyond a grid that
    already reaches the limit; or ``not bracketed`` with another reason it
    could not: the output never settles, a non-monotone grid, a probe deck
    that failed, or the round cap.  Without limits the grid never widens.
    """

    def __init__(
        self,
        *,
        new_bit: int,
        control_lo_s: float,
        control_hi_s: float,
        prior_s: float,
        coarse_step_s: float,
        search_step_s: float,
        limit_lo_s: float | None = None,
        limit_hi_s: float | None = None,
    ) -> None:
        if (limit_lo_s is None) != (limit_hi_s is None):
            raise ValueError("a search takes both limits or neither")
        self.new_bit = new_bit
        self.step = search_step_s
        self.prior_s = prior_s
        self.coarse_step = coarse_step_s
        self.coarse = coarse_search_offsets(
            control_lo_s, control_hi_s, prior_s, coarse_step_s, search_step_s
        )
        self.probes: dict[float, Point] = {}
        self.nominal_clk_to_q_s: float | None = None
        self.limit_s: float | None = None
        self.classes: dict[float, str] = {}
        self.setup_bracket: tuple[float, float] | None = None
        self.hold_bracket: tuple[float, float] | None = None
        self.status = "coarse"
        self.failure = ""
        #: The offsets the current round still expects (judged once all in).
        self.pending: set[float] = set(self.coarse)
        self.next_widen: list[float] = []
        #: The coarse lattice in search steps: ``first_k + k * unit``.  The
        #: coarse grid is ``k = 0 .. span``; widening extends the span.
        self.unit = max(1, round(coarse_step_s / search_step_s))
        self.first_k = round(self.coarse[0] / search_step_s)
        self.span = (0, round((self.coarse[-1] - self.coarse[0]) / search_step_s) // self.unit)
        #: The lowest and highest lattice indices a probe may take, from the
        #: limits (``None``: unbounded, which also means no widening).
        self.bound = (
            None if limit_lo_s is None else math.ceil((limit_lo_s / search_step_s - self.first_k) / self.unit - 1e-9),
            None if limit_hi_s is None else math.floor((limit_hi_s / search_step_s - self.first_k) / self.unit + 1e-9),
        )
        self.limit_lo_s = limit_lo_s
        self.limit_hi_s = limit_hi_s
        self.widen_rounds = 0
        self.widened: list[list[float]] = []

    @property
    def done(self) -> bool:
        return self.status not in ("coarse", "widen", "bisect")

    @property
    def resolved(self) -> bool:
        return self.status == "resolved"

    @property
    def at_limit(self) -> bool:
        return self.status == "at_limit"

    def fail(self, reason: str) -> None:
        self.status = "not bracketed"
        self.failure = reason

    def _offset(self, k: int) -> float:
        return (self.first_k + k * self.unit) * self.step

    def max_widen_rounds(self) -> int:
        """Widening rounds this search could take before its grid reaches
        the limit in both directions (0 without limits)."""
        if self.bound[0] is None:
            return 0
        n0 = max(1, round(self.prior_s / self.coarse_step))
        need = max(self.span[0] - self.bound[0], self.bound[1] - self.span[1], 0)
        if need == 0:
            return 0
        return math.ceil(math.log2(need / n0 + 1))

    def next_offsets(self) -> list[float]:
        """The nominal offsets the next round must probe: the coarse grid,
        a widening round's extension, then the midpoint of every bracket
        wider than the step."""
        if self.status == "coarse":
            out = [o for o in self.coarse if o not in self.probes]
        elif self.status == "widen":
            out = list(self.next_widen)
        elif self.status == "bisect" and self.setup_bracket is not None:
            out = set()
            for lo, hi in (self.setup_bracket, self.hold_bracket):
                if hi - lo > self.step + 1e-15:
                    out.add(self._mid(lo, hi))
            out = sorted(out)
        else:
            return []
        self.pending = {o for o in out if o not in self.probes}
        return sorted(self.pending)

    def _mid(self, lo: float, hi: float) -> float:
        """The grid point nearest below the bracket's midpoint."""
        first = round(lo / self.step)
        steps = math.floor((round(hi / self.step) - first) / 2)
        return (first + max(1, steps)) * self.step

    def add(self, point: Point) -> None:
        """Record a probed offset (the point's ``nominal_offset_s``) and
        re-judge the grid once the round's probes are all in."""
        self.probes[point.nominal_offset_s] = point
        self.pending.discard(point.nominal_offset_s)
        if self.pending:
            return
        if not self.done:
            self._judge()

    def _widen(self, down: bool, up: bool) -> bool:
        """Extend the lattice ``down`` and/or ``up`` by this round's reach,
        clipped to the limits; ``False`` when the limit leaves nothing to
        probe in the wanted direction."""
        reach = max(1, round(self.prior_s / self.coarse_step)) * WIDEN_GROWTH**self.widen_rounds
        lo, hi = self.span
        want_lo = lo - reach if down else lo
        want_hi = hi + reach if up else hi
        new_lo = want_lo if self.bound[0] is None else max(want_lo, self.bound[0])
        new_hi = want_hi if self.bound[1] is None else min(want_hi, self.bound[1])
        new_lo, new_hi = min(new_lo, lo), max(new_hi, hi)
        offsets = [self._offset(k) for k in range(new_lo, new_hi + 1) if k < lo or k > hi]
        if not offsets:
            return False
        self.span = (new_lo, new_hi)
        self.widen_rounds += 1
        self.widened.append(offsets)
        self.next_widen = offsets
        self.pending = set(offsets)
        self.status = "widen"
        return True

    def _edge_beyond(self, which: str) -> None:
        """No clean capture (``setup``) or no clean hold (``hold``) anywhere
        in the grid: follow the window if the limit leaves room, else end at
        the limit."""
        setup = which == "setup"
        if setup:
            room = self.bound[0] is not None and self.span[0] > self.bound[0]
        else:
            room = self.bound[1] is not None and self.span[1] < self.bound[1]
        if room:
            self._widen(down=setup, up=not setup)
            return
        if self.bound[0] is None:
            edge = f"the {which} edge lies {'below' if setup else 'above'} the grid"
            self.status = "not bracketed"
        else:
            edge = (
                f"the setup edge lies below the stated limit ({bench_mod._ps(self.limit_lo_s, 0)}): every "
                "probed offset down to it holds the old value"
                if setup
                else f"the hold edge lies above the stated limit ({bench_mod._ps(self.limit_hi_s, 0)}): every "
                "probed offset up to it captures the new value"
            )
            self.status = "at_limit"
        self.failure = (
            f"no clean {'capture of the new value' if setup else 'hold of the old value'} "
            f"within the resolution limit at any probed offset: {edge}"
        )

    def _judge(self) -> None:
        new = self.new_bit
        if self.limit_s is None:
            captures = [
                p.clk_to_q_s
                for p in self.probes.values()
                if p.captured_bit == new and p.q_valid
            ]
            if not captures:
                if any(p.captured_bit == 1 - new and p.q_valid for p in self.probes.values()):
                    self._edge_beyond("setup")
                else:
                    self.fail(
                        "the output never settles to a bit verified at Q at any probed "
                        "offset (no capture of either value)"
                    )
                return
            self.nominal_clk_to_q_s = min(captures)
            self.limit_s = CLK_TO_Q_DEGRADATION * self.nominal_clk_to_q_s
        classes = {}
        for off, p in self.probes.items():
            if p.captured_bit is None or not p.q_valid or p.clk_to_q_s > self.limit_s:
                classes[off] = "inside"
            elif p.captured_bit == new:
                classes[off] = "new"
            else:
                classes[off] = "old"
        self.classes = classes
        probed = sorted(classes)
        new_offs = [o for o in probed if classes[o] == "new"]
        old_offs = [o for o in probed if classes[o] == "old"]
        if not new_offs:
            self._edge_beyond("setup")
            return
        if not old_offs:
            self._edge_beyond("hold")
            return
        lo, hi = max(new_offs), min(old_offs)
        if lo >= hi:
            self.fail(
                f"non-monotone: a clean capture at {bench_mod._ps(lo)} lies at or "
                f"beyond a clean hold at {bench_mod._ps(hi)}"
            )
            return
        below = [o for o in probed if o < lo and classes[o] != "new"]
        above = [o for o in probed if o > hi and classes[o] != "old"]
        if below or above:
            where = "below the last clean capture" if below else "above the first clean hold"
            self.fail(f"non-monotone: an unresolved offset {where}")
            return
        self.setup_bracket = (lo, min(o for o in probed if o > lo))
        self.hold_bracket = (max(o for o in probed if o < hi), hi)
        wide = max(self.setup_bracket[1] - lo, hi - self.hold_bracket[0])
        self.status = "resolved" if wide <= self.step + 1e-15 else "bisect"

    def result(self) -> dict:
        """The search's outcome: the window when resolved, else the reason;
        with every probe's measurement in either case."""
        probes = [
            {
                "nominal_offset_s": p.nominal_offset_s,
                "offset_s": p.offset_s,
                "captured_bit": p.captured_bit,
                "clk_to_q_s": p.clk_to_q_s,
                "q_valid": p.q_valid,
                "q_disturbance_v": p.q_disturbance_v,
                "clean": self.classes.get(off),
                "corner_id": p.corner_id,
            }
            for off, p in sorted(self.probes.items())
        ]
        out = {
            "status": self.status,
            "resolved": self.resolved,
            "at_limit": self.at_limit,
            "failure": self.failure,
            "nominal_clk_to_q_s": self.nominal_clk_to_q_s,
            "clk_to_q_limit_s": self.limit_s,
            "n_probes": len(probes),
            "coarse_grid_s": list(self.coarse),
            "probes": probes,
            "unresolved_offsets_s": [
                p.offset_s for p in self.probes.values() if p.captured_bit is None
            ],
            "limit_lo_s": self.limit_lo_s,
            "limit_hi_s": self.limit_hi_s,
            "widening_rounds": self.widen_rounds,
            "widened_s": [list(o) for o in self.widened],
            "grid_lo_s": min(self.probes) if self.probes else None,
            "grid_hi_s": max(self.probes) if self.probes else None,
        }
        if self.resolved:
            s = self.probes[self.setup_bracket[0]]
            h = self.probes[self.hold_bracket[1]]
            out.update(
                {
                    "last_clean_capture_offset_s": s.offset_s,
                    "first_clean_hold_offset_s": h.offset_s,
                    "last_clean_capture_nominal_s": s.nominal_offset_s,
                    "first_clean_hold_nominal_s": h.nominal_offset_s,
                    "aperture_s": h.nominal_offset_s - s.nominal_offset_s,
                    "aperture_measured_s": h.offset_s - s.offset_s,
                    "centre_s": (h.nominal_offset_s + s.nominal_offset_s) / 2,
                    "centre_measured_s": (h.offset_s + s.offset_s) / 2,
                }
            )
        return out


def within_step(a: float, b: float, step: float) -> bool:
    return abs(a - b) <= step + 1e-15


def spread(values) -> dict:
    """count, min, median, mean, max and the max-min span of ``values``."""
    if not values:
        return {"n": 0}
    return {
        "n": len(values),
        "min": min(values),
        "median": statistics.median(values),
        "mean": statistics.fmean(values),
        "max": max(values),
        "span": max(values) - min(values),
    }


def search_round_cap(coarse_step_s: float, search_step_s: float, widen_rounds: int = 0) -> int:
    """Rounds a search may take: the coarse round, each widening round it
    could need, one per halving of the coarse step down to the search step,
    and one spare."""
    return 2 + math.ceil(math.log2(coarse_step_s / search_step_s)) + max(0, widen_rounds)


# --------------------------------------------------------------------------
# the fit (pure)
# --------------------------------------------------------------------------


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction of the incomplete beta (Lentz's method)."""
    tiny, eps = 1e-300, 3e-14
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        for aa in (m * (b - m) * x / ((qam + m2) * (a + m2)), -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))):
            d = 1.0 + aa * d
            d = 1.0 / (d if abs(d) > tiny else tiny)
            c = 1.0 + aa / c
            c = c if abs(c) > tiny else tiny
            h *= d * c
        if abs(d * c - 1.0) < eps:
            break
    return h


def _betai(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def _gammainc_p(a: float, x: float) -> float:
    """Regularized incomplete gamma function P(a, x)."""
    if x <= 0.0:
        return 0.0
    if x < a + 1.0:
        ap, s, d = a, 1.0 / a, 1.0 / a
        for _ in range(1000):
            ap += 1.0
            d *= x / ap
            s += d
            if abs(d) < abs(s) * 1e-15:
                break
        return s * math.exp(-x + a * math.log(x) - math.lgamma(a))
    b, c, d = x + 1.0 - a, 1e300, 1.0 / (x + 1.0 - a)
    h = d
    for i in range(1, 1000):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        d = d if abs(d) > 1e-300 else 1e-300
        c = b + an / c
        c = c if abs(c) > 1e-300 else 1e-300
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    return 1.0 - math.exp(-x + a * math.log(x) - math.lgamma(a)) * h


def _bisect(fn, lo: float, hi: float, target: float) -> float:
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if fn(mid) < target:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def t_quantile(p: float, df: int) -> float:
    """The p-quantile of Student's t with ``df`` degrees of freedom."""
    if not 0.5 <= p < 1 or df < 1:
        raise ValueError("t_quantile needs 0.5 <= p < 1 and df >= 1")
    hi = 1.0
    while 1.0 - 0.5 * _betai(df / 2.0, 0.5, df / (df + hi * hi)) < p:
        hi *= 2.0
    return _bisect(lambda t: 1.0 - 0.5 * _betai(df / 2.0, 0.5, df / (df + t * t)), 0.0, hi, p)


def chi2_quantile(p: float, df: int) -> float:
    """The p-quantile of the chi-square distribution with ``df`` degrees of
    freedom."""
    if not 0.0 < p < 1 or df < 1:
        raise ValueError("chi2_quantile needs 0 < p < 1 and df >= 1")
    hi = 1.0
    while _gammainc_p(df / 2.0, hi / 2.0) < p:
        hi *= 2.0
    return _bisect(lambda x: _gammainc_p(df / 2.0, x / 2.0), 0.0, hi, p)


def _phi(z: float) -> float:
    return 0.5 * math.erfc(-z / math.sqrt(2.0))


#: Lilliefors' 5 % critical value of the Kolmogorov-Smirnov statistic of a
#: normal with estimated mean and variance (asymptotic, n >= 20 or so).
LILLIEFORS_5PCT = 0.886
#: Confidence the intervals are stated at.
CONFIDENCE = 0.95


def normal_fit(values, censored=()) -> dict:
    """Mean and sigma of ``values`` with confidence intervals, and a check
    of the tail against a normal.

    The mean's interval is Student's t and sigma's the chi-square interval
    of a normal sample.  The tail check counts how far the sample goes in
    sigmas (the probability that a normal sample of this size goes that
    far), how many draws lie beyond the fitted 2 and 3 sigma against the
    normal's expectation, the excess kurtosis with its large-sample standard
    error, and Lilliefors' Kolmogorov-Smirnov statistic against its 5 %
    critical value.  ``censored`` are the positions of draws that reached
    the search limit: each is placed at the limit it crossed, which is
    nearer the mean than its true position, so the sigma over ``values`` and
    those together is a lower bound on the population's sigma, and the
    record says so.  Nothing is dropped silently.
    """
    n = len(values)
    if n < 2 or n + len(censored) < 2:
        return {"n": n, "n_censored": len(censored)}
    mean, sigma = statistics.fmean(values), statistics.stdev(values)
    if sigma == 0.0:
        # every value the same (widths on a 1 ps grid often are): no spread
        # to fit a tail to
        return {
            "n": n,
            "n_censored": len(censored),
            "mean": mean,
            "sigma": 0.0,
            "mean_ci": (mean, mean),
            "sigma_ci": (0.0, 0.0),
            "degenerate": True,
            "tail_normal_at_5pct": None,
        }
    t = t_quantile(0.5 + CONFIDENCE / 2, n - 1)
    chi_lo, chi_hi = chi2_quantile(0.5 - CONFIDENCE / 2, n - 1), chi2_quantile(0.5 + CONFIDENCE / 2, n - 1)
    z = [(x - mean) / sigma for x in values]
    largest = max(abs(x) for x in z)
    p_largest = 1.0 - (2.0 * _phi(largest) - 1.0) ** n
    beyond = {k: sum(1 for x in z if abs(x) > k) for k in (2, 3)}
    expected = {k: n * (1.0 - (2.0 * _phi(k) - 1.0)) for k in (2, 3)}
    m2 = statistics.fmean((x - mean) ** 2 for x in values)
    m4 = statistics.fmean((x - mean) ** 4 for x in values)
    kurtosis = (n - 1) * ((n + 1) * (m4 / m2**2 - 3.0) + 6.0) / ((n - 2) * (n - 3)) if n > 3 else None
    ordered = sorted(z)
    ks = max(
        max(abs((i + 1) / n - _phi(x)), abs(_phi(x) - i / n)) for i, x in enumerate(ordered)
    )
    all_values = list(values) + list(censored)
    out = {
        "n": n,
        "n_censored": len(censored),
        "mean": mean,
        "sigma": sigma,
        "mean_ci": (mean - t * sigma / math.sqrt(n), mean + t * sigma / math.sqrt(n)),
        "sigma_ci": (
            math.sqrt((n - 1) * sigma**2 / chi_hi),
            math.sqrt((n - 1) * sigma**2 / chi_lo),
        ),
        "largest_z": largest,
        "p_largest": p_largest,
        "beyond": beyond,
        "expected_beyond": expected,
        "kurtosis": kurtosis,
        "kurtosis_se": math.sqrt(24.0 / n),
        "ks": ks,
        "ks_critical": LILLIEFORS_5PCT / math.sqrt(n),
    }
    out["tail_normal_at_5pct"] = bool(p_largest >= 0.05 and ks <= out["ks_critical"])
    if censored:
        out["sigma_lower_bound_with_censored"] = statistics.stdev(all_values)
    return out


# --------------------------------------------------------------------------
# the campaign
# --------------------------------------------------------------------------


@dataclass
class Stream:
    """One search and what places its decks."""

    search: WindowSearch
    kind: str  # control | negative | draw
    group: str  # the reference it belongs to
    seed: int | None
    direction: str
    t_data_s: float
    corner: corners.Corner
    mm: dict
    tup: Tuple


def mm_corner(tup: Tuple) -> corners.Corner:
    """The tuple's process corner with its ``*_mismatch`` section loaded."""
    return _corner(tup.corner + sg13g2.MISMATCH_SUFFIX)


def repeat_corner(mm: corners.Corner) -> corners.Corner:
    """The repeat's corner: the same mismatch section, renamed so its decks
    and probes never share an id with the draw's own."""
    return replace(mm, name=f"{mm.name}{REPEAT_SUFFIX}")


def reference_group(kind: str, seed: int | None) -> str:
    if kind == CONTROL:
        return CONTROL
    return {NEGATIVE: "n", DRAW: "d", REPEAT: "r"}[kind] + str(seed)


def reference_jobs(bench, cfg: MismatchConfig, tup: Tuple, seeds, control_seeds, repeat_seeds=()):
    """The control's, the negative control's, every draw's reference deck and
    each repeat's own reference deck of one tuple, each tagged with the group
    its searches read."""
    mm = mm_corner(tup)
    jobs = [
        replace(
            reference_job(bench, tup, corner=_corner(tup.corner), mm=NOMINAL_MM, tag="ctl"),
            group=CONTROL,
        )
    ]
    for k, seed in enumerate(control_seeds, 1):
        jobs.append(
            replace(
                reference_job(
                    bench,
                    tup,
                    corner=replace(mm, name=f"{mm.name}-mm0"),
                    seed=seed,
                    mm=NO_MM,
                    tag=f"n{k:03d}",
                ),
                group=reference_group(NEGATIVE, seed),
            )
        )
    for k, seed in enumerate(seeds, 1):
        jobs.append(
            replace(
                reference_job(bench, tup, corner=mm, seed=seed, mm=DRAW_MM, tag=f"d{k:03d}"),
                group=reference_group(DRAW, seed),
            )
        )
    for k, seed in enumerate(repeat_seeds, 1):
        jobs.append(
            replace(
                reference_job(
                    bench, tup, corner=repeat_corner(mm), seed=seed, mm=DRAW_MM, tag=f"d{k:03d}"
                ),
                group=reference_group(REPEAT, seed),
            )
        )
    return jobs


def search_limit_s(t0_loaded_s: float, neighbour_slew_s: float) -> float:
    """How far from the data edge a probe may go and still capture a value
    attributable to that edge (issue #104): the ring's loaded half-period
    less the slew of the neighbouring edge of the other kind (its falling
    edge for a rising data edge, its rising edge for a falling one).  A
    clock at the limit sits a whole slew from the neighbour's 50 %
    crossing.  The data input buffer switches only when the ring node
    crosses its threshold, within a tenth of the slew of that crossing, so
    the value the latch sees changes no earlier than about 0.9 slews after
    the clock; the latch closes within the first hundred to few hundred
    picoseconds of the clock pin's crossing (every measured setup edge lies
    within 50 ps of it), so it has closed on the intended edge's value by
    then.  Never below zero."""
    return max(0.0, t0_loaded_s / 2.0 - neighbour_slew_s)


def read_draw_reference(outcome, bench, tup: Tuple) -> dict:
    """A reference deck as the searches need it: both data edges, the loaded
    period, the ring checks, the digest of its draw set and how far its
    searches may reach."""
    summary = read_reference(outcome, tup, bench, "up")
    edge_index = bench.sweep["edge_index"]
    if len(summary["falling_edges_s"]) < edge_index:
        raise ApertureError(f"{outcome.job.point.corner_id}: fewer than {edge_index} falling edges")
    c = bench.checks
    period_spread = (summary["t0_max_s"] - summary["t0_min_s"]) / summary["t0_s"]
    devices = outcome.result.draw_set
    return {
        "t_data_s": {
            "up": summary["t_data_s"],
            "down": summary["falling_edges_s"][edge_index - 1],
        },
        "t0_loaded_s": summary["t0_s"],
        "period_spread": period_spread,
        "hold_disturbance_v": summary["hold_disturbance_v"],
        "rise_slew_s": summary["rise_slew_s"],
        "fall_slew_s": summary["fall_slew_s"],
        "search_limit_s": {
            d: search_limit_s(summary["t0_s"], summary["fall_slew_s" if d == "up" else "rise_slew_s"])
            for d in DIRECTIONS
        },
        "checks": {
            "ring_reaches_both_rails": (
                summary["out_min_v"] <= (1 - c["min_ring_amplitude"]) * tup.vdd
                and summary["out_max_v"] >= c["min_ring_amplitude"] * tup.vdd
            ),
            "ring_period_settled": period_spread <= c["max_period_spread"],
            "sampler_holds_between_edges": (
                summary["hold_disturbance_v"] / tup.vdd <= c["max_hold_disturbance"]
            ),
        },
        "digest": draw_digest(devices),
        "n_sampler_cards": len(sampler_cards(devices)),
        "ring_nominal": ring_at_nominal(devices),
        "corner_id": outcome.job.point.corner_id,
    }


def streams_for(bench, cfg: MismatchConfig, tup: Tuple, refs: dict, seeds, control_seeds, repeat_seeds=()):
    """Every search of one tuple, placed by its reference's data edges and
    bounded by its reference's half-period."""
    mm = mm_corner(tup)
    nominal = _corner(tup.corner)
    mm0 = replace(mm, name=f"{mm.name}-mm0")
    repeated = repeat_corner(mm)

    def make(kind, seed, direction, corner, mm_ok):
        group = reference_group(kind, seed)
        lo, hi = cfg.control_windows_s[(tup.name, direction)]
        ref = refs.get(group, {})
        reach = ref.get("search_limit_s", {}).get(direction)
        return Stream(
            WindowSearch(
                new_bit=NEW_BIT[direction],
                control_lo_s=lo,
                control_hi_s=hi,
                prior_s=cfg.prior_s,
                coarse_step_s=cfg.coarse_step_s,
                search_step_s=cfg.search_step_s,
                limit_lo_s=None if reach is None else -reach,
                limit_hi_s=reach,
            ),
            kind,
            group,
            seed,
            direction,
            # a reference that could not be read places nothing: the stream
            # fails below before any of its decks is composed
            ref.get("t_data_s", {direction: 0.0})[direction],
            corner,
            mm_ok,
            tup,
        )

    out = [make(CONTROL, None, d, nominal, NOMINAL_MM) for d in DIRECTIONS]
    for seed in control_seeds:
        out += [make(NEGATIVE, seed, d, mm0, NO_MM) for d in DIRECTIONS]
    for seed in seeds:
        out += [make(DRAW, seed, d, mm, DRAW_MM) for d in DIRECTIONS]
    for seed in repeat_seeds:
        out += [make(REPEAT, seed, d, repeated, DRAW_MM) for d in DIRECTIONS]
    return out


def round_jobs(bench, streams, k: int) -> tuple[list, dict]:
    """The next round's probe decks for every unfinished stream, and which
    stream each deck belongs to, by deck id."""
    jobs, owner = [], {}
    for st in streams:
        offsets = st.search.next_offsets()
        if not offsets:
            continue
        new = sweep_jobs(
            bench,
            st.tup,
            st.direction,
            st.t_data_s,
            offsets,
            f"s{k}",
            corner=st.corner,
            seed=st.seed,
            mm=st.mm,
            retain=False,
        )
        for job in new:
            owner[job.point.corner_id] = st
        jobs += new
    return jobs, owner


def run_campaign(
    sim_dir: Path | None = None,
    workdir: Path | None = None,
    *,
    backend=None,
    max_workers=None,
    tuples=None,
    no_write=False,
    allow_toolchain_drift=False,
    timeout_s=bench_mod.DEFAULT_TIMEOUT_S,
    which=shutil.which,
    pdk_finder=sg13g2.find_sg13g2_pdk,
    osdi_support=None,
    run_point=runner.run_point,
    submitter=None,
    ngspice_version=runner.ngspice_version,
    supersedes="",
    draws: int | None = None,
    max_units_per_job: int | None = None,
    max_concurrent_jobs: int | None = None,
    resume: Path | None = None,
    compare: str | None = None,
) -> dict:
    """Run the mismatch campaign and return its report (see
    :func:`format_campaign`).  ``max_units_per_job`` caps the decks of one
    fleet job, so ``klt sim`` splits a round that would outlive the fleet's
    whole-job ceiling into shards; ``max_concurrent_jobs`` bounds the shards
    in flight at once.  ``resume`` is the scratch workspace of an earlier
    run of this campaign: each round that left a complete report there is
    replayed from it and only the rest run.  ``compare`` is the record id of
    an earlier mismatch campaign whose evidence bundle sits under
    ``corners/``: every search both campaigns resolved is compared with it
    (the same window within the search step, the same draw-set digest) and
    every difference listed."""
    requested = draws

    def tune(bench):
        if max_workers is not None and (
            backend != klt_request.LOCAL_PARALLEL
            or isinstance(max_workers, bool)
            or not isinstance(max_workers, int)
            or max_workers < 1
        ):
            raise BenchError("--max-workers requires --backend local-parallel and a positive integer")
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
        if bench.mismatch is None:
            raise BenchError(f"{bench.source}: the mismatch mode needs a 'mismatch' section")
        if requested is None:
            return bench
        if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
            raise BenchError("--draws must be a positive integer")
        cfg = bench.mismatch
        return replace(
            bench,
            mismatch=replace(
                cfg,
                draws=requested,
                control_draws=min(cfg.control_draws, requested),
                repeat_draws=min(cfg.repeat_draws, requested),
            ),
        )

    run = BenchRun(
        EXPERIMENT,
        sim_dir,
        workdir,
        error=ApertureError,
        run_decks=bench_mod.run_decks,
        timeout_s=timeout_s,
        backend=backend,
        max_workers=max_workers,
        max_units_per_job=max_units_per_job,
        max_concurrent_jobs=max_concurrent_jobs,
        supersedes=supersedes,
        allow_toolchain_drift=allow_toolchain_drift,
        which=which,
        run_point=run_point,
        submitter=submitter,
        resume=resume,
    )
    earlier = None

    def read_comparison(bench):
        nonlocal earlier
        earlier = load_earlier(run.experiment_dir, compare, [t.name for t in bench.tuples])

    if not run.resolve(
        load=bench_mod.load_bench,
        designs=lambda bench: bench.design_netlists,
        tuples=tuples,
        no_write=no_write,
        tune=tune,
        validate=read_comparison if compare is not None else None,
        pdk_finder=pdk_finder,
        osdi_support=osdi_support,
        ngspice_version=ngspice_version,
    ):
        return run.report
    run.report["mode"] = MODE
    bench = run.bench
    cfg = bench.mismatch
    lead, observe = bench.clock["lead_s"], bench.clock["observe_s"]
    seeds = [cfg.base_seed + k for k in range(1, cfg.draws + 1)]
    control_seeds = seeds[: cfg.control_draws]
    repeat_seeds = seeds[: cfg.repeat_draws]
    design_sha = {
        p.relative_to(run.sim_dir.parent).as_posix(): hashlib.sha256(text.encode()).hexdigest()
        for p, text in zip(bench.design_netlists, run.design_texts)
    }
    campaign = {
        "draws_per_tuple": cfg.draws,
        "control_draws_per_tuple": cfg.control_draws,
        "repeat_draws_per_tuple": cfg.repeat_draws,
        "base_seed": cfg.base_seed,
        "seeds": seeds,
        "control_seeds": control_seeds,
        "repeat_seeds": repeat_seeds,
        "prior_s": cfg.prior_s,
        "coarse_step_s": cfg.coarse_step_s,
        "search_step_s": cfg.search_step_s,
        "control_record": cfg.control_record,
        "max_units_per_job": max_units_per_job,
        "max_concurrent_jobs": max_concurrent_jobs,
        "resumed_from": str(run.workspace) if resume is not None else None,
        "replayed_phases": [],
    }

    try:
        # Round 1: every reference deck, which carries the seed acknowledgement
        # and the draw set in its log.
        ref_jobs = [
            j
            for tup in bench.tuples
            for j in reference_jobs(bench, cfg, tup, seeds, control_seeds, repeat_seeds)
        ]
        ref_outcomes = run.phase("reference", ref_jobs)
        refs = {tup.name: {} for tup in bench.tuples}
        ref_failures = {tup.name: [] for tup in bench.tuples}
        retained = []
        for o in ref_outcomes:
            job = o.job
            group, name = job.group, job.tup.name
            if o.result.deck_path and Path(o.result.deck_path).is_file():
                log = Path(o.result.log_path)
                if log.is_file():
                    log.write_text(trim_seed_log(log.read_text()))
                retained.append(o)
            try:
                refs[name][group] = read_draw_reference(o, bench, job.tup)
            except ApertureError as exc:
                ref_failures[name].append(f"{job.point.corner_id}: {exc}")

        streams = [
            st
            for tup in bench.tuples
            for st in streams_for(
                bench, cfg, tup, refs[tup.name], seeds, control_seeds, repeat_seeds
            )
        ]
        # A reference that could not be read leaves its searches unplaced.
        placed = []
        for st in streams:
            if st.group in refs[st.tup.name]:
                placed.append(st)
            else:
                st.search.fail("its reference deck could not be read (see the reference failures)")

        # Round 2 ..: the coarse grid, each widening of a grid that did not
        # bracket, then one halving of every bracket.
        widen = max((st.search.max_widen_rounds() for st in placed), default=0)
        cap = search_round_cap(cfg.coarse_step_s, cfg.search_step_s, widen)
        campaign["search_limit"] = SEARCH_LIMIT_NOTE
        campaign["round_cap"] = cap
        probe_decks = []
        k = 1
        while True:
            jobs, owner = round_jobs(bench, placed, k)
            if not jobs:
                break
            if k > cap:
                for st in placed:
                    if not st.search.done:
                        st.search.fail(f"the search did not converge within {cap} rounds")
                break
            if len(owner) != len(jobs):
                raise ApertureError(f"search round {k}: two probes share a deck id")
            outcomes = run.phase(f"search{k}", jobs)
            for o in outcomes:
                job, st = o.job, owner[o.result.point.corner_id]
                if o.result.status != "ok":
                    st.search.fail(f"a probe deck failed: {job.point.corner_id} is not ok: {o.result.message}")
                    continue
                try:
                    point = read_sweep(o, st.tup, job.direction, None, lead, observe)[0]
                except ApertureError as exc:
                    st.search.fail(f"a probe deck failed: {exc}")
                    continue
                st.search.add(point)
                probe_decks.append(
                    {
                        "tuple": st.tup.name,
                        "kind": st.kind,
                        "seed": st.seed,
                        "direction": st.direction,
                        "digest": draw_digest(o.result.draw_set),
                        "nominal_offset_s": job.offset_s,
                        "corner_id": job.point.corner_id,
                    }
                )
            k += 1
    except (ApertureError, klt_request.KltSimError) as exc:
        return run.aborted(exc)
    if run.drift_refused():
        return run.report
    campaign["probe_decks"] = len(probe_decks)
    campaign["replayed_phases"] = list(run.replayed)
    if earlier is not None:
        campaign["compared_with"] = compare
    results = [
        tuple_result(
            bench, cfg, tup, [s for s in streams if s.tup == tup], refs[tup.name], ref_failures[tup.name],
            probe_decks, seeds, earlier[tup.name] if earlier is not None else None, compare,
        )
        for tup in bench.tuples
    ]
    run.report["tuples"] = results
    run.judge([c for r in results for c in r["checks"]])
    run.report["_outcomes"] = retained
    run.report["_design_sha"] = design_sha
    run.report["_dispatches"] = run.dispatches
    run.report["campaign"] = campaign
    if no_write:
        return run.report

    tb, points, ref_results = (
        (retained[0].job.tb, [o.job.point for o in retained], [o.result for o in retained])
        if retained
        else (ref_jobs[0].tb, [], [])
    )
    pvt = [corners.PvtPoint(mm_corner(tup), tup.temp_c, tup.vdd) for tup in bench.tuples] + [
        corners.PvtPoint(_corner(tup.corner), tup.temp_c, tup.vdd) for tup in bench.tuples
    ]
    evidence_prefix = f"{record_dir(run)}/evidence"
    record = run.build_record(
        tb,
        points,
        ref_results,
        render_campaign(
            design_sha, results, run.dispatches, bench, cfg, campaign, evidence_prefix
        ),
        statistical_convention=STATISTICAL_CONVENTION,
        subset_reason=SUBSET_REASON,
        pvt_points=pvt,
    )
    payload = json.dumps(
        {
            "record_id": run.record_id,
            "mode": MODE,
            "design_sha256": design_sha,
            "criterion": bench_mod.CRITERION,
            "resolution_rule": RESOLUTION_RULE,
            "retention": retention_note(evidence_prefix),
            "campaign": campaign,
            "probe_decks": probe_decks,
            "dispatches": run.dispatches,
            "toolchain": run.toolchain,
            "bench": str(bench.source.relative_to(run.sim_dir.parent)),
            "tuples": results,
        },
        indent=2,
        default=str,
    )
    return run.publish(record, [(run.bundle / "evidence" / EVIDENCE_NAME, payload)])


def tuple_result(
    bench, cfg: MismatchConfig, tup: Tuple, streams, refs, ref_failures, probe_decks, seeds,
    earlier=None, compare: str | None = None,
) -> dict:
    """Everything the record states for one tuple, with its checks (and, when
    ``earlier`` is an earlier record's evidence for this tuple, against it)."""
    by = lambda kind: [st for st in streams if st.kind == kind]  # noqa: E731
    checks = []

    bad_refs = list(ref_failures)
    for ref in refs.values():
        failed = [n for n, ok in ref["checks"].items() if not ok]
        if failed:
            bad_refs.append(f"{ref['corner_id']}: {', '.join(failed)}")
    n_repeats = len(by(REPEAT)) // 2
    kinds = ["one control", "one per negative-control seed", "one per draw"]
    if n_repeats:
        kinds.append(f"one per repeat of the first {n_repeats} seeds")
    checks.append(
        {
            "name": f"references_ok_{tup.name}",
            "pass": not bad_refs
            and len(refs) == 1 + len(by(NEGATIVE)) // 2 + len(by(DRAW)) // 2 + n_repeats,
            "detail": f"{len(refs)} reference decks read ({', '.join(kinds)})"
            + ("" if not bad_refs else "; failed: " + "; ".join(bad_refs[:8])),
        }
    )

    inconsistent, n_checked = [], 0
    for rec in probe_decks:
        if rec["tuple"] != tup.name:
            continue
        if rec["kind"] == CONTROL:
            rec["digest_ok"] = None  # unseeded: nothing is drawn, nothing to compare
            continue
        n_checked += 1
        ref = refs.get(reference_group(rec["kind"], rec["seed"]))
        rec["digest_ok"] = bool(ref) and rec["digest"] == ref["digest"]
        if not rec["digest_ok"]:
            inconsistent.append(rec["corner_id"])
    for group, ref in refs.items():
        if group != CONTROL and ref["n_sampler_cards"] != SAMPLER_DEVICES:
            inconsistent.append(
                f"{ref['corner_id']} lists {ref['n_sampler_cards']} sampler devices, not {SAMPLER_DEVICES}"
            )
    checks.append(
        {
            "name": f"draw_set_consistent_{tup.name}",
            "pass": not inconsistent and n_checked > 0,
            "detail": (
                f"every seeded probe deck ({n_checked}) reports its reference's sampler "
                f"draw-set digest (sha256 over {SAMPLER_DEVICES} device cards)"
                + ("" if not inconsistent else "; differing: " + "; ".join(inconsistent[:8]))
            ),
        }
    )

    seeded_refs = [ref for g, ref in refs.items() if g != CONTROL]
    ring_bad = [ref["corner_id"] for ref in seeded_refs if ref["ring_nominal"] is not True]
    checks.append(
        {
            "name": f"ring_without_mismatch_{tup.name}",
            "pass": bool(seeded_refs) and not ring_bad,
            "detail": (
                f"all {len(seeded_refs)} seeded references list the ring's 20 devices at "
                "delvto = 0 and factuo = 1 (mm_ok = 0 under the mismatch section)"
                if seeded_refs and not ring_bad
                else "a seeded reference lists a drawn or missing ring device: " + "; ".join(ring_bad[:8])
            ),
        }
    )

    control_streams = by(CONTROL)
    control = {st.direction: st.search.result() for st in control_streams}
    matches = all(
        control[d]["resolved"]
        and within_step(
            control[d]["last_clean_capture_offset_s"], cfg.control_windows_s[(tup.name, d)][0], cfg.search_step_s
        )
        and within_step(
            control[d]["first_clean_hold_offset_s"], cfg.control_windows_s[(tup.name, d)][1], cfg.search_step_s
        )
        for d in DIRECTIONS
    )
    checks.append(
        {
            "name": f"control_matches_record_{tup.name}",
            "pass": matches,
            "detail": (
                f"mismatch off, the search finds "
                + ", ".join(_control_text(control[d], cfg, tup, d) for d in DIRECTIONS)
                + f", within the {_ps(cfg.search_step_s)} step"
                if matches
                else "mismatch off, the search did not land on the record: "
                + "; ".join(_control_text(control[d], cfg, tup, d) for d in DIRECTIONS)
            ),
        }
    )

    negative = by(NEGATIVE)
    # An unresolved search carries no window, on either side of the comparison.
    lost_control = [d for d in DIRECTIONS if not control[d]["resolved"]]
    neg_ok = bool(negative) and not lost_control and all(st.search.resolved for st in negative)
    if neg_ok:
        neg_ok = all(
            within_step(st.search.result()[key], control[st.direction][key], cfg.search_step_s)
            for st in negative
            for key in ("last_clean_capture_offset_s", "first_clean_hold_offset_s")
        )
    neg_digests = sorted({refs[reference_group(NEGATIVE, s)]["digest"] for s in {st.seed for st in negative} if reference_group(NEGATIVE, s) in refs})
    neg_ok = neg_ok and len(neg_digests) == 1
    checks.append(
        {
            "name": f"negative_control_no_spread_{tup.name}",
            "pass": neg_ok,
            "detail": (
                f"{len(negative) // 2} seeds with mm_ok = 0 give the control's window within "
                f"{_ps(cfg.search_step_s)} in both directions and one draw-set digest "
                f"(`{neg_digests[0][:16]}`...)"
                if neg_ok
                else (
                    "the mismatch-off control did not resolve ("
                    + "; ".join(f"{d}: {control[d]['failure']}" for d in lost_control)
                    + "), so there is no window to compare with; mm_ok = 0 searches: "
                    if lost_control
                    else "mm_ok = 0 shows a spread or an unresolved search: "
                )
                + "; ".join(_stream_text(st) for st in negative)
            ),
        }
    )

    repeats = _repeats(by, refs, cfg.search_step_s)
    if by(REPEAT):
        bad = [r for r in repeats if not r["reproduced"]]
        checks.append(
            {
                "name": f"repeat_reproduces_window_{tup.name}",
                "pass": bool(repeats) and not bad,
                "detail": (
                    f"{len(repeats)} seed(s) drawn twice give the same window within "
                    f"{_ps(cfg.search_step_s)} and one draw-set digest: "
                    + "; ".join(_repeat_text(r) for r in repeats)
                    if not bad
                    else "a repeat differs from its draw: " + "; ".join(_repeat_text(r) for r in bad)
                ),
            }
        )

    draws = by(DRAW)
    unresolved = [st for st in draws if not st.search.resolved and not st.search.at_limit]
    at_limit = [st for st in draws if st.search.at_limit]
    checks.append(
        {
            "name": f"searches_resolved_{tup.name}",
            "pass": not unresolved,
            "detail": (
                f"{len(draws) - len(unresolved) - len(at_limit)} of {len(draws)} draw searches resolved, "
                f"{len(at_limit)} reached the stated limit"
                + ("" if not unresolved else "; not resolved: " + "; ".join(_stream_text(st) for st in unresolved[:8]))
            ),
        }
    )
    cmp = None
    if earlier is not None:
        cmp = compare_earlier(earlier, draws, refs, cfg.search_step_s)
        checks.append(
            {
                "name": f"reproduces_{compare}_{tup.name}",
                "pass": (
                    cmp["n_earlier_resolved"] > 0
                    and cmp["n_same"] == cmp["n_earlier_resolved"]
                    and not cmp["digests_differ"]
                ),
                "detail": _comparison_detail(cmp, cfg.search_step_s, f"`{compare}`", limit=8),
            }
        )

    per_direction = {}
    for d in DIRECTIONS:
        res = [st for st in draws if st.direction == d and st.search.resolved]
        found = [{"seed": st.seed, **st.search.result()} for st in res]
        limited = [st for st in draws if st.direction == d and st.search.at_limit]
        # Each draw has its own limit (its own loaded half-period and slews),
        # so the tuple states the range over every draw searched.
        reaches = [st.search.limit_hi_s for st in draws if st.direction == d and st.search.limit_hi_s is not None]
        # A draw at the limit crossed one of the grid's ends: its position
        # lies beyond that end, so that end is the nearest it can be.
        censored = [
            st.search.limit_lo_s if "setup edge" in st.search.failure else st.search.limit_hi_s
            for st in limited
        ]
        per_direction[d] = {
            "n_resolved": len(found),
            "n_at_limit": len(limited),
            "n_unresolved": len(draws) // 2 - len(found) - len(limited),
            "search_limit_s": {"min": min(reaches), "max": max(reaches)} if reaches else None,
            "width": spread([r["aperture_s"] for r in found]),
            "centre": spread([r["centre_measured_s"] for r in found]),
            "position_fit": normal_fit([r["centre_measured_s"] for r in found], censored),
            "width_fit": normal_fit([r["aperture_s"] for r in found]),
            "worst": max(found, key=lambda r: (r["aperture_s"], r["centre_s"])) if found else None,
        }

    draw_list = []
    for seed in seeds:
        pair = {st.direction: st.search.result() for st in draws if st.seed == seed}
        ref = refs.get(reference_group(DRAW, seed))
        union = None
        if all(pair.get(d, {}).get("resolved") for d in DIRECTIONS):
            start = min(pair[d]["last_clean_capture_nominal_s"] for d in DIRECTIONS)
            end = max(pair[d]["first_clean_hold_nominal_s"] for d in DIRECTIONS)
            union = {"start_s": start, "end_s": end, "aperture_s": end - start}
        draw_list.append(
            {
                "seed": seed,
                "digest": ref["digest"] if ref else None,
                "t0_loaded_s": ref["t0_loaded_s"] if ref else None,
                "t_data_s": ref["t_data_s"] if ref else None,
                "search_limit_s": {
                    d: next((st.search.limit_hi_s for st in draws if st.seed == seed and st.direction == d), None)
                    for d in DIRECTIONS
                },
                "ring_checks": ref["checks"] if ref else None,
                "up": pair.get("up"),
                "down": pair.get("down"),
                "union": union,
            }
        )
    sized = [
        (d, d["union"], d["t0_loaded_s"] / (2 * d["union"]["aperture_s"]))
        for d in draw_list
        if d["union"] and d["t0_loaded_s"]
    ]
    worst = None
    if sized:
        draw, union, ratio = max(sized, key=lambda x: (x[1]["aperture_s"], -x[2]))
        worst = {
            "seed": draw["seed"],
            "start_s": union["start_s"],
            "end_s": union["end_s"],
            "aperture_s": union["aperture_s"],
            "t0_loaded_s": draw["t0_loaded_s"],
            "ratio": ratio,
            "margin": bench_mod.SIZING_MARGIN,
            "holds": ratio >= bench_mod.SIZING_MARGIN,
        }
    smallest = None
    if sized:
        draw, union, ratio = min(sized, key=lambda x: (x[2], -x[1]["aperture_s"]))
        smallest = {
            "seed": draw["seed"],
            "start_s": union["start_s"],
            "end_s": union["end_s"],
            "aperture_s": union["aperture_s"],
            "t0_loaded_s": draw["t0_loaded_s"],
            "ratio": ratio,
            "margin": bench_mod.SIZING_MARGIN,
            "holds": ratio >= bench_mod.SIZING_MARGIN,
        }
    without = [d for d in draw_list if not d["union"]]
    checks.append(
        {
            "name": f"worst_window_within_sizing_law_{tup.name}",
            "pass": bool(worst and worst["holds"]),
            "detail": (
                f"the widest union window of the campaign is seed {worst['seed']}'s "
                f"[{_ps(worst['start_s'])}, {_ps(worst['end_s'])}], `A_s` {_ps(worst['aperture_s'], 2)}, "
                f"at that draw's own loaded `T_0` {_ps(worst['t0_loaded_s'], 2)}: `T_0` / (2 `A_s`) = "
                f"{worst['ratio']:.2f} against margin {worst['margin']:g}"
                if worst
                else "no draw resolved both directions, so there is no union window"
            ),
        }
    )

    return {
        "tuple": tup.name,
        "corner": tup.corner,
        "mismatch_section": mm_corner(tup).sections[0],
        "temp_c": tup.temp_c,
        "vdd": tup.vdd,
        "control": {
            "reference": refs.get(CONTROL),
            "windows": control,
            "record": cfg.control_record,
            "record_windows_s": {d: list(cfg.control_windows_s[(tup.name, d)]) for d in DIRECTIONS},
        },
        "negative_control": {
            "seeds": sorted({st.seed for st in negative}),
            "digests": neg_digests,
            "windows": [_stream_record(st) for st in negative],
        },
        "repeats": repeats,
        "comparison": cmp,
        "summary": {
            "per_direction": per_direction,
            "worst_union": worst,
            "smallest_margin": smallest,
            "n_draws": len(seeds),
            "n_without_window": len(without),
            "without_window": [
                {"seed": d["seed"], "up": _short_outcome(d["up"]), "down": _short_outcome(d["down"])}
                for d in without
            ],
        },
        "draws": draw_list,
        "checks": checks,
    }


def _short_outcome(r) -> dict:
    """A search's outcome without its probes."""
    if not r:
        return None
    return {k: v for k, v in r.items() if k not in ("probes", "coarse_grid_s")}


def load_earlier(experiment_dir: Path, record_id: str, tuples: list[str]) -> dict:
    """Read the comparison inputs for every selected tuple before running any decks."""
    if not record_id or Path(record_id).name != record_id or record_id == "..":
        raise BenchError(f"--compare-record: expected a record id, got {record_id!r}")
    path = experiment_dir / "corners" / record_id / "evidence" / EVIDENCE_NAME
    source = f"--compare-record {record_id}: {path}"
    try:
        evidence = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BenchError(f"{source}: evidence file not found") from exc
    except OSError as exc:
        raise BenchError(f"{source}: cannot read evidence: {exc}") from exc
    except ValueError as exc:
        raise BenchError(f"{source}: invalid JSON: {exc}") from exc
    if not isinstance(evidence, dict) or evidence.get("mode") != MODE:
        raise BenchError(f"{source}: not a mismatch record")
    if evidence.get("record_id") != record_id:
        raise BenchError(f"{source}: evidence names a different record id: {evidence.get('record_id')!r}")
    if not isinstance(evidence.get("tuples"), list):
        raise BenchError(f"{source}: expected an array of tuples")

    selected = {}
    for row in evidence["tuples"]:
        name = row.get("tuple") if isinstance(row, dict) else None
        if not isinstance(name, str):
            raise BenchError(f"{source}: expected a named tuple")
        if name in tuples:
            if name in selected:
                raise BenchError(f"{source}: duplicate tuple {name}")
            selected[name] = _earlier_searches(row.get("draws"), f"{source}: {name}")
    missing = [name for name in tuples if name not in selected]
    if missing:
        raise BenchError(f"{source}: missing tuple evidence for {', '.join(missing)}")
    return selected


def _earlier_searches(draws, source: str) -> dict:
    """Index just the digest and measured window that a comparison consumes."""
    if not isinstance(draws, list):
        raise BenchError(f"{source}: expected an array of draws")
    searches = {}
    for draw in draws:
        seed = draw.get("seed") if isinstance(draw, dict) else None
        if type(seed) is not int:
            raise BenchError(f"{source}: expected a draw with an integer seed")
        digest = draw.get("digest")
        for direction in DIRECTIONS:
            key = (seed, direction)
            where = f"{source}: seed {seed} {direction}"
            if key in searches:
                raise BenchError(f"{where}: duplicate draw")
            if direction not in draw:
                raise BenchError(f"{where}: missing search outcome")
            result = draw[direction]
            window = None
            if result is not None:
                if not isinstance(result, dict) or not isinstance(result.get("resolved"), bool):
                    raise BenchError(f"{where}: invalid search outcome")
                if result["resolved"]:
                    window = [result.get("last_clean_capture_offset_s"), result.get("first_clean_hold_offset_s")]
                    if not all(type(v) in (int, float) and math.isfinite(v) for v in window):
                        raise BenchError(f"{where}: resolved search lacks finite window bounds")
                    if not isinstance(digest, str) or not digest:
                        raise BenchError(f"{where}: resolved search lacks a draw-set digest")
            searches[key] = (digest, window)
    return searches


def compare_earlier(earlier: dict, draws, refs: dict, step_s: float) -> dict:
    """This campaign's draw searches against an earlier record's: the
    window of each search both resolved (within ``step_s``), the digest of
    each draw both listed, the searches resolved there but not here, and the
    ones not resolved there that resolve here."""
    same, differing, digests_differ, now_unresolved, now_resolved = 0, [], [], [], []
    n_earlier = 0
    for st in draws:
        digest, was = earlier.get((st.seed, st.direction), (None, None))
        now = refs.get(reference_group(DRAW, st.seed), {}).get("digest")
        if digest and digest != now:
            digests_differ.append((st.seed, st.direction))
        if was is None:
            if st.search.resolved:
                now_resolved.append((st.seed, st.direction))
            continue
        n_earlier += 1
        if not st.search.resolved:
            now_unresolved.append((st.seed, st.direction))
            continue
        s = st.search.result()
        is_now = [s["last_clean_capture_offset_s"], s["first_clean_hold_offset_s"]]
        if not all(within_step(a, b, step_s) for a, b in zip(was, is_now)):
            differing.append({"seed": st.seed, "direction": st.direction, "earlier": was, "now": is_now})
        elif digest == now:
            same += 1
    return {
        "n_earlier_resolved": n_earlier,
        "n_same": same,
        "differing": differing,
        "digests_differ": digests_differ,
        "now_unresolved": now_unresolved,
        "now_resolved": now_resolved,
    }


def _comparison_detail(cmp: dict, step_s: float, baseline: str, limit: int | None = None) -> str:
    n = cmp["n_earlier_resolved"]
    if n:
        summary = (
            f"{n} searches resolved in {baseline}: {cmp['n_same']} give the same "
            f"window within {_ps(step_s)} and the same draw-set digest"
        )
    else:
        summary = f"no resolved search in {baseline} for the selected seeds"
    parts = [summary]
    if cmp["differing"]:
        windows = (
            f"seed {x['seed']} {x['direction']} [{_ps(x['earlier'][0], 2)}, {_ps(x['earlier'][1], 2)}] "
            f"then [{_ps(x['now'][0], 2)}, {_ps(x['now'][1], 2)}]" for x in cmp["differing"][:limit]
        )
        parts.append(f"{len(cmp['differing'])} differ: " + "; ".join(windows))
    for pairs, label in (
        (cmp["digests_differ"], "digests differ"),
        (cmp["now_unresolved"], "resolved there, not here"),
        (cmp["now_resolved"], "not resolved there resolve here"),
    ):
        if pairs:
            searches = "; ".join(f"seed {seed} {direction}" for seed, direction in pairs[:limit])
            parts.append(f"{len(pairs)} {label}: {searches}")
    return "; ".join(parts)


def _control_text(r: dict, cfg: MismatchConfig, tup: Tuple, direction: str) -> str:
    lo, hi = cfg.control_windows_s[(tup.name, direction)]
    found = (
        f"[{_ps(r['last_clean_capture_offset_s'], 2)}, {_ps(r['first_clean_hold_offset_s'], 2)}]"
        if r["resolved"]
        else f"not resolved ({r['failure']})"
    )
    return f"{direction} {found} against `{cfg.control_record}` [{_ps(lo, 2)}, {_ps(hi, 2)}]"


def _repeats(by, refs: dict, step_s: float) -> list[dict]:
    """Each repeated seed's two searches side by side: the draw's own and the
    repeat's, with whether the repeat gave the same window (within one step)
    and the same draw set."""
    out = []
    for seed in sorted({st.seed for st in by(REPEAT)}):
        own = {st.direction: st.search.result() for st in by(DRAW) if st.seed == seed}
        again = {st.direction: st.search.result() for st in by(REPEAT) if st.seed == seed}
        draw_ref = refs.get(reference_group(DRAW, seed))
        ref = refs.get(reference_group(REPEAT, seed))
        same_digest = bool(draw_ref and ref) and draw_ref["digest"] == ref["digest"]
        directions = {}
        for d in DIRECTIONS:
            a, b = own.get(d), again.get(d)
            # a repeat that reaches the limit reproduces its draw when the
            # draw reached the same limit at the same edge
            same_limit = bool(a and b and a.get("at_limit") and b.get("at_limit") and a["failure"] == b["failure"])
            same = (
                same_limit
                or bool(
                    a
                    and b
                    and a["resolved"]
                    and b["resolved"]
                    and within_step(a["last_clean_capture_offset_s"], b["last_clean_capture_offset_s"], step_s)
                    and within_step(a["first_clean_hold_offset_s"], b["first_clean_hold_offset_s"], step_s)
                )
            )
            directions[d] = {"draw": a, "repeat": b, "same_window": same}
        out.append(
            {
                "seed": seed,
                "digest": ref["digest"] if ref else None,
                "same_digest": same_digest,
                "t_data_s": {
                    "draw": draw_ref["t_data_s"] if draw_ref else None,
                    "repeat": ref["t_data_s"] if ref else None,
                },
                "directions": directions,
                "reproduced": same_digest and all(x["same_window"] for x in directions.values()),
            }
        )
    return out


def _repeat_text(r: dict) -> str:
    if not r["same_digest"]:
        return f"seed {r['seed']}: the repeat's draw-set digest differs from the draw's"
    parts = []
    for d in DIRECTIONS:
        x = r["directions"][d]
        parts.append(
            f"{d} {_search_text(x['draw'])} then {_search_text(x['repeat'])}"
            + ("" if x["same_window"] else " (differs)")
        )
    return f"seed {r['seed']} `{(r['digest'] or '')[:16]}`: " + "; ".join(parts)


def _search_text(r) -> str:
    """A search's window, or why it did not resolve."""
    if not r:
        return "not run"
    return _window_cell(r) if r["resolved"] else f"not resolved: {r['failure']}"


def _stream_text(st: Stream) -> str:
    r = st.search.result()
    found = (
        f"[{_ps(r['last_clean_capture_offset_s'], 2)}, {_ps(r['first_clean_hold_offset_s'], 2)}]"
        if r["resolved"]
        else f"not resolved: {r['failure']}"
    )
    return f"seed {st.seed} {st.direction} {found}"


def _stream_record(st: Stream) -> dict:
    return {"seed": st.seed, "direction": st.direction, **st.search.result()}


# --------------------------------------------------------------------------
# the record
# --------------------------------------------------------------------------


def _ps(value, digits: int = 1) -> str:
    return "n/a" if value is None else f"{value * 1e12:.{digits}f} ps"


def _limit_range(limit: dict) -> str:
    """A tuple's per-draw search limits: one figure when they all print alike,
    else the range over draws."""
    lo, hi = _ps(limit["min"], 0), _ps(limit["max"], 0)
    return lo if lo == hi else f"{lo} to {hi} (over draws)"


def _jobs_text(campaign: dict) -> str:
    """How the rounds were sized to the fleet's whole-job ceiling."""
    cap = campaign.get("max_units_per_job")
    if not cap:
        return (
            "no job cap: each round is one `klt sim` job, so no round may outlive "
            "the fleet's whole-job ceiling"
        )
    text = (
        f"each round's deck list is split by `klt sim` into balanced batch jobs of "
        f"at most {cap} decks (a round that fits is one job), so no job needs to "
        "outlive the fleet's whole-job ceiling"
    )
    if campaign.get("max_concurrent_jobs"):
        text += f"; at most {campaign['max_concurrent_jobs']} shards in flight at once"
    return text


def _stats(s: dict, key: str, digits: int = 2) -> str:
    return f"{s[key] * 1e12:.{digits}f} ps" if s.get("n") else "n/a"


def _window_cell(r) -> str:
    """``[last clean capture, first clean hold]``; a union window's keys are
    ``start_s`` / ``end_s``."""
    if not r:
        return "n/a"
    if "start_s" in r:
        return f"[{_ps(r['start_s'])}, {_ps(r['end_s'])}]"
    if not r["resolved"]:
        return "not resolved"
    return f"[{_ps(r['last_clean_capture_offset_s'], 2)}, {_ps(r['first_clean_hold_offset_s'], 2)}]"


def record_dir(run: BenchRun) -> str:
    """The reserved bundle relative to the experiment directory, as the
    record names it (``corners/<record id>``)."""
    return run.bundle.relative_to(run.experiment_dir).as_posix()


def render_campaign(
    design_sha, results, dispatches, bench, cfg: MismatchConfig, campaign, evidence_prefix: str = "evidence"
) -> list[str]:
    """The mismatch record's evidence as Markdown lines."""
    from . import HARNESS_VERSION

    lines = [
        "**CHARACTERIZATION, not acceptance.** How the local mismatch of the "
        "candidate sampler's own devices moves its resolution window at the fixed "
        "tuples (spec open item 2; issue #68). " + SCOPE_NOTE,
        "",
        "- **Design**: "
        + " and ".join(f"`{rel}`, sha256 `{sha}`" for rel, sha in design_sha.items())
        + " -- the candidate sampler cell and the five-stage series-starved ring "
        "whose output node drives it",
        f"- **Harness**: v{HARNESS_VERSION}; bench `sim/sampler-aperture/testbench/bench.json`, "
        "mismatch mode (`python3 -m harness.sampler_aperture --mismatch`)",
        "- **Devices that carry mismatch**: the sampler's 28 `sg13_lv` devices "
        "(`mm_ok = 1`, the PDK's default) under the `mos_<corner>_mismatch` section "
        "named per tuple below; the ring's 20 devices sit in every deck with "
        "`mm_ok = 0` and stay nominal (their listed cards show `delvto = 0`, "
        "`factuo = 1`), so the headline spread is the sampler's alone, not the ring's "
        "that drives it",
        f"- **Draws**: {campaign['draws_per_tuple']} per tuple, seed = {campaign['base_seed']} + k "
        f"for k = 1 .. {campaign['draws_per_tuple']} (stated before the run); the negative "
        "control re-runs the first "
        f"{campaign['control_draws_per_tuple']} seeds with `mm_ok = 0` on every device",
        f"- **Recorded repeat**: "
        + (
            f"the first {campaign['repeat_draws_per_tuple']} seeds are drawn a second time, each "
            "from a second reference deck of the same seed and section; a repeat must give its "
            "draw's window within the search step and the same draw-set digest (the `mm_ok = 0` "
            "negative control cannot show this: nothing is drawn there)"
            if campaign.get("repeat_draws_per_tuple")
            else "none configured (`mismatch.repeat_draws` is 0), so the record does not show "
            "that a seed replays"
        ),
        "- **Statistical convention**: " + STATISTICAL_CONVENTION,
        f"- **Search**: a bracketing search per draw and data direction on a "
        f"{_ps(cfg.search_step_s, 0)} grid: one round at {_ps(cfg.coarse_step_s, 0)} from "
        f"{_ps(cfg.prior_s, 0)} below the control record's last clean capture to at least "
        f"{_ps(cfg.prior_s, 0)} above its first clean hold, then one halving of each edge's "
        f"bracket per round until both are one step wide. The control record is "
        f"`{cfg.control_record}`; its windows are where every search starts. A search "
        "that does not bracket follows the window (issue #104): " + SEARCH_LIMIT_NOTE
        + f". At most {campaign.get('round_cap')} rounds per search (the coarse round, each widening, each halving)",
        "- **Resolution rule**: " + RESOLUTION_RULE,
        "- **Offsets**: ``t_data - t_clk``, each probe deck's own measured 50 % crossings; "
        "every probe of a draw is placed by that draw's own reference deck's data edge "
        "(the ring and cell without a sampling edge, seeded with the draw), so a draw "
        "whose load moves the ring's edge is measured against the edge it actually saw",
        "- **Fit and tail check**: " + FIT_NOTE,
        "- **Retention**: " + retention_note(evidence_prefix),
        "- **Where each round ran**: " + phase_lines(dispatches),
        f"- **Probe decks**: {campaign['probe_decks']}",
        "- **Fleet jobs**: " + _jobs_text(campaign),
    ]
    if campaign.get("resumed_from"):
        lines.append(
            "- **Resumed**: "
            + replayed_lines(campaign.get("replayed_phases"), campaign["resumed_from"])
        )
    if campaign.get("compared_with"):
        lines.append(
            f"- **Compared with**: `{campaign['compared_with']}` for "
            + ", ".join(f"`{r['tuple']}`" for r in results)
            + ". Searches are matched by seed and direction."
        )
    lines += [
        f"- **Noise**: {bench_mod.NOISE_NOTE}",
        f"- **Scope**: {SUBSET_REASON}.",
        "",
        "### Campaign summary",
        "",
        "| Tuple | section | draws | control vs record (ps) | `up` width min / median / max (ps) | "
        "`up` centre min / max (ps) | `down` width min / median / max (ps) | `down` centre min / max (ps) | "
        "worst union `A_s` (ps) | worst seed | smallest `T_0` / (2 `A_s`) | vs margin 1.5 | "
        "search limit (ps) | at limit | not resolved |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        lines.append(_campaign_row(r, cfg))
    lines += [
        "",
        "Window width is ``first clean hold - last clean capture`` on the search grid "
        "(an upper bound within one step); the centre is their midpoint, measured. The "
        "statistics cover resolved draws; searches that reached the stated limit are "
        "counted and listed per tuple below, and so is any search that ended any other "
        "way; none is dropped. The widest union window is the widest span from the "
        "earliest last clean capture to the latest first clean hold over both "
        "directions of one draw, and the smallest sizing margin the smallest "
        "`T_0` / (2 `A_s`) over the draws, each at its own loaded period; both cover "
        "the draws that resolved in both directions only, and say nothing about a "
        "draw with no window.",
        "",
    ]
    for r in results:
        lines += _tuple_lines(r, cfg)
    lines += ["### Checks", ""]
    for c in (y for x in results for y in x["checks"]):
        lines.append(f"- {'PASS' if c['pass'] else '**FAIL**'} `{c['name']}`: {c['detail']}")
    lines.append("")
    return lines


def _widths(s: dict) -> str:
    w = s["width"]
    return (
        f"{_stats(w, 'min')} / {_stats(w, 'median')} / {_stats(w, 'max')}" if w.get("n") else "n/a"
    )


def _centres(s: dict) -> str:
    c = s["centre"]
    return f"{_stats(c, 'min')} / {_stats(c, 'max')}" if c.get("n") else "n/a"


def _campaign_row(r: dict, cfg: MismatchConfig) -> str:
    s, ctl, worst = r["summary"], r["control"]["windows"], r["summary"]["worst_union"]
    smallest = s["smallest_margin"]
    control_text = "; ".join(_control_text(ctl[d], cfg, _plain(r), d) for d in DIRECTIONS)
    limits = [s["per_direction"][d]["search_limit_s"] for d in DIRECTIONS]
    limits = [x["max"] for x in limits if x]
    cells = [
        f"`{r['corner']}` / {r['temp_c']:g} C / {r['vdd']:.2f} V",
        f"`{r['mismatch_section']}`",
        str(s["n_draws"]),
        control_text,
        _widths(s["per_direction"]["up"]),
        _centres(s["per_direction"]["up"]),
        _widths(s["per_direction"]["down"]),
        _centres(s["per_direction"]["down"]),
        _ps(worst["aperture_s"], 2) if worst else "n/a",
        str(worst["seed"]) if worst else "n/a",
        f"{smallest['ratio']:.2f}" if smallest else "n/a",
        ("**holds**" if smallest["holds"] else "**fails**") if smallest else "n/a",
        _ps(max(limits), 0) if limits else "n/a",
        str(sum(s["per_direction"][d]["n_at_limit"] for d in DIRECTIONS)),
        str(sum(s["per_direction"][d]["n_unresolved"] for d in DIRECTIONS)),
    ]
    return "| " + " | ".join(cells) + " |"


def _plain(r: dict) -> Tuple:
    """The tuple a result describes, as :func:`_control_text` reads it."""
    return Tuple(r["tuple"], r["corner"], r["temp_c"], r["vdd"], 0.0)


def _fit_line(name: str, f: dict) -> str:
    """``name: mean a ps (95 % CI l to u), sigma s ps (95 % CI l to u)``."""
    if not f or not f.get("n"):
        return f"{name}: n/a (fewer than two resolved draws)"
    if f.get("degenerate"):
        return f"{name} mean {_ps(f['mean'])}, sigma 0 (every resolved draw the same)"
    m, (ml, mh), s, (sl, sh) = f["mean"], f["mean_ci"], f["sigma"], f["sigma_ci"]
    return (
        f"{name} mean {_ps(m)} (95 % CI {_ps(ml)} to {_ps(mh)}), sigma {_ps(s)} "
        f"(95 % CI {_ps(sl)} to {_ps(sh)})"
    )


def _tail_line(f: dict) -> str:
    if not f or not f.get("n"):
        return "n/a"
    if f.get("degenerate"):
        return "every resolved draw at the same position; no tail to check"
    b, e = f["beyond"], f["expected_beyond"]
    text = (
        f"largest |z| {f['largest_z']:.2f}, which a normal sample of {f['n']} reaches with "
        f"probability {f['p_largest']:.2f}; beyond the fitted 2 sigma {b[2]} draws against "
        f"{e[2]:.1f} expected, beyond 3 sigma {b[3]} against {e[3]:.1f}; excess kurtosis "
    )
    text += "n/a" if f["kurtosis"] is None else f"{f['kurtosis']:+.2f} against a standard error {f['kurtosis_se']:.2f}"
    text += (
        f"; Lilliefors D {f['ks']:.3f} against {f['ks_critical']:.3f} at 5 %: the tail is "
        + ("consistent with" if f["tail_normal_at_5pct"] else "**heavier than")
        + " a normal's at 5 %"
    )
    if f.get("sigma_lower_bound_with_censored") is not None:
        text += (
            f"; with the {f['n_censored']} draw(s) at the limit placed at the limit, sigma "
            f"is at least {_ps(f['sigma_lower_bound_with_censored'])}"
        )
    return text


def _widened_by(r) -> float:
    """How far a search's grid reached beyond its coarse grid, on the side
    it widened (the larger side when it widened both)."""
    below = r["coarse_grid_s"][0] - (r["grid_lo_s"] if r["grid_lo_s"] is not None else r["coarse_grid_s"][0])
    above = (r["grid_hi_s"] if r["grid_hi_s"] is not None else r["coarse_grid_s"][-1]) - r["coarse_grid_s"][-1]
    return max(below, above, 0.0)


def _outcome_text(r) -> str:
    """A search's outcome for the per-draw table."""
    if r is None:
        return "n/a"
    if r["resolved"]:
        return _window_cell(r)
    if r.get("at_limit"):
        return f"at limit ({'setup' if 'setup edge' in r['failure'] else 'hold'} edge beyond {_ps(r['limit_lo_s'] if 'setup edge' in r['failure'] else r['limit_hi_s'], 0)})"
    return "not resolved"


def _tuple_lines(r: dict, cfg: MismatchConfig) -> list[str]:
    s, ctl, neg = r["summary"], r["control"], r["negative_control"]
    out = [
        f"### Tuple `{r['tuple']}`: `{r['corner']}` / {r['temp_c']:g} C / {r['vdd']:.2f} V "
        f"(section `{r['mismatch_section']}`)",
        "",
    ]
    ref = ctl["reference"]
    found = "; ".join(_control_text(ctl["windows"][d], cfg, _plain(r), d) for d in DIRECTIONS)
    out.append(
        "- **Control reference** (mismatch off): "
        + (
            f"loaded `T_0` {_ps(ref['t0_loaded_s'], 3)}, data edges "
            + ", ".join(f"{d} {_ps(ref['t_data_s'][d], 3)}" for d in DIRECTIONS)
            + " after start-up, the ring's configured edge of each kind; "
            if ref
            else "not read; "
        )
        + found
    )
    out.append(
        f"- **Negative control** (`mm_ok = 0`, seeds {', '.join(map(str, neg['seeds']))}): "
        f"{len(neg['digests'])} draw-set digest"
        + ("s" if len(neg["digests"]) != 1 else "")
        + " across the seeds"
        + (f" (`{neg['digests'][0][:16]}`...)" if neg["digests"] else "")
        + "; " + "; ".join(
            f"seed {w['seed']} {w['direction']} {_window_cell(w)}"
            if w["resolved"]
            else f"seed {w['seed']} {w['direction']} not resolved: {w['failure']}"
            for w in neg["windows"]
        )
    )
    out.append(
        "- **Recorded repeat** (the same seed drawn twice): "
        + (
            "; ".join(_repeat_text(x) for x in r["repeats"])
            if r["repeats"]
            else "none configured"
        )
    )
    limits = {d: s["per_direction"][d]["search_limit_s"] for d in DIRECTIONS}
    out.append(
        "- **Search limit**: "
        + (
            "each draw's own loaded half-period less the slew of its neighbouring ring edge of the other kind, "
            + ", ".join(
                f"`{d}` window positions searched within {_limit_range(x)} of the data edge"
                for d, x in limits.items()
                if x
            )
            if any(limits.values())
            else "none (every search stayed inside its coarse grid)"
        )
    )
    for d in DIRECTIONS:
        x = s["per_direction"][d]
        w, c = x["width"], x["centre"]
        if w.get("n"):
            out.append(
                f"- **Spread `{d}`** over {w['n']} resolved draws ({x['n_at_limit']} at the limit, "
                f"{x['n_unresolved']} not resolved): width {_stats(w, 'min')} to "
                f"{_stats(w, 'max')} (median {_stats(w, 'median')}, span {_stats(w, 'span')}); "
                f"centre {_stats(c, 'min')} to {_stats(c, 'max')} (median {_stats(c, 'median')}, "
                f"span {_stats(c, 'span')}); the widest is seed {x['worst']['seed']}: "
                f"{_window_cell(x['worst'])}, nominal clock-to-Q "
                f"{_ps(x['worst']['nominal_clk_to_q_s'], 0)} against a limit of "
                f"{_ps(x['worst']['clk_to_q_limit_s'], 0)}"
            )
            out.append(f"- **Fit `{d}`**: " + _fit_line("position", x["position_fit"]) + "; " + _fit_line("width", x["width_fit"]))
            out.append(f"- **Tail `{d}`** (position): " + _tail_line(x["position_fit"]))
        else:
            out.append(f"- **Spread `{d}`**: no draw resolved")
    limited = [
        f"seed {d['seed']} {direction}: {d[direction]['failure']}"
        for d in r["draws"]
        for direction in DIRECTIONS
        if d[direction] is not None and d[direction].get("at_limit")
    ]
    out.append(
        "- **At the search limit** (counted, not dropped; no window): "
        + ("; ".join(limited) if limited else "none")
    )
    un = [
        f"seed {d['seed']} {direction}: {d[direction]['failure']}"
        for d in r["draws"]
        for direction in DIRECTIONS
        if d[direction] is not None and not d[direction]["resolved"] and not d[direction].get("at_limit")
    ]
    out.append(
        "- **Not resolved** (counted, not dropped): " + ("; ".join(un) if un else "none")
    )
    widened = [
        f"seed {d['seed']} {direction} by {_ps(_widened_by(d[direction]), 0)}"
        for d in r["draws"]
        for direction in DIRECTIONS
        if d[direction] is not None and d[direction].get("widening_rounds")
    ]
    out.append(
        f"- **Followed past the coarse grid**: {len(widened)} search(es)"
        + (": " + "; ".join(widened[:12]) if widened else "")
    )
    worst, smallest = s["worst_union"], s["smallest_margin"]
    out.append(
        "- **Sizing law over the draws**: "
        + (
            f"the widest union window is seed {worst['seed']}'s [{_ps(worst['start_s'])}, {_ps(worst['end_s'])}] "
            f"(`A_s` {_ps(worst['aperture_s'], 2)}, `T_0` / (2 `A_s`) = {worst['ratio']:.2f}); the smallest "
            f"margin is seed {smallest['seed']}'s ({_ps(smallest['aperture_s'], 2)}, at its own loaded "
            f"`T_0` {_ps(smallest['t0_loaded_s'], 2)}: `T_0` / (2 `A_s`) = {smallest['ratio']:.2f}) against "
            f"margin {smallest['margin']:g}, so the law {'holds' if smallest['holds'] else 'fails'} at every "
            f"draw with a window. {s['n_without_window']} draw(s) have no window"
            + (
                " (" + ", ".join(f"{x['seed']}" for x in s["without_window"]) + ")"
                if s["n_without_window"]
                else ""
            )
            + ": the widest window and the smallest margin do not cover them"
            if worst and smallest
            else "no draw resolved both directions, so there is no union window"
        )
    )
    cmp = r.get("comparison")
    if cmp is not None:
        detail = _comparison_detail(cmp, cfg.search_step_s, "the earlier record")
        out.append(f"- **Against the earlier record**: {detail}")
    out += [
        "",
        "| seed | draw-set digest | loaded `T_0` (ps) | window `up` (ps) | `A_s` `up` | "
        "window `down` (ps) | `A_s` `down` | union window (ps) | `A_s` union | `T_0` / (2 `A_s`) | probes | widened |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for d in r["draws"]:
        up, dn, u = d["up"], d["down"], d["union"]
        ratio = d["t0_loaded_s"] / (2 * u["aperture_s"]) if u and d["t0_loaded_s"] else None
        out.append(
            f"| {d['seed']} | `{(d['digest'] or '')[:16]}` | {_ps(d['t0_loaded_s'], 2)} | "
            f"{_outcome_text(up)} | {_ps(up['aperture_s'], 0) if up and up['resolved'] else 'n/a'} | "
            f"{_outcome_text(dn)} | {_ps(dn['aperture_s'], 0) if dn and dn['resolved'] else 'n/a'} | "
            f"{_window_cell(u) if u else 'n/a'} | "
            f"{_ps(u['aperture_s'], 2) if u else 'n/a'} | "
            f"{f'{ratio:.2f}' if ratio is not None else 'n/a'} | "
            f"{(up['n_probes'] if up else 0) + (dn['n_probes'] if dn else 0)} | "
            f"{up['widening_rounds'] if up else 0} / {dn['widening_rounds'] if dn else 0} |"
        )
    out.append("")
    return out


def format_campaign(report: dict) -> str:
    lines = [f"== sg13g2-trng sampler-aperture bench, mismatch mode ({report['experiment']}) =="]
    if "reason" in report:
        lines.append(f"ERROR: {report['reason']}")
    elif "skipped" in report:
        lines.append(f"SKIP: {report['skipped']}")
    else:
        lines.append(f"PDK: {report['pdk']['variant']} {report['pdk']['version']}")
        lines.append(f"ngspice: {report['ngspice']}")
        if "scratch_workspace" in report:
            lines.append(f"scratch workspace: {report['scratch_workspace']}")
        if report.get("resumed_from"):
            lines.append(
                f"resumed from: {report['resumed_from']} (replayed: "
                + ", ".join(report.get("campaign", {}).get("replayed_phases") or ["none"])
                + ")"
            )
        c = report.get("campaign", {})
        lines.append(
            f"  draws per tuple {c.get('draws_per_tuple')}, base seed {c.get('base_seed')}, "
            f"probe decks {c.get('probe_decks')}"
        )
        for r in report.get("tuples", []):
            if "checks" not in r:
                continue
            s = r["summary"]["per_direction"]
            lines.append(
                f"  {r['tuple']:<16} "
                + "  ".join(
                    f"{d}: width {_stats(s[d]['width'], 'min')}..{_stats(s[d]['width'], 'max')} "
                    f"(n={s[d]['width'].get('n', 0)}, at limit {s[d]['n_at_limit']})" for d in DIRECTIONS
                )
            )
            for d in DIRECTIONS:
                f = s[d]["position_fit"]
                if f.get("n"):
                    lines.append(
                        f"  {r['tuple']:<16} {d}: position sigma {_ps(f['sigma'])} "
                        f"(95 % CI {_ps(f['sigma_ci'][0])} to {_ps(f['sigma_ci'][1])})"
                    )
        for c in report.get("checks", []):
            lines.append(f"  {'PASS' if c['pass'] else 'FAIL'}  {c['name']}: {c['detail']}")
        if report.get("record"):
            lines.append(f"record: {report['record']} ({report['status']})")
    lines.append(f"RESULT: {report['status'].upper()}")
    return "\n".join(lines)

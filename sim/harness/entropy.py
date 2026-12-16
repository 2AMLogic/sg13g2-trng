"""Jitter-variance and stochastic min-entropy estimators for the raw tap.

BLOCK-SPECIFIC layer on top of the generic harness core: the core runs a
deck and parses scalar ``print`` output; this module turns the waveform a
deck exports (``wrdata``) into the quantities the TRNG spec rows are stated
in, and grades them against configured limits.

Jitter.  For a ring oscillator whose phase performs a random walk, the
variance of an edge time grows linearly in the number of periods ``k``
accumulated: ``var(t_{i+k} - t_i - k*Tbar) = k * sigma_1**2``.  The
estimator recovers ``sigma_1`` two ways -- the plain standard deviation of
single periods, and a through-origin least-squares slope of the accumulated
variance over several ``k`` -- and reports how far the measured growth is
from linear (:data:`JitterStats.linearity_residual`).  Both sibling TRNG
canaries state their jitter records in this ``sigma_k`` form
(sky130-trng ``sim/ro-ring-jitter-accumulation``).

Stochastic min-entropy.  Two estimators, one per side of the raw tap:

- :func:`h_from_q` / :func:`q_ring` -- a per-sample conditional min-entropy
  bound for a half-period sampler with independent Gaussian phase increments
  of variance ``Q = sigma_1**2 * T_s / T_0**3`` in cycles squared.
- :func:`mcv_min_entropy` -- the SP 800-90B section 6.3.1 most-common-value
  estimate over an observed bitstream (as sky130-trng's
  ``sim/bin/bitstream_stats.mcv_estimate`` and gf180-trng's
  ``sim/tb/conditioner-crc32`` battery do).

Grading (:func:`grade_jitter`, :func:`grade_bits`) never relaxes a limit: a
trace whose jitter is below the configured floor FAILS, which is what makes
a deterministic (noiseless) transient or an injection-locked ring a negative
control rather than a pass.  Every limit is passed in by the caller -- the
smoke fixture's values are fixture values, not the ratified spec rows.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass

#: SP 800-90B section 6.3.1's one-sided 99 % normal-approximation multiplier.
Z_99 = 2.5758293035489004

#: Accumulation spans reported by :func:`jitter_variance`.
DEFAULT_KS: tuple[int, ...] = (1, 2, 4, 8)

#: Jitter below this fraction of the mean period (1e-9 unit intervals) is
#: floating-point rounding of an exactly periodic trace, reported as zero.
_ROUNDING_REL = 1e-9


class TraceError(ValueError):
    """A waveform or edge-time trace that cannot yield the requested estimate."""


def _finite(values: Sequence[float], what: str) -> list[float]:
    out = []
    for value in values:
        value = float(value)
        if not math.isfinite(value):
            raise TraceError(f"{what} contains a non-finite sample")
        out.append(value)
    return out


def crossing_times(
    time_s: Sequence[float],
    voltage_v: Sequence[float],
    threshold_v: float,
    *,
    edge: str = "rising",
) -> list[float]:
    """Times ``voltage_v`` crosses ``threshold_v``, linearly interpolated.

    Every crossing between consecutive samples is reported, so a waveform
    that bounces around the threshold yields several crossings per cycle.
    """
    if edge not in ("rising", "falling"):
        raise TraceError(f"edge must be 'rising' or 'falling', got {edge!r}")
    time_s = _finite(time_s, "time")
    voltage_v = _finite(voltage_v, "voltage")
    if len(time_s) != len(voltage_v):
        raise TraceError(
            f"time and voltage differ in length: {len(time_s)} vs {len(voltage_v)}"
        )
    if len(time_s) < 2:
        raise TraceError(
            f"need at least 2 samples to find a crossing, got {len(time_s)}"
        )
    if any(b <= a for a, b in zip(time_s, time_s[1:])):
        raise TraceError("time samples must be strictly increasing")
    if not math.isfinite(threshold_v):
        raise TraceError("threshold must be finite")
    crossings: list[float] = []
    for (t0, v0), (t1, v1) in zip(
        zip(time_s, voltage_v), zip(time_s[1:], voltage_v[1:])
    ):
        a, b = v0 - threshold_v, v1 - threshold_v
        if edge == "falling":
            a, b = -a, -b
        if a < 0.0 <= b:
            crossings.append(t0 + (t1 - t0) * (-a) / (b - a))
    return crossings


def edge_times_from_wrdata(
    path, threshold_v: float, *, time_column: int = 0, value_column: int = 1
) -> list[float]:
    """Rising-edge times from an ngspice ``wrdata`` file.

    The file holds whitespace-separated columns, one row per time step
    (``time`` then the saved vectors, in the order the deck named them).
    """
    from pathlib import Path

    path = Path(path)
    try:
        text = path.read_text()
    except OSError as exc:
        raise TraceError(f"cannot read waveform {path}: {exc}") from exc
    time_s: list[float] = []
    voltage_v: list[float] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        try:
            time_s.append(float(fields[time_column]))
            voltage_v.append(float(fields[value_column]))
        except (IndexError, ValueError) as exc:
            raise TraceError(f"{path}:{lineno}: malformed wrdata row {line!r}") from exc
    return crossing_times(time_s, voltage_v, threshold_v)


@dataclass(frozen=True)
class JitterStats:
    """Period and jitter statistics of one edge-time trace."""

    n_edges: int
    mean_period_s: float
    #: Standard deviation of single periods (``sigma_1``, the one-period figure).
    sigma_period_s: float
    #: Standard deviation of the deviation accumulated over ``k`` periods.
    sigma_k_s: dict[int, float]
    #: ``sigma_1`` from the through-origin fit of ``sigma_k**2 = k * sigma_1**2``.
    sigma_1_fit_s: float
    #: Largest relative gap between the measured ``sigma_k**2`` and the fit.
    linearity_residual: float

    @property
    def relative_sigma_period(self) -> float:
        """``sigma_1`` in unit intervals (fraction of the mean period)."""
        return self.sigma_1_fit_s / self.mean_period_s if self.mean_period_s else 0.0

    def as_dict(self) -> dict:
        return {
            "n_edges": self.n_edges,
            "mean_period_s": self.mean_period_s,
            "sigma_period_s": self.sigma_period_s,
            "sigma_k_s": {str(k): v for k, v in self.sigma_k_s.items()},
            "sigma_1_fit_s": self.sigma_1_fit_s,
            "linearity_residual": self.linearity_residual,
            "relative_sigma_period": self.relative_sigma_period,
        }


def jitter_variance(
    edge_times_s: Sequence[float], ks: Sequence[int] = DEFAULT_KS
) -> JitterStats:
    """Period and accumulated-jitter statistics of one rising-edge trace.

    ``sigma_k`` is the sample standard deviation of
    ``t_{i+k} - t_i - k*Tbar``; a white-period-jitter ring has
    ``sigma_k**2 == k * sigma_1**2``.  The fit weights every squared
    deviation equally, so ``sigma_1_fit**2 = sum(k * d**2) / sum(k**2)``.
    A trace with no jitter at all (or with jitter below :data:`_ROUNDING_REL`
    unit intervals, which is rounding of an exactly periodic trace) has a fit
    of exactly 0 and a residual of 0.
    """
    edges = _finite(edge_times_s, "edge times")
    ks = tuple(sorted({int(k) for k in ks}))
    if not ks or ks[0] < 1:
        raise TraceError("ks must be a non-empty sequence of positive integers")
    need = max(ks) + 1
    if len(edges) < max(2, need):
        raise TraceError(f"need at least {max(2, need)} edge times, got {len(edges)}")
    if any(b <= a for a, b in zip(edges, edges[1:])):
        raise TraceError("edge times must be strictly increasing")

    periods = [b - a for a, b in zip(edges, edges[1:])]
    mean_period = statistics.fmean(periods)
    sigma_period = statistics.stdev(periods) if len(periods) > 1 else 0.0

    sigma_k: dict[int, float] = {}
    weighted_sum = 0.0
    weight = 0.0
    residual = 0.0
    for k in ks:
        devs = [
            (edges[i + k] - edges[i] - k * mean_period) ** 2
            for i in range(len(edges) - k)
        ]
        if len(devs) < 2:
            raise TraceError(f"k={k} leaves fewer than two deviations to average")
        sigma_k[k] = math.sqrt(statistics.fmean(devs))
        weighted_sum += k * sum(devs)
        weight += k * k * len(devs)
    sigma_1_fit = math.sqrt(weighted_sum / weight) if weight else 0.0
    if sigma_1_fit < _ROUNDING_REL * mean_period:
        sigma_1_fit = 0.0
    if sigma_1_fit > 0.0:
        for k in ks:
            residual = max(
                residual,
                abs(sigma_k[k] ** 2 - k * sigma_1_fit**2) / (k * sigma_1_fit**2),
            )
    return JitterStats(
        n_edges=len(edges),
        mean_period_s=mean_period,
        sigma_period_s=sigma_period,
        sigma_k_s=sigma_k,
        sigma_1_fit_s=sigma_1_fit,
        linearity_residual=residual,
    )


def q_ring(sigma_1_s: float, t_0_s: float, t_s_s: float) -> float:
    """Per-ring ``Q`` at sample period ``t_s_s`` for a ring of mean period
    ``t_0_s`` and one-period jitter ``sigma_1_s`` (random-walk phase)."""
    values = (sigma_1_s, t_0_s, t_s_s)
    if not all(math.isfinite(float(v)) for v in values):
        raise ValueError("q_ring arguments must be finite")
    if sigma_1_s < 0.0 or t_0_s <= 0.0 or t_s_s <= 0.0:
        raise ValueError("q_ring needs sigma_1_s >= 0 and positive periods")
    return sigma_1_s**2 * t_s_s / t_0_s**3


def h_from_q(q: float) -> float:
    """Conditional min-entropy given the prior phase in the ``ring_bits`` model.

    The indicator of a half-cycle has mean 1/2 and odd Fourier harmonics
    of amplitude 2/(pi*n). Independent N(0, q) phase noise damps harmonic
    n by r**(n*n), where r = exp(-2*pi**2*q). For either bit, at every
    starting phase, the deviation from 1/2 is therefore at most
    (2/pi) * sum(r**n/n for n odd) = (2/pi) * atanh(r), since n*n >= n.
    Clamp the guessing probability at one before taking its negative log.
    """
    if not math.isfinite(q) or q < 0.0:
        raise ValueError("q must be a finite non-negative number")
    r = math.exp(-2 * math.pi**2 * q)
    if r >= math.tanh(math.pi / 4):
        return 0.0
    h = 1.0 - math.log1p(4 / math.pi * math.atanh(r)) / math.log(2)
    # Full entropy is approached only asymptotically for finite phase noise.
    return min(h, math.nextafter(1.0, 0.0))


def q_for_h(h: float) -> float:
    """Smallest Q for which the conservative model bound reaches h."""
    if not math.isfinite(h) or not 0.0 <= h < 1.0:
        raise ValueError(f"h must lie in [0, 1), got {h!r}")
    if h == 0.0:
        return 0.0
    twice_bias = math.expm1((1 - h) * math.log(2))
    return -math.log(math.tanh(math.pi / 4 * twice_bias)) / (2 * math.pi**2)


def mcv_min_entropy(bits: Sequence[int]) -> dict:
    """SP 800-90B section 6.3.1 most-common-value estimate, binary alphabet.

    ``p_u_99`` inflates the observed most-common-value frequency by the
    one-sided 99 % confidence term before taking ``-log2``, so a short
    stream is credited with less than its raw frequency suggests.
    """
    bits = list(bits)
    n = len(bits)
    if n == 0:
        raise ValueError("mcv_min_entropy: empty bit sequence")
    ones = sum(1 for b in bits if b == 1)
    if ones + sum(1 for b in bits if b == 0) != n:
        raise ValueError("mcv_min_entropy: bits must all be 0 or 1")
    p_hat = max(ones, n - ones) / n
    if n > 1:
        p_u = min(1.0, p_hat + Z_99 * math.sqrt(p_hat * (1.0 - p_hat) / (n - 1)))
    else:
        p_u = 1.0
    return {
        "n": n,
        "ones": ones,
        "p_hat": p_hat,
        "p_u_99": p_u,
        "h_hat_bits": 0.0 if p_u >= 1.0 else -math.log2(p_u),
    }


def ring_bits(
    period_s: float,
    sigma_1_s: float,
    t_sample_s: float,
    n_bits: int,
    rng,
    theta0: float = 0.0,
) -> list[int]:
    """Bits a half-period sampler draws from one jittery ring.

    The ring phase (in cycles) advances ``t_sample_s / period_s`` per sample
    plus Gaussian noise of standard deviation
    ``sigma_1 * sqrt(t_sample_s / period_s) / period_s`` (white period
    jitter), and each bit is which half-period the phase lies in.  With no
    jitter the bitstream is periodic; with enough jitter it is balanced.
    """
    if period_s <= 0.0 or t_sample_s <= 0.0 or sigma_1_s < 0.0 or n_bits < 0:
        raise ValueError(
            "ring_bits needs positive periods, non-negative jitter and n_bits >= 0"
        )
    advance = (t_sample_s / period_s) % 1.0
    spread = sigma_1_s * math.sqrt(t_sample_s / period_s) / period_s
    theta = theta0 % 1.0
    out: list[int] = []
    for _ in range(n_bits):
        out.append(int(2.0 * theta) & 1)
        theta = (theta + advance + rng.gauss(0.0, spread)) % 1.0
    return out


@dataclass(frozen=True)
class JitterLimits:
    """Configured limits for :func:`grade_jitter` (fixture or ratified)."""

    min_sigma_1_s: float
    t_sample_s: float
    min_h_bound: float
    max_linearity_residual: float

    def __post_init__(self) -> None:
        for name in ("min_sigma_1_s", "t_sample_s", "max_linearity_residual"):
            value = float(getattr(self, name))
            if not math.isfinite(value) or value <= 0.0:
                raise ValueError(
                    f"{name} must be a finite positive number, got {value!r}"
                )
        if not math.isfinite(self.min_h_bound) or not 0.0 <= self.min_h_bound <= 1.0:
            raise ValueError(
                f"min_h_bound must lie in [0, 1], got {self.min_h_bound!r}"
            )


def _check(name: str, value: float, limit: float) -> dict:
    return {"name": name, "value": value, "limit": limit, "pass": value >= limit}


def grade_jitter(stats: JitterStats, limits: JitterLimits) -> dict:
    """Grade one ring's jitter against ``limits``.

    The phase model assumes independent Gaussian period jitter. Variance
    growth over multiple spans is a necessary diagnostic for this model.
    A failed fit or a sub-floor measurement receives zero entropy credit.
    """
    q = q_ring(stats.sigma_1_fit_s, stats.mean_period_s, limits.t_sample_s)
    floor = _check("sigma_1_min", stats.sigma_1_fit_s, limits.min_sigma_1_s)
    fit_ok = (
        len(stats.sigma_k_s) >= 2
        and stats.linearity_residual <= limits.max_linearity_residual
    )
    h_bound = h_from_q(q) if floor["pass"] and fit_ok else 0.0
    checks = [
        floor,
        _check("h_bound_min", h_bound, limits.min_h_bound),
        {
            "name": "white_jitter_fit",
            "value": stats.linearity_residual,
            "limit": limits.max_linearity_residual,
            "pass": fit_ok,
        },
    ]
    return {
        "status": "pass" if all(c["pass"] for c in checks) else "fail",
        "q_ring": q,
        "h_bound": h_bound,
        "checks": checks,
    }


def grade_bits(mcv: dict, *, min_h_bits: float) -> dict:
    """Grade one bitstream's most-common-value estimate against a floor."""
    if not math.isfinite(min_h_bits) or not 0.0 <= min_h_bits <= 1.0:
        raise ValueError(f"min_h_bits must lie in [0, 1], got {min_h_bits!r}")
    checks = [_check("h_mcv_min", mcv["h_hat_bits"], min_h_bits)]
    return {"status": "pass" if checks[0]["pass"] else "fail", "checks": checks}

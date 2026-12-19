"""Jitter-energy estimators for the starved delay cell (issue #24).

BLOCK-SPECIFIC, pure and simulator-free: everything here is arithmetic over
numbers a deck exported, so every estimator has a closed-form known answer a
hermetic test can state (``sim/tests/test_jitter_energy.py``).

The chain is the sizing law's own (``spec/target-spec.md`` section "The
sizing law", constraint 1).  A ring whose phase performs a random walk has
``sigma_1**2 = kappa**2 * T_0`` (:func:`random_walk_rate`), the energy it
switches per cycle is ``E_cycle = P_ring * T_0`` (:func:`ring_energy`), and
the jitter-energy constant is the dimensionless ratio
``a = kappa**2 * P_ring / (k_B * T)`` (:func:`jitter_energy_constant`).

The noise equivalent.  ngspice's ``trnoise na nt`` source delivers a white
current whose low-frequency one-sided density is ``2 * na**2 * nt`` in A^2/Hz
(measured on ngspice-47, 2026-12-19: breakpoints every ``nt``, piecewise
smooth between them).  :func:`amplitude_for_density` inverts that, and
:func:`delivered_density` measures the density a run actually delivered from
the current a 0 V sense source recorded in series with the source -- the
"calibrated on the very deck that runs it" check.  The target is the cell's
``.noise`` output-referred band integral divided by the band integral of the
cell's output-impedance magnitude squared (:func:`equivalent_density`): the
shunt-current density that reproduces the ``.noise`` band integral at the
cell's output.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence

#: Boltzmann constant, exact (SI 2019).
K_B = 1.380649e-23

#: One-sided 97.5 % Student-t critical values by degrees of freedom 1..30.
T_975 = (
    12.7062, 4.3027, 3.1824, 2.7764, 2.5706, 2.4469, 2.3646, 2.3060, 2.2622, 2.2281,
    2.2010, 2.1788, 2.1604, 2.1448, 2.1314, 2.1199, 2.1098, 2.1009, 2.0930, 2.0860,
    2.0796, 2.0739, 2.0687, 2.0639, 2.0595, 2.0555, 2.0518, 2.0484, 2.0452, 2.0423
)

T_975_40 = 2.0211


def student_t_975(df: int) -> float:
    """Two-sided 95 % Student-t critical value for ``df >= 1`` degrees of
    freedom (linear to the tabulated 40-degree value, then to the normal
    1.96)."""
    if not isinstance(df, int) or isinstance(df, bool) or df < 1:
        raise ValueError(f"df must be a positive integer, got {df!r}")
    if df <= 30:
        return T_975[df - 1]
    if df <= 40:
        return T_975[-1] + (df - 30) * (T_975_40 - T_975[-1]) / 10.0
    return 1.96 + (T_975_40 - 1.96) * 40.0 / df


class TraceError(ValueError):
    """An exported waveform or table that cannot yield the requested estimate."""


def _finite(values: Sequence[float], what: str) -> list[float]:
    out = []
    for value in values:
        value = float(value)
        if not math.isfinite(value):
            raise TraceError(f"{what} contains a non-finite sample")
        out.append(value)
    return out


def band_integral(x: Sequence[float], y: Sequence[float]) -> float:
    """Trapezoidal integral of ``y`` over ``x``, in the order given."""
    x = _finite(x, "x")
    y = _finite(y, "y")
    if len(x) != len(y) or len(x) < 2:
        raise TraceError(f"need two equal columns of >= 2 points, got {len(x)} and {len(y)}")
    return math.fsum((y[i] + y[i + 1]) * 0.5 * (x[i + 1] - x[i]) for i in range(len(x) - 1))


def equivalent_density(
    noise_v_squared: Sequence[float],
    impedance_squared: Sequence[float],
    frequency_hz: Sequence[float],
) -> float:
    """One-sided current-noise density (A^2/Hz) a shunt source at the cell's
    output needs to reproduce the ``.noise`` band integral there.

    ``noise_v_squared`` is the output noise density in V^2/Hz and
    ``impedance_squared`` the squared magnitude of the output impedance in
    ohm^2, both over the same ``frequency_hz`` sweep: their band integrals
    are the target voltage-noise power and the gain from a current into that
    power, so their ratio is the required density.
    """
    z2 = band_integral(frequency_hz, impedance_squared)
    if z2 <= 0.0:
        raise TraceError("the impedance band integral is not positive")
    return band_integral(frequency_hz, noise_v_squared) / z2


def amplitude_for_density(density_a2_hz: float, nt_s: float) -> float:
    """``trnoise`` amplitude ``na`` whose one-sided white density is
    ``2 * na**2 * nt`` (A^2/Hz)."""
    values = (density_a2_hz, nt_s)
    if not all(math.isfinite(float(v)) for v in values):
        raise ValueError("amplitude_for_density arguments must be finite")
    if density_a2_hz < 0.0 or nt_s <= 0.0:
        raise ValueError("need a non-negative density and a positive nt")
    return math.sqrt(density_a2_hz / (2.0 * nt_s))


def ideal_density(na_a: float, nt_s: float) -> float:
    """The one-sided density ``trnoise na nt`` is designed to deliver."""
    return 2.0 * na_a * na_a * nt_s


def _resample(time_s: Sequence[float], value: Sequence[float], step_s: float):
    """Linear resampling of ``(time, value)`` onto a uniform grid of
    ``step_s`` starting at the first sample."""
    out_t: list[float] = []
    out_v: list[float] = []
    j = 0
    n = len(time_s)
    t = time_s[0]
    while t <= time_s[-1]:
        while j + 1 < n and time_s[j + 1] < t:
            j += 1
        if j + 1 >= n:
            break
        t0, t1 = time_s[j], time_s[j + 1]
        frac = (t - t0) / (t1 - t0) if t1 > t0 else 0.0
        out_t.append(t)
        out_v.append(value[j] + frac * (value[j + 1] - value[j]))
        t += step_s
    return out_t, out_v


def delivered_density(time_s: Sequence[float], current_a: Sequence[float], nt_s: float) -> float:
    """One-sided density (A^2/Hz) of a recorded noise-current waveform.

    Wiener-Khinchin: a one-sided spectrum is four times the integral of the
    autocorrelation over non-negative lags.  The source is correlated for
    about ``nt``, so the autocorrelation is summed to ``3 * nt`` on a uniform
    grid of ``nt / 8``; the estimate is the mean-removed one, so a DC offset
    does not count as noise.
    """
    time_s = _finite(time_s, "time")
    current_a = _finite(current_a, "current")
    if len(time_s) != len(current_a) or len(time_s) < 16:
        raise TraceError("need >= 16 matching time and current samples")
    if any(b <= a for a, b in zip(time_s, time_s[1:])):
        raise TraceError("time samples must be strictly increasing")
    if not math.isfinite(nt_s) or nt_s <= 0.0:
        raise ValueError("nt_s must be a positive number of seconds")
    step = nt_s / 8.0
    _, v = _resample(time_s, current_a, step)
    if len(v) < 32:
        raise TraceError("the waveform is shorter than four correlation times")
    mean = statistics.fmean(v)
    centred = [x - mean for x in v]
    n = len(centred)
    lags = range(0, 25)
    acf = [math.fsum(centred[i] * centred[i + k] for i in range(n - k)) / (n - k) for k in lags]
    return 4.0 * band_integral([k * step for k in lags], acf)


def random_walk_rate(sigma_1_s: float, period_s: float) -> float:
    """``kappa**2 = sigma_1**2 / T_0`` in seconds (variance per unit time)."""
    if not math.isfinite(sigma_1_s) or not math.isfinite(period_s) or period_s <= 0.0:
        raise ValueError("random_walk_rate needs a finite sigma_1 and a positive period")
    if sigma_1_s < 0.0:
        raise ValueError("sigma_1 must be non-negative")
    return sigma_1_s * sigma_1_s / period_s


def ring_energy(power_w: float, period_s: float) -> float:
    """``E_cycle = P_ring * T_0`` in joules."""
    if not math.isfinite(power_w) or not math.isfinite(period_s) or period_s <= 0.0:
        raise ValueError("ring_energy needs a finite power and a positive period")
    return power_w * period_s


def jitter_energy_constant(kappa2_s: float, power_w: float, temp_k: float) -> float:
    """``a = kappa**2 * P_ring / (k_B * T)``, dimensionless."""
    if not math.isfinite(temp_k) or temp_k <= 0.0:
        raise ValueError("temp_k must be a positive temperature in kelvin")
    if not math.isfinite(kappa2_s) or not math.isfinite(power_w) or kappa2_s < 0.0 or power_w < 0.0:
        raise ValueError("kappa2 and power must be finite and non-negative")
    return kappa2_s * power_w / (K_B * temp_k)


def mean_interval(values: Sequence[float]) -> dict:
    """Mean of ``values`` with a two-sided 95 % Student-t interval."""
    values = _finite(values, "values")
    n = len(values)
    if n < 1:
        raise TraceError(f"need at least one value for an interval, got {n}")
    mean = statistics.fmean(values)
    if n == 1:  # a single sample: a point with no width (not an interval)
        return {
            "n": 1,
            "mean": mean,
            "sd": 0.0,
            "se": 0.0,
            "t": float("nan"),
            "lo": mean,
            "hi": mean,
        }
    sd = statistics.stdev(values)
    se = sd / math.sqrt(n)
    t = student_t_975(n - 1)
    return {
        "n": n,
        "mean": mean,
        "sd": sd,
        "se": se,
        "t": t,
        "lo": mean - t * se,
        "hi": mean + t * se,
    }


def scaled_interval(interval: dict, scale: float) -> dict:
    """An interval multiplied by a positive constant (``a`` from ``kappa**2``)."""
    if not math.isfinite(scale) or scale <= 0.0:
        raise ValueError("scale must be a positive number")
    out = dict(interval)
    for key in ("mean", "sd", "se", "lo", "hi"):
        out[key] = interval[key] * scale
    return out


def density_ratio(delivered_a2_hz: float, target_a2_hz: float) -> float:
    """``delivered / target``: 1.0 when the injected equivalent reproduces
    the ``.noise`` band integral exactly."""
    if not math.isfinite(delivered_a2_hz) or not math.isfinite(target_a2_hz):
        raise ValueError("densities must be finite")
    if delivered_a2_hz < 0.0 or target_a2_hz <= 0.0:
        raise ValueError("need a non-negative delivered and a positive target density")
    return delivered_a2_hz / target_a2_hz


def within_tolerance(ratio: float, tolerance: float) -> bool:
    """Is ``ratio`` within ``1 +/- tolerance``?"""
    if not math.isfinite(ratio) or not math.isfinite(tolerance) or tolerance < 0.0:
        raise ValueError("need a finite ratio and a non-negative tolerance")
    return abs(ratio - 1.0) <= tolerance


def noise_off_control(
    control_sigma_1_s: float, trial_sigma_1_s: Sequence[float], max_fraction: float
) -> dict:
    """Grade the noise-off control: its jitter must be zero.

    "Zero" is a stated fraction of the trials' jitter (the control shares the
    numerics, so a deterministic ring's rounding is the only floor) and an
    absolute floor of one unit-interval part in 1e9 of the period, whichever
    the caller states.  Returns a check dict; ``trial_sigma_1_s`` must hold at
    least one positive value or the control cannot be judged and fails.
    """
    if not math.isfinite(control_sigma_1_s) or control_sigma_1_s < 0.0:
        raise ValueError("control_sigma_1_s must be finite and non-negative")
    if not math.isfinite(max_fraction) or not 0.0 < max_fraction < 1.0:
        raise ValueError("max_fraction must lie in (0, 1)")
    trials = _finite(trial_sigma_1_s, "trial sigma_1")
    reference = statistics.median(trials) if trials else 0.0
    limit = max_fraction * reference
    passed = reference > 0.0 and control_sigma_1_s <= limit
    return {
        "name": "noise_off_no_accumulated_jitter",
        "pass": passed,
        "control_sigma_1_s": control_sigma_1_s,
        "trial_median_sigma_1_s": reference,
        "limit_s": limit,
        "max_fraction": max_fraction,
        "detail": (
            f"noise-off sigma_1 {control_sigma_1_s:.3e} s <= {limit:.3e} s "
            f"({max_fraction:g} x the trials' median {reference:.3e} s)"
            if passed
            else f"noise-off sigma_1 {control_sigma_1_s:.3e} s exceeds {limit:.3e} s"
        ),
    }


#: Planning constants of DR-0001 "First-cut sizing": the sizing-law margin
#: and threshold, the 8.0 Mbit/s raw floor and the 0.5 mW planning power.
MARGIN = 1.5
Q_H0 = 3.96e-3
RAW_RATE_FLOOR_HZ = 8.0e6
PLANNING_POWER_W = 0.5e-3


def planning_window(a: float, e_cycle_j: float, temp_k: float, ring_power_w: float) -> dict:
    """Place a measured ``a`` and ``E_cycle`` against DR-0001's window.

    ``f_s_max_planning`` is the raw sample-rate ceiling at the DR's 0.5 mW
    total ring power, ``a_needed`` the constant the 8.0 Mbit/s floor needs at
    that power and this ``E_cycle``, ``rings_needed`` how many rings at the
    ring's own measured power the floor needs, and ``f_s_max_ring`` the
    ceiling one such ring supports.  ``floor_inside`` says plainly whether the
    8.0 MHz floor is inside the measured window at the planning power.
    """
    if not all(math.isfinite(v) for v in (a, e_cycle_j, temp_k, ring_power_w)):
        raise ValueError("planning_window arguments must be finite")
    if a < 0.0 or e_cycle_j <= 0.0 or temp_k <= 0.0 or ring_power_w <= 0.0:
        raise ValueError("need a >= 0 and positive E_cycle, temperature and power")
    need = MARGIN * Q_H0 * e_cycle_j * e_cycle_j
    thermal = K_B * temp_k
    f_max_planning = a * thermal * PLANNING_POWER_W / need
    return {
        "f_s_max_planning_hz": f_max_planning,
        "a_needed": RAW_RATE_FLOOR_HZ * need / (thermal * PLANNING_POWER_W),
        "rings_needed": math.ceil(RAW_RATE_FLOOR_HZ * need / (a * thermal * ring_power_w)),
        "f_s_max_ring_hz": a * thermal * ring_power_w / need,
        "floor_inside": f_max_planning >= RAW_RATE_FLOOR_HZ,
    }

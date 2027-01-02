#!/usr/bin/env python3
"""Hermetic tests for the jitter-energy bench (issue #24).

``harness.jitter`` (the estimators) and ``harness.jitter_energy`` (the deck
composition, calibration, routing, analysis and record) are exercised on
synthetic data with known answers, a fake PDK, an injected simulator and an
injected fleet: no ngspice, no ``klt``, no PDK install and no network.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import random
import re
import shutil
import sys
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

SIM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SIM_DIR))
sys.path.append(str(Path(__file__).resolve().parent))

import _fake_pdk  # noqa: E402

import harness.jitter as jit  # noqa: E402
import harness.jitter_energy as bench_mod  # noqa: E402
import harness.runner as runner  # noqa: E402
import harness.report as report_mod  # noqa: E402
import harness.synthetic as synthetic  # noqa: E402
from harness import klt_request, ring_start, strict_json  # noqa: E402

BENCH_PATH = SIM_DIR / bench_mod.EXPERIMENT / "testbench" / bench_mod.BENCH_FILENAME
S1 = 8.0e-25  # A^2/Hz, a synthetic target density
NT = 2e-12
VDD = 1.2


def _grid(f1: float, f2: float, per_decade: int = 100) -> list[float]:
    n = int(round(math.log10(f2 / f1) * per_decade)) + 1
    return [f1 * 10 ** (k / per_decade) for k in range(n)]


def _z2(f: float) -> float:
    return (4e5) ** 2 / (1.0 + (f / 3e8) ** 2)


def _noise_text(f1=1e6, f2=5e9) -> str:
    # ngspice-47 layout: scale, scale, scale, amplitude density (V/sqrt(Hz)).
    return "".join(
        f"{f:.10e} {f:.10e} {f:.10e} {math.sqrt(S1 * _z2(f)):.10e}\n" for f in _grid(f1, f2)
    )


def _ac_text(f1=1e6, f2=5e9) -> str:
    out = []
    for k, f in enumerate(_grid(f1, f2)):
        # A slightly different grid, as the real .ac sweep lands.
        g = f * (1 + 4e-5 * k / 100)
        out.append(
            f"{g:.10e} {g:.10e} 0.0000000000e+00 {g:.10e} {-math.sqrt(_z2(f)):.10e} 0.0000000000e+00\n"
        )
    return "".join(out)


def _wave_text(edges, period, vdd, ramp=2e-11) -> str:
    """A piecewise-linear ring waveform whose rising crossings at ``vdd/2``
    are exactly ``edges`` (symmetric ramps)."""
    lines = [f"{edges[0] - period:.9e} 0.0000000000e+00\n"]
    for e in edges:
        half = e + period / 2
        lines += [
            f"{e - ramp:.9e} 0.0000000000e+00\n",
            f"{e + ramp:.9e} {vdd:.9e}\n",
            f"{half - ramp:.9e} {vdd:.9e}\n",
            f"{half + ramp:.9e} 0.0000000000e+00\n",
        ]
    return "".join(lines)


def _ring_wave(edges, period, vdd, lead=()):
    """Time and voltage of a piecewise-linear ring whose rising crossings at
    ``vdd/2`` are ``edges``; ``lead`` is a (time, voltage) prefix, the level
    the output follows while the supply ramps."""
    time, voltage = zip(*lead) if lead else ([], [])
    time, voltage = list(time), list(voltage)
    time.append(edges[0] - period)
    voltage.append(0.0)
    ramp = 2e-11
    for e in edges:
        half = e + period / 2
        time += [e - ramp, e + ramp, half - ramp, half + ramp]
        voltage += [0.0, vdd, vdd, 0.0]
    return time, voltage


STARTED = {
    "started": True,
    "rail_to_rail": True,
    "n_edges": 41,
    "first_edge_s": 7e-9,
    "period_s": 1.011e-9,
    "high_fraction": 1.073,
    "low_fraction": -0.048,
    "error": None,
}
STUCK = {
    "started": False,
    "rail_to_rail": False,
    "n_edges": 0,
    "first_edge_s": None,
    "period_s": None,
    "high_fraction": 0.58,
    "low_fraction": 0.52,
    "error": None,
}
FAILED = {**STUCK, "error": "ngspice exited 1"}
STARTUP = {"startup-noise": STARTED, "startup-quiet": STUCK}


def _sense_text(sigma, start, stop, step=0.5e-12, seed=5, nodes=5) -> str:
    rng = random.Random(seed)
    lines, t, i = [], start, 0
    while t <= stop:
        if i % 4 == 0:
            values = [rng.gauss(0.0, sigma) for _ in range(nodes)]
        lines.append(
            f"{t:.9e} {values[0]:.9e}" + "".join(f" {t:.9e} {v:.9e}" for v in values[1:]) + "\n"
        )
        t += step
        i += 1
    return "".join(lines)


def _result(tb, staged: runner.StagedDeck, outputs: dict[str, str]) -> runner.PointResult:
    for name, text in outputs.items():
        (staged.workdir / name).write_text(text)
    staged.log_path.write_text("fake log\n")
    values = {
        "i_supply_a": 9.3e-6,
        "vout_max_v": 1.29 * staged.point.vdd / VDD,
        "vout_min_v": -0.05,
        "noise_total_v": 1.0e-2,
    }
    return runner.PointResult(
        point=staged.point,
        status="ok",
        measurements={name: values[name] for name in tb.measure},
        **staged.refs,
    )


def _fake_run_point(sigma_1, period=1.01e-9, sense_sigma=None):
    """A ``run_point`` that stages the deck as the runner does and answers
    every declared output from a synthetic model."""

    def run_point(
        tb, pdk, point, workdir, timeout_s=None, num_threads=None, extra_subckts=None, seed=None,
        *, freeze_fragment=False,
    ):
        staged = runner.stage_point(
            tb, pdk, point, workdir, num_threads=num_threads, extra_subckts=extra_subckts,
            seed=seed, freeze_fragment=freeze_fragment,
        )
        outputs = {}
        for analysis in tb.analyses:
            fields = analysis.split()
            if fields[0] != "wrdata":
                continue
            name = fields[1]
            if name == bench_mod.NOISE_FILE:
                outputs[name] = _noise_text()
            elif name == bench_mod.AC_FILE:
                outputs[name] = _ac_text()
            elif name == bench_mod.SENSE_FILE:
                outputs[name] = _sense_text(sense_sigma, 2e-8, 4e-8)
            else:
                jitter = 0.0 if tb.params["na"] == 0.0 else sigma_1
                edges = synthetic.ring_edges(260, period, jitter, seed=point.sample_seed or 1)
                outputs[name] = _wave_text(edges, period, point.vdd)
        return _result(tb, staged, outputs)

    return run_point


def _sha256(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class FakeFleet:
    """Answers like ``klt sim`` on the fleet: keeps each unit's outputs and a report.

    ``drop`` names outputs the worker reports missing, ``vanish`` outputs it
    reports delivered without leaving on disk, ``disputed`` outputs it leaves
    on disk and lists as delivered yet reports missing, and ``omit`` units
    the report leaves out.  ``outdirs`` is where each request was collected."""

    def __init__(self, drop=(), vanish=(), omit=(), disputed=()):
        self.drop = drop
        self.vanish = vanish
        self.omit = omit
        self.disputed = disputed
        self.calls = []
        self.outdirs = []

    def text(self, unit_id, name) -> str:
        """What a unit wrote to its output ``name``."""
        return "0 0\n"

    def __call__(self, request_path, *, backend, outdir, capacity_wait_s):
        request_path, outdir = Path(request_path), Path(outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        request = json.loads(request_path.read_text())
        self.calls.append(request)
        self.outdirs.append(outdir)
        units = []
        for deck in request["decks"]:
            unit_id = deck["id"]
            unit_dir = outdir / unit_id
            unit_dir.mkdir()
            measures = (
                ["m_noise_total_v = 1.0e-02"]
                if "-noise_" in unit_id
                else ["m_i_supply_a = 9.3e-06", "m_vout_max_v = 1.26", "m_vout_min_v = -5.0e-02"]
                if "cal-" not in unit_id
                else []
            )
            (unit_dir / "stdout.bin").write_text("".join(m + "\n" for m in measures))
            (unit_dir / "stderr.bin").write_text("")
            present = [n for n in deck.get("outputs", []) if n not in self.drop]
            for name in present:
                if name not in self.vanish:
                    (unit_dir / name).write_text(self.text(unit_id, name))
            units.append(
                {
                    "id": unit_id,
                    "deck": deck["deck"],
                    "duration_s": 1.0,
                    "status": "pass",
                    "exit_code": 0,
                    "timed_out": False,
                    "deck_sha256": _sha256(request_path.parent / deck["deck"]),
                    "stdout_sha256": _sha256(unit_dir / "stdout.bin"),
                    "stderr_sha256": _sha256(unit_dir / "stderr.bin"),
                    "output_sha256": {
                        n: _sha256(unit_dir / n) for n in present if n not in self.vanish
                    },
                    "include_sha256": {
                        str(p.relative_to(request_path.parent)): _sha256(p)
                        for p in (request_path.parent / "frozen").iterdir()
                    },
                    "stdout": f"{unit_id}/stdout.bin",
                    "stderr": f"{unit_id}/stderr.bin",
                    "outputs": present,
                    "missing_outputs": [
                        n
                        for n in deck.get("outputs", [])
                        if n not in present or n in self.disputed
                    ],
                    "diagnostics": [],
                }
            )
        report = {
            "status": "pass",
            "units": [u for u in units if u["id"] not in self.omit],
            "environment": {
                "engine_version": "47",
                "klt_version": "0.10.7.dev",
                "remote": {
                    "job_id": "job-abc",
                    "capacity_wait": {"requested_s": capacity_wait_s},
                    "worker_environment": {
                        "pdk": {"variant": "ihp-sg13g2", "install": {"version": "0.3.0"}}
                    },
                },
            },
        }
        (outdir / klt_request.REPORT_FILENAME).write_text(json.dumps(report))
        return report


class RingFleet(FakeFleet):
    """A :class:`FakeFleet` whose units answer from the synthetic ring at
    1.20 V, as :func:`_fake_run_point` does on this host."""

    def text(self, unit_id, name):
        if name == bench_mod.NOISE_FILE:
            return _noise_text()
        if name == bench_mod.AC_FILE:
            return _ac_text()
        if name == bench_mod.SENSE_FILE:
            return _sense_text(math.sqrt(S1 / (2 * NT)), 2e-8, 4e-8)
        seed = int(unit_id.split("_seed")[1]) if "_seed" in unit_id else 1
        quiet = "-control_" in unit_id or "-quiet_" in unit_id
        edges = synthetic.ring_edges(260, 1.01e-9, 0.0 if quiet else 2e-12, seed=seed)
        return _wave_text(edges, 1.01e-9, VDD)


class EstimatorTests(unittest.TestCase):
    def test_band_integral_is_trapezoid(self):
        self.assertAlmostEqual(jit.band_integral([0, 1, 2], [1, 1, 1]), 2.0)
        xs = [0, 0.5, 1.0, 1.5, 2.0]
        # Trapezoid overestimates a convex function: (h^2/12)(b - a) f''.
        self.assertAlmostEqual(
            jit.band_integral(xs, [x * x for x in xs]), 8 / 3 + 0.25 / 12 * 2 * 2
        )
        with self.assertRaises(jit.TraceError):
            jit.band_integral([0, 1], [1])

    def test_equivalent_density_recovers_a_known_shunt_density(self):
        f = _grid(1e6, 1e10, 10)
        sv = [S1 * _z2(x) for x in f]
        self.assertAlmostEqual(
            jit.equivalent_density(sv, [_z2(x) for x in f], f) / S1, 1.0, places=12
        )
        # A voltage spectrum from twice the density over half the impedance.
        self.assertAlmostEqual(
            jit.equivalent_density([2 * S1 * _z2(x) for x in f], [2 * _z2(x) for x in f], f) / S1,
            1.0,
            places=12,
        )
        with self.assertRaises(jit.TraceError):
            jit.equivalent_density(sv, [0.0 for _ in f], f)

    def test_amplitude_for_density_inverts_the_trnoise_density(self):
        na = jit.amplitude_for_density(S1, NT)
        self.assertAlmostEqual(na, math.sqrt(S1 / (2 * NT)))
        with self.assertRaises(ValueError):
            jit.amplitude_for_density(S1, 0.0)

    def test_delivered_density_of_a_zero_order_hold_sequence(self):
        # Values held for nt: the one-sided density is 2 sigma^2 nt.
        sigma, nt, step = 3e-7, 2e-12, 0.25e-12
        rng = random.Random(11)
        t, values = 0.0, []
        while t < 6e-8:
            values.append(
                rng.gauss(0.0, sigma)
                if int(round(t / nt)) != int(round((t - step) / nt)) or not values
                else values[-1]
            )
            t += step
        times = [k * step for k in range(len(values))]
        got = jit.delivered_density(times, values, nt)
        self.assertLess(abs(got / (2 * sigma * sigma * nt) - 1.0), 0.05)

    def test_delivered_density_of_linear_interpolation_matches_the_hold(self):
        # Linear interpolation is the impulse-sampled sequence through a
        # unit-area hat: its spectrum at zero is the sequence's own density
        # times the squared kernel area, so the one-sided density is again
        # 2 sigma^2 nt -- the same as a zero-order hold of the same samples
        # (the estimator sums the autocorrelation to 3 nt; its support is 2 nt).
        sigma, nt, step = 3e-7, 2e-12, 0.25e-12
        rng = random.Random(3)
        knots = [rng.gauss(0.0, sigma) for _ in range(3002)]
        times = [k * step for k in range(24000)]
        values = []
        for t in times:
            k = t / nt
            i = int(k)
            values.append(knots[i] + (k - i) * (knots[i + 1] - knots[i]))
        got = jit.delivered_density(times, values, nt)
        self.assertLess(abs(got / (2 * sigma * sigma * nt) - 1.0), 0.08)

    def test_delivered_density_ignores_a_dc_offset(self):
        text = _sense_text(2e-7, 0.0, 4e-8)
        rows = [list(map(float, line.split())) for line in text.splitlines()]
        plain = jit.delivered_density([r[0] for r in rows], [r[1] for r in rows], NT)
        shifted = jit.delivered_density([r[0] for r in rows], [r[1] + 1e-5 for r in rows], NT)
        # Compared as a ratio: both densities are near 1.6e-25 A^2/Hz, far
        # below the absolute tolerance assertAlmostEqual applies by default.
        self.assertAlmostEqual(shifted / plain, 1.0, places=9)
        self.assertLess(abs(plain / (2 * (2e-7) ** 2 * NT) - 1.0), 0.06)

    def test_chain_to_the_jitter_energy_constant(self):
        sigma1, period, power, temp = 2e-12, 1e-9, 1.1e-5, 298.15
        kappa2 = jit.random_walk_rate(sigma1, period)
        self.assertAlmostEqual(kappa2, 4e-24 / 1e-9)
        self.assertAlmostEqual(jit.ring_energy(power, period), 1.1e-14)
        a = jit.jitter_energy_constant(kappa2, power, temp)
        self.assertAlmostEqual(a, kappa2 * power / (jit.K_B * temp))
        self.assertGreater(a, 0.0)
        with self.assertRaises(ValueError):
            jit.random_walk_rate(sigma1, 0.0)
        with self.assertRaises(ValueError):
            jit.jitter_energy_constant(kappa2, power, 0.0)


class StartUpTests(unittest.TestCase):
    def test_a_ring_that_started_after_the_ramp_is_read_from_its_waveform(self):
        period = 0.6e-9
        edges = [20e-9 + k * period for k in range(30)]
        lead = [(0.0, 0.0), (5e-9, 0.55 * VDD), (6e-9, 0.55 * VDD)]
        s = bench_mod.startup_summary(*_ring_wave(edges, period, VDD, lead), VDD, 5e-9)
        self.assertTrue(s["started"])
        self.assertTrue(s["rail_to_rail"])
        self.assertEqual(s["n_edges"], 30)
        self.assertAlmostEqual(s["first_edge_s"], 20e-9)
        self.assertAlmostEqual(s["period_s"], period)
        self.assertEqual((s["high_fraction"], s["low_fraction"]), (1.0, 0.0))

    def test_the_ramps_own_crossing_is_not_an_edge(self):
        # The output follows the supply up past mid-supply and stays there.
        s = bench_mod.startup_summary(
            [0.0, 4e-9, 5e-9, 6e-9], [0.0, 0.4 * VDD, 0.58 * VDD, 0.58 * VDD], VDD, 5e-9
        )
        self.assertFalse(s["started"])
        self.assertEqual(s["n_edges"], 0)
        self.assertIsNone(s["first_edge_s"])
        self.assertIsNone(s["period_s"])
        self.assertAlmostEqual(s["high_fraction"], 0.58)
        self.assertFalse(s["rail_to_rail"])

    def test_chatter_around_mid_supply_is_not_a_start(self):
        time = [0.0, 5e-9] + [6e-9 + k * 0.05e-9 for k in range(1080)]
        voltage = [0.0, 0.48 * VDD] + [(0.52 if k % 2 else 0.48) * VDD for k in range(1080)]
        s = bench_mod.startup_summary(time, voltage, VDD, 5e-9)
        self.assertEqual(s["n_edges"], 540)
        self.assertFalse(s["started"])

    def test_start_up_summary_refuses_a_broken_waveform(self):
        with self.assertRaises(jit.TraceError):
            bench_mod.startup_summary([0.0, 1e-9], [0.0], VDD, 5e-9)
        for end in (1e-15, 5e-9):
            with self.subTest(end=end), self.assertRaisesRegex(jit.TraceError, "after the ramp"):
                bench_mod.startup_summary([0.0, end], [0.0, 0.6], VDD, 5e-9)
        with self.assertRaises(ValueError):
            bench_mod.startup_summary([0.0, 1e-9], [0.0, 0.0], VDD, -1.0)

    def test_the_trial_transient_follows_the_unforced_period(self):
        bench = bench_mod.load_bench(BENCH_PATH)
        tup = bench.tuples[0]
        noise, quiet = {"period_s": 1.011e-9}, {"period_s": 1.7897e-9}

        def stop(noise_deck, quiet_deck):
            return bench_mod.trial_tstop(
                bench, tup, {"startup-noise": noise_deck, "startup-quiet": quiet_deck}
            )

        # 20 ns skip + 250 x 1.011 ns = 272.75 ns, rounded up to 1 ns.
        self.assertEqual(stop(noise, quiet), 2.73e-7)
        self.assertEqual(stop({"period_s": None}, quiet), 4.68e-7)
        self.assertEqual(stop({"period_s": 0.6066e-9}, quiet), 1.72e-7)
        self.assertEqual(stop({"period_s": None}, {"period_s": None}), tup.tstop_s)

    def test_the_start_up_check_follows_the_unforced_noise_deck(self):
        check = bench_mod.startup_check(STARTUP)
        self.assertEqual(check["name"], "starts_unforced_with_noise")
        self.assertTrue(check["pass"])
        self.assertEqual(
            check["detail"],
            "no .ic, supply ramp: with the calibrated noise the ring started, its first "
            "rising edge 7.0 ns after time zero, 41 edges, period 1011.000 ps, swing high "
            "1.073 / low -0.048 of VDD; noise-free the ring did not start: 0 edges of VDD/2 "
            "after the ramp, output within 0.520 to 0.580 of VDD",
        )
        check = bench_mod.startup_check({"startup-noise": STUCK, "startup-quiet": STARTED})
        self.assertFalse(check["pass"])
        self.assertTrue(check["detail"].endswith("-- it needs a forced initial condition"))
        # A noise-free deck that gave no result settles nothing about the ring.
        check = bench_mod.startup_check({"startup-noise": STARTED, "startup-quiet": FAILED})
        self.assertFalse(check["pass"])
        self.assertIn("noise-free the deck failed (ngspice exited 1)", check["detail"])
        self.assertTrue(check["detail"].endswith("-- a start-up deck gave no result"))
        check = bench_mod.startup_check({"startup-noise": FAILED, "startup-quiet": STUCK})
        self.assertFalse(check["pass"])
        self.assertIn("with the calibrated noise the deck failed (ngspice exited 1)", check["detail"])


class IntervalAndCheckTests(unittest.TestCase):
    def test_student_t_table_and_interpolation(self):
        self.assertAlmostEqual(jit.student_t_975(1), 12.7062, places=3)
        self.assertAlmostEqual(jit.student_t_975(7), 2.3646, places=3)
        self.assertAlmostEqual(jit.student_t_975(40), 2.0211, places=3)
        self.assertGreater(jit.student_t_975(400), 1.96)
        self.assertLess(jit.student_t_975(400), 1.97)
        with self.assertRaises(ValueError):
            jit.student_t_975(0)

    def test_mean_interval_widths(self):
        same = jit.mean_interval([3.0, 3.0, 3.0, 3.0])
        self.assertEqual((same["lo"], same["hi"]), (3.0, 3.0))
        two = jit.mean_interval([1.0, 3.0])
        self.assertAlmostEqual(two["mean"], 2.0)
        self.assertAlmostEqual(
            two["hi"] - two["mean"], 12.7062 * math.sqrt(2) / math.sqrt(2), places=3
        )
        point = jit.mean_interval([7.0])
        self.assertEqual((point["mean"], point["lo"], point["hi"], point["n"]), (7.0, 7.0, 7.0, 1))
        with self.assertRaises(jit.TraceError):
            jit.mean_interval([])

    def test_mean_interval_covers_a_known_mean(self):
        rng = random.Random(19)
        covered = 0
        for _ in range(200):
            interval = jit.mean_interval([rng.gauss(5.0, 1.0) for _ in range(8)])
            covered += interval["lo"] <= 5.0 <= interval["hi"]
        self.assertGreaterEqual(covered, 180)

    def test_density_ratio(self):
        self.assertAlmostEqual(jit.density_ratio(8e-25, 8e-25), 1.0)
        with self.assertRaises(ValueError):
            jit.density_ratio(1e-24, 0.0)

    def test_noise_off_control(self):
        good = jit.noise_off_control(0.0, [2e-12, 2.1e-12, 1.9e-12], 0.05)
        self.assertTrue(good["pass"])
        self.assertEqual(good["limit_s"], 0.05 * 2e-12)
        bad = jit.noise_off_control(3e-13, [2e-12, 2.1e-12, 1.9e-12], 0.05)
        self.assertFalse(bad["pass"])
        self.assertFalse(jit.noise_off_control(0.0, [], 0.05)["pass"])
        with self.assertRaises(ValueError):
            jit.noise_off_control(0.0, [1e-12], 1.5)

    def test_planning_window_reproduces_dr0001_first_cut_row(self):
        # 5 stages, 1.5 fF, a = 1.79: f_s,max 4.2 / 7.1 Mbit/s (cold / hot),
        # a needed 3.5 / 2.0 (DR-0001 "First-cut sizing").
        e_cycle = 5 * 1.5e-15 * 1.2**2
        cold = jit.planning_window(1.79, e_cycle, 233.15, 0.5e-3)
        hot = jit.planning_window(1.79, e_cycle, 398.15, 0.5e-3)
        self.assertLess(abs(cold["f_s_max_planning_hz"] / 4.2e6 - 1), 0.02)
        self.assertLess(abs(hot["f_s_max_planning_hz"] / 7.1e6 - 1), 0.02)
        self.assertLess(abs(cold["a_needed"] / 3.5 - 1), 0.02)
        self.assertLess(abs(hot["a_needed"] / 2.0 - 1), 0.02)
        self.assertFalse(cold["floor_inside"])
        self.assertFalse(hot["floor_inside"])  # 7.1 Mbit/s is still short of 8.0
        # One ring at the planning power supports the same ceiling; a weaker
        # ring power needs proportionally more rings.
        self.assertEqual(cold["rings_needed"], 2)
        self.assertAlmostEqual(cold["f_s_max_ring_hz"], cold["f_s_max_planning_hz"])


def _transient_bytes(call, *args):
    """``call(*args)``'s result, and the peak of what the call allocated
    beyond what is still held when it returns."""
    already = tracemalloc.is_tracing()
    if not already:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        result = call(*args)
        kept, peak = tracemalloc.get_traced_memory()
    finally:
        if not already:
            tracemalloc.stop()
    return result, peak - kept


class WrdataTests(unittest.TestCase):
    def test_readers_follow_the_scale_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            pairs, reals, cx = (Path(tmp) / n for n in ("p.txt", "r.txt", "c.txt"))
            pairs.write_text("1.0 2.0\n3.0 4.0\n# comment\n")
            self.assertEqual(bench_mod.read_wrdata_pairs(pairs), [[1.0, 2.0], [3.0, 4.0]])
            reals.write_text("1.0 10 1.0 20 1.0 30\n2.0 11 2.0 21 2.0 31\n")
            self.assertEqual(
                bench_mod.read_wrdata_real(reals, 3), [[1, 10, 20, 30], [2, 11, 21, 31]]
            )
            cx.write_text("5.0 5.0 0.0 5.0 -3.0 4.0\n")
            self.assertEqual(bench_mod.read_wrdata_complex(cx), [[5.0, -3.0, 4.0]])
            with self.assertRaises(jit.TraceError):
                bench_mod.read_wrdata_real(reals, 4)
            cx.write_text("1.0 2.0\n")
            with self.assertRaises(jit.TraceError):
                bench_mod.read_wrdata_complex(cx)

    def test_rows_end_at_every_line_boundary(self):
        # A row ends at any line ending and at the separators inside a line
        # that str.splitlines also breaks at; blank lines and # lines, indented
        # or not, are not rows; the last row needs no line ending.
        row = "1.0 10 1.0 20 1.0 30"
        texts = {
            repr(sep): f"# head{sep}{row}{sep}{sep} \t {sep}  # indented{sep}{row}{sep}#{sep}{row}"
            for sep in ("\n", "\r\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e")
        }
        texts["mixed"] = f"{row}\r\n{row}\n{row}\r{row}\x0c{row}\n\r\n{row}"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.txt"
            for name, text in texts.items():
                with self.subTest(name):
                    path.write_bytes(text.encode())
                    n = 6 if name == "mixed" else 3
                    self.assertEqual(bench_mod.read_wrdata_pairs(path), [[1.0, 30.0]] * n)
                    self.assertEqual(
                        bench_mod.read_wrdata_real(path, 3), [[1.0, 10.0, 20.0, 30.0]] * n
                    )
                    self.assertEqual(bench_mod.read_wrdata_complex(path), [[1.0, 1.0, 30.0]] * n)
            path.write_bytes(b"")
            self.assertEqual(bench_mod.read_wrdata_pairs(path), [])
            self.assertEqual(bench_mod.read_wrdata_real(path, 3), [])
            self.assertEqual(bench_mod.read_wrdata_complex(path), [])

    def test_a_bad_row_is_reported_alone(self):
        # The short row follows a form feed, not a line ending: the message
        # names that row and nothing of the full row before it.
        row = "1.0 10 1.0 20 1.0 30"
        readers = {
            "pairs": (bench_mod.read_wrdata_pairs, "malformed wrdata row '1.0'"),
            "real": (lambda p: bench_mod.read_wrdata_real(p, 3), "expected 6 columns, got '1.0'"),
            "complex": (bench_mod.read_wrdata_complex, "malformed wrdata row '1.0'"),
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.txt"
            for name, (read, message) in readers.items():
                with self.subTest(name):
                    path.write_bytes(f"{row}\x0c1.0\n{row}\n".encode())
                    with self.assertRaises(jit.TraceError) as caught:
                        read(path)
                    self.assertEqual(str(caught.exception), f"{path}: {message}")
                    path.write_bytes(f"{row}\nx 10 1.0 20 1.0 30\n".encode())
                    with self.assertRaisesRegex(ValueError, "could not convert string to float"):
                        read(path)

    def test_readers_hold_one_row_of_text_at_a_time(self):
        # A reader that took the file in whole would allocate at least the
        # file's size beyond the lists it returns; a row at a time stays
        # within the I/O buffers, far below a file of this size.
        count = 8000
        readers = {
            "pairs": (bench_mod.read_wrdata_pairs, 2),
            "real": (lambda p: bench_mod.read_wrdata_real(p, 5), 6),
            "complex": (bench_mod.read_wrdata_complex, 3),
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.txt"
            path.write_text((" ".join(["1.250000000e-09"] * 10) + "\n") * count)
            size = path.stat().st_size
            self.assertGreater(size, 2**20)
            for name, (read, width) in readers.items():
                with self.subTest(name):
                    rows, transient = _transient_bytes(read, path)
                    self.assertEqual(rows, [[1.25e-9] * width] * count)
                    self.assertLess(transient, size)

    def test_log_log_interpolation(self):
        xs = [1.0, 10.0, 100.0]
        self.assertEqual(bench_mod._interp_loglog(xs, xs, [2.0, 2.0, 2.0]), [2.0, 2.0, 2.0])
        mid = bench_mod._interp_loglog([3.1622776601683795], xs, [1.0, 10.0, 100.0])
        self.assertAlmostEqual(mid[0], 3.1622776601683795)
        with self.assertRaises(jit.TraceError):
            bench_mod._interp_loglog([1000.0], xs, [1.0, 10.0, 100.0])
        with self.assertRaises(jit.TraceError):
            bench_mod._interp_loglog(xs, xs, [0.0, 1.0, 2.0])


class ConfigTests(unittest.TestCase):
    def test_committed_bench_loads(self):
        bench = bench_mod.load_bench(BENCH_PATH)
        self.assertEqual(
            [t.name for t in bench.tuples], ["nominal", "slow_hot_low", "fast_cold_high"]
        )
        self.assertEqual(
            [(t.corner, t.temp_c, t.vdd) for t in bench.tuples],
            [("tt", 25.0, 1.2), ("ss", 125.0, 1.08), ("ff", -40.0, 1.32)],
        )
        self.assertGreaterEqual(bench.trials, 8)
        self.assertLess(bench.f2_hz, 1 / (2 * bench.nt_s))  # the source is white across the band
        self.assertTrue(
            bench.design.is_file()
            and bench.cell_fragment.is_file()
            and bench.ring_fragment.is_file()
            and bench.startup_fragment.is_file()
        )
        self.assertEqual(bench.startup_periods, 250)
        self.assertEqual(bench.startup_tstop_s, bench.sense_tstop_s)
        self.assertLess(bench.startup_ramp_s, bench.startup_tstop_s / 4)

    def test_candidates_are_cells_with_the_committed_interface(self):
        bench = bench_mod.load_bench(BENCH_PATH)
        committed, *rest = bench.candidates
        self.assertEqual(
            (committed.name, committed.design, committed.nodes),
            ("committed", bench.design, bench.nodes),
        )
        self.assertEqual(len(rest), 8)
        # The starves carry the geometry each candidate is named for: the
        # pull-down's, then the pull-up's.
        starves = {
            "committed": ("w=0.15u l=0.50u", "w=0.15u l=0.50u"),
            "l035-5s": ("w=0.15u l=0.35u", "w=0.15u l=0.35u"),
            "l070-5s": ("w=0.15u l=0.70u", "w=0.15u l=0.70u"),
            "l100w030-5s": ("w=0.30u l=1.00u", "w=0.30u l=1.00u"),
            "l050-3s": ("w=0.15u l=0.50u", "w=0.15u l=0.50u"),
            "l035-3s": ("w=0.15u l=0.35u", "w=0.15u l=0.35u"),
            "l050-3s-ob": ("w=0.15u l=0.50u", "w=0.15u l=0.50u"),
            "l050-3s-puw030": ("w=0.15u l=0.50u", "w=0.30u l=0.50u"),
            "l050-3s-puw090": ("w=0.15u l=0.50u", "w=0.90u l=0.50u"),
        }
        three_stage = {"l050-3s", "l035-3s", "l050-3s-ob", "l050-3s-puw030", "l050-3s-puw090"}
        # The output-stage candidates of issue #79: the one with an output
        # inverter between the ring and the out pin.
        buffered = {"l050-3s-ob"}
        committed_lines = bench.design.read_text().splitlines()
        for candidate in bench.candidates:
            with self.subTest(candidate=candidate.name):
                lines = candidate.design.read_text().splitlines()
                self.assertIn(".subckt sro_cell in out vdd PARAMS: mm_ok=1", lines)
                self.assertIn(".subckt sro_ring out vdd PARAMS: na=0 nt=2p mm_ok=1", lines)
                cells = [line for line in lines if line.endswith(" sro_cell mm_ok={mm_ok}")]
                self.assertEqual(len(cells), candidate.nodes)
                self.assertTrue(all(line.startswith("X") for line in cells))
                # The committed cell's mm_ok reaches every device, the output
                # inverter's two included where there is one.
                self.assertEqual(
                    sum(line.endswith(" mm_ok={mm_ok}") for line in lines),
                    4 + candidate.nodes + (2 if candidate.name in buffered else 0),
                )
                self.assertEqual(
                    sum("trnoise {na} {nt}" in line for line in lines), candidate.nodes
                )
                self.assertEqual(candidate.nodes, 3 if candidate.name in three_stage else 5)
                # The switching devices are the committed cell's; the starves
                # carry the geometry the candidate is named for.
                for line in lines:
                    if line.startswith(("XMN ", "XMP ")):
                        self.assertIn(line, committed_lines)
                for prefix, geometry in zip(("XMSN", "XMSP"), starves[candidate.name]):
                    matching = [line for line in lines if line.startswith(prefix)]
                    self.assertEqual(len(matching), 1)
                    self.assertIn(geometry, matching[0])
                if candidate.name in buffered:
                    # The output inverter is the committed cell's switching
                    # devices with no starve, from a ring node to out; out is
                    # then not a ring node.
                    self.assertEqual(
                        [line for line in lines if line.startswith(("XON ", "XOP "))],
                        [
                            "XON out n3 0   0   sg13_lv_nmos w=0.15u l=0.15u ng=1 m=1 mm_ok={mm_ok}",
                            "XOP out n3 vdd vdd sg13_lv_pmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}",
                        ],
                    )
                    self.assertFalse([line for line in cells if line.split()[2] == "out"])
                else:
                    self.assertFalse([line for line in lines if line.startswith(("XON ", "XOP "))])
                    self.assertEqual(sum(line.split()[2] == "out" for line in cells), 1)
                chosen = bench_mod.select_candidate(bench, candidate.name)
                self.assertEqual(
                    (chosen.design, chosen.nodes, chosen.candidate),
                    (candidate.design, candidate.nodes, candidate),
                )
                self.assertIs(chosen.candidates, bench.candidates)
        # The first record's account is the control's alone.
        self.assertIs(bench_mod.first_record(bench), committed.control)
        self.assertTrue(all(c.control is None for c in rest))
        self.assertIsNone(bench.candidate)
        with self.assertRaises(bench_mod.BenchError) as refused:
            bench_mod.select_candidate(bench, "nope")
        self.assertIn("unknown candidate 'nope'", str(refused.exception))
        self.assertIn("known: committed, l035-5s", str(refused.exception))

    def test_every_candidate_ring_is_started_on_a_loop_node(self):
        """``.ic v(out)=0`` misses the loop behind an output stage, so the deck
        of such a ring also forces a loop node; the other decks are unchanged."""
        bench = bench_mod.load_bench(BENCH_PATH)
        for candidate in bench.candidates:
            with self.subTest(candidate=candidate.name):
                chosen = bench_mod.select_candidate(bench, candidate.name)
                expected = (".ic v(xr.n1)=0",) if candidate.name == "l050-3s-ob" else ()
                jobs = bench_mod.transient_jobs(chosen, chosen.tuples[0], 4e-7)
                jobs.append(bench_mod.sense_job(chosen, chosen.tuples[0], 4e-7, "a"))
                for job in jobs:
                    self.assertEqual(job.tb.deck_lines, expected, job.kind)
                # The unforced start-up and the cell's own decks force nothing.
                for job in (
                    *bench_mod.startup_jobs(chosen, chosen.tuples[0], 4e-7),
                    *bench_mod.calibration_jobs(chosen, chosen.tuples[0]),
                ):
                    self.assertEqual(job.tb.deck_lines, (), job.kind)

    def test_a_ring_with_no_stage_to_start_is_refused(self):
        with self.assertRaises(ValueError):
            ring_start.start_lines(".subckt sro_ring out vdd\n.ends sro_ring\n")

    def _copy(self, mutate):
        raw = json.loads(BENCH_PATH.read_text())
        mutate(raw)
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        if True:
            root = Path(holder.name)
            shutil.copytree(
                SIM_DIR / bench_mod.EXPERIMENT / "testbench",
                root / "sim" / bench_mod.EXPERIMENT / "testbench",
            )
            shutil.copytree(SIM_DIR.parent / "design", root / "design")
            path = root / "sim" / bench_mod.EXPERIMENT / "testbench" / bench_mod.BENCH_FILENAME
            path.write_text(json.dumps(raw))
            return path

    def test_bad_configurations_are_refused(self):
        cases = {
            "unknown top-level key": lambda r: r.update(extra=1),
            "bad transition state": lambda r: r["noise"]["states"].update(pull_up=2),
            "band out of order": lambda r: r["noise"].update(f1_hz=1e12),
            "fraction out of range": lambda r: r["checks"].update(control_max_fraction=1.5),
            "missing tuple field": lambda r: r["tuples"][0].pop("tstop_s"),
            "duplicate tuple name": lambda r: r["tuples"].append(dict(r["tuples"][0])),
            "non-integer trials": lambda r: r.update(trials=2.5),
            "unknown check": lambda r: r["checks"].update(tolerance=1.0),
            "missing check": lambda r: r["checks"].pop("min_periods"),
            "missing start-up fragment": lambda r: r.pop("startup_fragment"),
            "missing candidates": lambda r: r.pop("candidates"),
            "no candidates": lambda r: r.update(candidates=[]),
            "duplicate candidate name": lambda r: r["candidates"].append(
                dict(r["candidates"][0])
            ),
            "candidate without a note": lambda r: r["candidates"][1].pop("note"),
            "candidate naming no netlist": lambda r: r["candidates"][1].update(
                design_netlist="nowhere.sp"
            ),
            "unknown candidate field": lambda r: r["candidates"][1].update(stages=5),
            "zero-stage candidate": lambda r: r["candidates"][1].update(nodes=0),
            "two controls": lambda r: r["candidates"][1].update(
                control=dict(r["candidates"][0]["control"])
            ),
            "control without a record": lambda r: r["candidates"][0]["control"].pop("record"),
            "control tolerance of 1": lambda r: r["candidates"][0]["control"].update(
                reproduction_tolerance=1.0
            ),
            "control multiple of 1": lambda r: r["candidates"][0]["control"].update(
                noise_off_max_multiple=1.0
            ),
            "control naming an unknown tuple": lambda r: r["candidates"][0]["control"]["tuples"][
                0
            ].update(name="slow_cold_low"),
            "control naming a tuple twice": lambda r: r["candidates"][0]["control"][
                "tuples"
            ].append(dict(r["candidates"][0]["control"]["tuples"][0])),
            "control interval unordered": lambda r: r["candidates"][0]["control"]["tuples"][
                0
            ].update(a_interval=[12.78, 9.43]),
            "control interval of one bound": lambda r: r["candidates"][0]["control"]["tuples"][
                0
            ].update(a_interval=[9.43]),
            "control without E_cycle": lambda r: r["candidates"][0]["control"]["tuples"][0].pop(
                "e_cycle_j"
            ),
            "control tuples not a list": lambda r: r["candidates"][0]["control"].update(
                tuples={}
            ),
            "missing start-up ramp": lambda r: r["transient"].pop("startup_ramp_s"),
        }
        for label, mutate in cases.items():
            with self.subTest(label):
                with self.assertRaises(bench_mod.BenchError):
                    bench_mod.load_bench(self._copy(mutate))

    def test_the_control_account_is_the_first_record(self):
        bench = bench_mod.load_bench(BENCH_PATH)
        first = bench_mod.first_record(bench)
        record = (
            SIM_DIR / bench_mod.EXPERIMENT / "records" / f"{first['record']}.md"
        ).read_text()
        self.assertEqual(first["reproduction_tolerance"], 0.005)
        self.assertGreater(first["noise_off_max_multiple"], 1.0)
        corners = {t.name: t.corner for t in bench.tuples}
        rows = {
            m.group(1): [c.strip() for c in m.group(2).split("|")]
            for m in re.finditer(r"^\| `(\w+)` / [^|]+\|(.*)\|\s*$", record, re.M)
        }
        levels = [
            float(x)
            for x in re.findall(r"\*\*Noise-off control\*\*: `sigma_1` ([0-9.e+-]+) s", record)
        ]
        self.assertEqual(list(first["tuples"]), [t.name for t in bench.tuples])
        for level, (name, ref) in zip(levels, first["tuples"].items()):
            with self.subTest(tuple=name):
                cells = rows[corners[name]]
                self.assertEqual(ref["noise_off_sigma_1_s"], level)
                self.assertAlmostEqual(ref["a"], float(cells[0]), places=2)
                self.assertEqual(ref["a_interval"], [float(x) for x in cells[1].strip("[]").split(", ")])
                self.assertAlmostEqual(ref["e_cycle_j"], float(cells[2].split()[0]) * 1e-15, delta=5e-20)
                self.assertAlmostEqual(ref["period_s"], float(cells[4].split()[0]) * 1e-12, delta=5e-16)
                self.assertLessEqual(ref["a_interval"][0], ref["a"])
                self.assertGreaterEqual(ref["a_interval"][1], ref["a"])

    def test_duplicate_key_is_refused(self):
        for label, old, new in (
            ("top level", '"trials": 8', '"trials": 8, "trials": 9'),
            ("checks", '"min_periods": 200', '"min_periods": 200, "min_periods": 100'),
        ):
            with self.subTest(label):
                path = self._copy(lambda r: None)
                path.write_text(path.read_text().replace(old, new))
                with self.assertRaises(bench_mod.BenchError):
                    bench_mod.load_bench(path)

    def test_comment_is_not_a_setting(self):
        sections = {
            "top level": lambda r: r,
            "tuple": lambda r: r["tuples"][1],
            "noise": lambda r: r["noise"],
            "transient": lambda r: r["transient"],
            "checks": lambda r: r["checks"],
            "candidate": lambda r: r["candidates"][1],
        }
        path = self._copy(lambda r: None)
        plain = bench_mod.load_bench(path)
        text = path.read_text()
        for comment in (["operator note"], 7):
            for label, section in sections.items():
                with self.subTest(section=label, comment=comment):
                    raw = json.loads(text)
                    section(raw)["_comment"] = comment
                    path.write_text(json.dumps(raw))
                    self.assertEqual(bench_mod.load_bench(path), plain)


class DeckTests(unittest.TestCase):
    def setUp(self):
        self.bench = bench_mod.load_bench(BENCH_PATH)
        self.tup = self.bench.tuples[1]
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.variant = _fake_pdk.write_fake_pdk(self.root)
        self.env = _fake_pdk.env(self.variant)
        self.env.__enter__()
        self.pdk = bench_mod.sg13g2.find_sg13g2_pdk(SIM_DIR)
        self.hook = bench_mod.design_hook([self.bench.design.read_text()])

    def tearDown(self):
        self.env.__exit__()
        self.tmp.cleanup()

    def test_jobs_have_unique_ids_and_their_own_analyses(self):
        jobs = [
            *bench_mod.calibration_jobs(self.bench, self.tup),
            bench_mod.sense_job(self.bench, self.tup, 4e-7, "a"),
            *bench_mod.transient_jobs(self.bench, self.tup, 4e-7),
        ]
        ids = [j.point.corner_id for j in jobs]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual([j.kind for j in jobs][:4], ["calibration-noise", "calibration-ac"] * 2)
        noise = jobs[0].tb
        self.assertIn(f"noise v(out) Ical dec {self.bench.points_per_decade}", noise.analyses[0])
        self.assertEqual(noise.params, {"vin_frac": 1.0})
        self.assertEqual(jobs[2].tb.params, {"vin_frac": 0.0})
        self.assertTrue(all(j.tb.netlist.name == "cell.sp" for j in jobs[:4]))
        control, trials = jobs[5], jobs[6:]
        self.assertEqual(control.tb.params["na"], 0.0)
        self.assertEqual(
            [t.point.sample_seed for t in trials], list(range(1, self.bench.trials + 1))
        )
        self.assertTrue(all(t.point.corner.sections == ("mos_ss",) for t in trials))
        self.assertIn(
            f"tran {self.bench.tstep_s:g} {self.tup.tstop_s:g} {self.bench.startup_s:g}",
            control.tb.analyses[0],
        )
        self.assertIn("i(v.xr.vsen1)", jobs[4].tb.analyses[1])
        self.assertIn(f"i(v.xr.vsen{self.bench.nodes})", jobs[4].tb.analyses[1])

    def test_composed_deck_inlines_the_design_and_the_prelude(self):
        job = bench_mod.transient_jobs(self.bench, self.tup, 4.4e-7)[1]
        deck = runner.compose_deck(job.tb, self.pdk, job.point, extra_subckts=self.hook)
        self.assertIn(".subckt sro_ring out vdd PARAMS: na=0 nt=2p", deck)
        self.assertIn("XMSN sn   vdd 0 0 sg13_lv_nmos w=0.15u l=0.50u", deck)
        self.assertIn("pre_osdi", deck)
        self.assertIn(".param na=4.4e-07", deck)
        self.assertIn(f".temp {self.tup.temp_c!r}", deck)
        self.assertIn(".lib ", deck)
        self.assertNotIn(".control\ntran", deck.replace("pre_osdi", ""))
        portable = runner.compose_deck(
            job.tb, self.pdk, job.point, extra_subckts=self.hook, portable=True
        )
        self.assertIn(f"$PDK_ROOT/{self.pdk.variant}/", portable)
        self.assertIn("frozen/ring.sp", portable)
        self.assertNotIn(str(self.variant), portable)

    def test_start_up_decks_set_no_initial_condition_and_ramp_the_supply(self):
        jobs = bench_mod.startup_jobs(self.bench, self.tup, 4e-7)
        self.assertEqual([j.kind for j in jobs], ["startup-quiet", "startup-noise"])
        self.assertEqual([j.tb.params["na"] for j in jobs], [0.0, 4e-7])
        fragment = self.bench.startup_fragment.read_text()
        self.assertIn("Vvdd vdd 0 pwl(0 0 {t_ramp} {vdd_val} {t_stop} {vdd_val})", fragment)
        self.assertFalse([line for line in fragment.splitlines() if line.startswith(".ic")])
        for job in jobs:
            with self.subTest(kind=job.kind):
                self.assertIs(job.tb.netlist, self.bench.startup_fragment)
                deck = runner.compose_deck(job.tb, self.pdk, job.point, extra_subckts=self.hook)
                self.assertFalse(
                    [line for line in deck.splitlines() if line.startswith(".ic")], deck
                )
                self.assertIn(".param t_ramp=5e-09", deck)
                self.assertIn(".param t_stop=6e-08", deck)
                self.assertIn("tran 5e-13 6e-08 0 1e-12", deck)
                self.assertIn(f'.include "{self.bench.startup_fragment}"', deck.splitlines())
                self.assertIn(".subckt sro_ring out vdd PARAMS: na=0 nt=2p", deck)
        self.assertEqual([j.point.corner_id for j in jobs], ["ss-startup-quiet_125c_1.08v", "ss-startup-noise_125c_1.08v"])

    def test_the_control_and_the_trials_keep_the_forced_initial_condition(self):
        self.assertIn(".ic v(out)=0", self.bench.ring_fragment.read_text().splitlines())
        for job in bench_mod.transient_jobs(self.bench, self.tup, 4e-7):
            self.assertIs(job.tb.netlist, self.bench.ring_fragment)
            deck = runner.compose_deck(job.tb, self.pdk, job.point, extra_subckts=self.hook)
            self.assertIn(f'.include "{self.bench.ring_fragment}"', deck.splitlines())
            self.assertNotIn("pwl(", deck)

    def test_a_candidate_is_composed_into_every_deck(self):
        bench = bench_mod.select_candidate(self.bench, "l050-3s")
        hook = bench_mod.design_hook([bench.design.read_text()])
        (sense,) = [bench_mod.sense_job(bench, self.tup, 4e-7, "a")]
        self.assertEqual(bench.nodes, 3)
        self.assertIn("i(v.xr.vsen3)", sense.tb.analyses[1])
        self.assertNotIn("i(v.xr.vsen4)", sense.tb.analyses[1])
        deck = runner.compose_deck(sense.tb, self.pdk, sense.point, extra_subckts=hook)
        self.assertIn("XMSN sn   vdd 0 0 sg13_lv_nmos w=0.15u l=0.50u", deck)
        self.assertIn("X3 out  n2   vdd sro_cell", deck)
        self.assertNotIn("X4", deck)
        self.assertEqual(
            sense.tb.claim,
            "CHARACTERIZATION: jitter-energy constant a and per-cycle energy E_cycle of "
            "candidate cell l050-3s at three fixed tuples; no spec row is accepted or claimed",
        )
        (plain,) = [bench_mod.sense_job(self.bench, self.tup, 4e-7, "a")]
        self.assertEqual(plain.tb.claim, bench_mod.CLAIM)

    def test_a_record_of_fewer_tuples_does_not_claim_three(self):
        one = dataclasses.replace(self.bench, tuples=(self.tup,))
        (job,) = [bench_mod.sense_job(one, self.tup, 4e-7, "a")]
        self.assertEqual(
            job.tb.claim,
            "CHARACTERIZATION: jitter-energy constant a and per-cycle energy E_cycle of the "
            f"candidate starved ring at one fixed tuple ({self.tup.name}); no spec row is "
            "accepted or claimed",
        )
        two = dataclasses.replace(self.bench, tuples=tuple(self.bench.tuples[:2]))
        (job,) = [bench_mod.sense_job(two, self.tup, 4e-7, "a")]
        self.assertIn(
            f"at two fixed tuples ({two.tuples[0].name}, {two.tuples[1].name});",
            job.tb.claim,
        )

    def _chain_jobs(self, bench):
        """Every deck of every tuple's three phases, with nothing run."""
        plans = [
            bench_mod.TrialPlan(t, t, {}, {}, {}, 4e-7) for t in bench.tuples
        ]
        return [
            j
            for plan in plans
            for j in (
                *bench_mod.calibration_jobs(bench, plan.tup),
                *bench_mod.sense_jobs(bench, plan.tup, 4e-7),
                *bench_mod.trial_phase_jobs(bench, plan),
            )
        ]

    def test_the_full_grid_is_45_unique_tuples_with_every_process_corner(self):
        for name in (None, "l050-3s-ob", "l050-3s-puw030"):
            with self.subTest(candidate=name):
                bench = bench_mod.select_grid(self.bench, "full")
                if name:
                    bench = bench_mod.select_candidate(bench, name)
                self.assertEqual(len(bench.tuples), 45)
                self.assertEqual(len({t.name for t in bench.tuples}), 45)
                expected = {
                    (c, t, v)
                    for c in ("tt", "ff", "ss", "fs", "sf")
                    for t in (-40.0, 25.0, 125.0)
                    for v in (1.08, 1.2, 1.32)
                }
                self.assertEqual({(t.corner, t.temp_c, t.vdd) for t in bench.tuples}, expected)
                jobs = self._chain_jobs(bench)
                ids = [j.point.corner_id for j in jobs]
                # 4 calibration, 3 sense and start-up, 1 control, 8 trials, 1 sense.
                self.assertEqual(len(ids), 45 * 17)
                self.assertEqual(len(set(ids)), len(ids))
                self.assertEqual(
                    {(j.point.corner.name, j.point.temp_c, j.point.vdd)
                     for j in jobs if j.kind == "trial"},
                    expected,
                )
                self.assertEqual(
                    {j.point.corner.sections for j in jobs if j.tup.corner in ("fs", "sf")},
                    {("mos_fs",), ("mos_sf",)},
                )
                claims = {j.tb.claim for j in jobs}
                self.assertEqual(len(claims), 1)
                self.assertIn("at all 45 tuples of the analog grid;", claims.pop())
                self.assertNotIn("three fixed tuples", bench_mod.scope_text(bench))
                self.assertNotIn("45-point grid", bench_mod.scope_text(bench))

    def test_the_full_grid_keeps_the_fixed_tuples_and_the_default_their_decks(self):
        bench = bench_mod.select_grid(self.bench, "full")
        by_name = {t.name: t for t in bench.tuples}
        for tup in self.bench.tuples:
            self.assertEqual(by_name[tup.name], tup)
        default = bench_mod.select_grid(self.bench, "fixed")
        self.assertIs(default, self.bench)
        # The deck ids of the committed three-tuple records, name for name.
        ids = {j.point.corner_id for j in self._chain_jobs(default)}
        recorded = set()
        for record in ("20261228-002950-843c4a1", "20261228-002948-843c4a1",
                       "20261228-002954-843c4a1"):
            units = SIM_DIR / bench_mod.EXPERIMENT / "corners" / record / "units"
            recorded |= {path.stem for path in units.glob("*.spice")}
        self.assertEqual(ids, recorded)

    def test_a_grid_subset_and_an_unknown_grid_say_so(self):
        full = bench_mod.select_grid(self.bench, "full")
        some = dataclasses.replace(full, tuples=full.tuples[:4])
        self.assertTrue(
            bench_mod.tuples_phrase(some).startswith("4 of the 45 tuples of the analog grid (")
        )
        four_fixed = dataclasses.replace(self.bench, tuples=full.tuples[:4])
        self.assertTrue(bench_mod.tuples_phrase(four_fixed).startswith("4 fixed tuples ("))
        with self.assertRaises(bench_mod.BenchError):
            bench_mod.select_grid(self.bench, "half")

    def test_a_worker_limit_is_staged_on_the_fleet_request(self):
        fleet = FakeFleet()
        jobs = bench_mod.startup_jobs(self.bench, self.tup, 4e-7)
        outcomes, dispatch = bench_mod.run_decks(
            jobs,
            self.pdk,
            self.root / "wide",
            hook=self.hook,
            timeout_s=7,
            submitter=fleet,
            which=lambda n: "/bin/klt",
            max_workers=10,
        )
        self.assertEqual(
            fleet.calls[0]["options"],
            {"timeout_s": 7, "ngspice_init": ["set num_threads=1"], "max_workers": 10},
        )
        self.assertEqual(dispatch["resolved"], "batch")
        self.assertTrue(all(o.result.status == "ok" for o in outcomes))

    def test_a_stated_capacity_wait_reaches_the_request_and_the_record(self):
        fleet = FakeFleet()
        jobs = bench_mod.startup_jobs(self.bench, self.tup, 4e-7)
        for stated, expected in ((None, klt_request.DEFAULT_CAPACITY_WAIT_S), (2700, 2700.0)):
            with self.subTest(stated=stated):
                outcomes, dispatch = bench_mod.run_decks(
                    jobs,
                    self.pdk,
                    self.root / f"wait-{stated}",
                    hook=self.hook,
                    timeout_s=7,
                    submitter=fleet,
                    which=lambda n: "/bin/klt",
                    capacity_wait_s=stated,
                )
                self.assertEqual(fleet.calls[-1]["batch"], {"capacity_wait_s": expected})
                self.assertEqual(dispatch["capacity_wait_s"], expected)
                self.assertTrue(all(o.result.status == "ok" for o in outcomes))

    def test_local_phase_runs_each_deck_in_its_own_directory(self):
        jobs = bench_mod.calibration_jobs(self.bench, self.tup)
        run_point = _fake_run_point(2e-12)
        calls = []

        def spy(*args, **kwargs):
            calls.append(args[2].corner_id)
            return run_point(*args, **kwargs)

        outcomes, dispatch = bench_mod.run_decks(
            jobs,
            self.pdk,
            self.root / "local",
            hook=self.hook,
            timeout_s=5,
            backend="local",
            run_point=spy,
        )
        self.assertEqual(dispatch, {"resolved": "local", "source": "flag", "requested": "local"})
        self.assertEqual(calls, [j.point.corner_id for j in jobs])
        self.assertTrue(all(o.result.status == "ok" for o in outcomes))
        self.assertTrue(
            all(
                (
                    o.files[bench_mod.NOISE_FILE]
                    if "noise" in o.job.kind
                    else o.files[bench_mod.AC_FILE]
                ).is_file()
                for o in outcomes
            )
        )
        cal = bench_mod.calibrate(self.bench, outcomes)
        self.assertLess(abs(cal["target_density_a2_hz"] / S1 - 1), 0.01)
        self.assertAlmostEqual(
            cal["amplitude_a"],
            jit.amplitude_for_density(cal["target_density_a2_hz"], self.bench.nt_s),
        )
        self.assertTrue(all(s["band_flatness_ratio"] < 1.01 for s in cal["states"].values()))

    def test_missing_output_is_an_error(self):
        run_point = _fake_run_point(2e-12)
        jobs = bench_mod.calibration_jobs(self.bench, self.tup)[:1]

        def drop(tb, pdk, point, workdir, **kwargs):
            result = run_point(tb, pdk, point, workdir, **kwargs)
            (Path(workdir) / bench_mod.NOISE_FILE).unlink()
            return result

        (outcome,) = bench_mod.run_decks(
            jobs,
            self.pdk,
            self.root / "drop",
            hook=self.hook,
            timeout_s=5,
            backend="local",
            run_point=drop,
        )[0]
        self.assertEqual(outcome.result.status, "error")
        self.assertIn("noise.txt", outcome.result.message)

    def test_multi_deck_phase_goes_to_the_fleet_as_one_request(self):
        fleet = FakeFleet()
        jobs = [
            *bench_mod.calibration_jobs(self.bench, self.tup),
            bench_mod.sense_job(self.bench, self.tup, 4e-7, "a"),
        ]
        outcomes, dispatch = bench_mod.run_decks(
            jobs,
            self.pdk,
            self.root / "fleet",
            hook=self.hook,
            timeout_s=7,
            submitter=fleet,
            which=lambda n: "/bin/klt",
        )
        self.assertEqual(len(fleet.calls), 1)
        self.assertEqual(
            [d["id"] for d in fleet.calls[0]["decks"]], [j.point.corner_id for j in jobs]
        )
        self.assertEqual(
            fleet.calls[0]["options"], {"timeout_s": 7, "ngspice_init": ["set num_threads=1"]}
        )
        self.assertEqual(
            fleet.calls[0]["batch"], {"capacity_wait_s": klt_request.DEFAULT_CAPACITY_WAIT_S}
        )
        self.assertEqual(dispatch["job_id"], "job-abc")
        self.assertEqual(dispatch["resolved"], "batch")
        self.assertTrue(all(o.result.status == "ok" for o in outcomes))
        # One payload on disk per declared output: the file klt delivered,
        # which is the file each outcome's map names.
        declared = [(d["id"], n) for d in fleet.calls[0]["decks"] for n in d["outputs"]]
        delivered = [fleet.outdirs[0] / unit / name for unit, name in declared]
        self.assertEqual(
            sorted(o.files[n] for o in outcomes for n in o.job.outputs), sorted(delivered)
        )
        self.assertTrue(all(p.is_file() and p.read_text() for p in delivered))
        payloads = sorted(
            p
            for p in (self.root / "fleet").rglob("*")
            if p.is_file() and p.name in {name for _, name in declared}
        )
        self.assertEqual(payloads, sorted(delivered))
        # A one-deck phase stays local even with a fleet present.
        (_,), single = bench_mod.run_decks(
            jobs[:1],
            self.pdk,
            self.root / "one",
            hook=self.hook,
            timeout_s=5,
            run_point=_fake_run_point(1e-12),
            submitter=fleet,
            which=lambda n: "/bin/klt",
        )
        self.assertEqual(single["resolved"], "local")
        self.assertEqual(len(fleet.calls), 1)

    def test_an_output_missing_four_ways_is_named_on_its_deck(self):
        noise, ac = bench_mod.calibration_jobs(self.bench, self.tup)[:2]
        unit = noise.point.corner_id
        for k, (lost, fleet, on_disk, message) in enumerate(
            (
                (
                    "reported missing by the worker",
                    FakeFleet(drop=(bench_mod.NOISE_FILE,)),
                    False,
                    "missing output(s): noise.txt",
                ),
                (
                    "listed as delivered but absent on disk",
                    FakeFleet(vanish=(bench_mod.NOISE_FILE,)),
                    False,
                    "missing output(s): noise.txt",
                ),
                (
                    "reported missing though on disk",
                    FakeFleet(disputed=(bench_mod.NOISE_FILE,)),
                    True,
                    "missing output(s): noise.txt",
                ),
                (
                    "its unit absent from the report",
                    FakeFleet(omit=(unit,)),
                    True,
                    f"klt sim report has no unit for {unit}; missing output(s): noise.txt",
                ),
            )
        ):
            with self.subTest(lost):
                outcomes, _ = bench_mod.run_decks(
                    [noise, ac],
                    self.pdk,
                    self.root / f"fleet-{k}",
                    hook=self.hook,
                    timeout_s=5,
                    submitter=fleet,
                    which=lambda n: "/bin/klt",
                )
                self.assertEqual(
                    (fleet.outdirs[0] / unit / bench_mod.NOISE_FILE).is_file(), on_disk
                )
                self.assertEqual(outcomes[0].result.status, "error")
                self.assertEqual(outcomes[0].result.message, message)
                self.assertEqual(outcomes[0].files, {})
                # The other deck's output is read where klt delivered it.
                self.assertEqual(
                    outcomes[1].files,
                    {
                        bench_mod.AC_FILE: fleet.outdirs[0]
                        / ac.point.corner_id
                        / bench_mod.AC_FILE
                    },
                )

    def test_no_klt_refuses_a_fleet_phase(self):
        with self.assertRaises(klt_request.KltMissing):
            bench_mod.run_decks(
                bench_mod.calibration_jobs(self.bench, self.tup),
                self.pdk,
                self.root / "noklt",
                hook=self.hook,
                timeout_s=5,
                which=lambda n: None,
            )


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        self.bench = dataclasses.replace(bench_mod.load_bench(BENCH_PATH), trials=4)
        self.tup = self.bench.tuples[0]
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        run_point = _fake_run_point(2e-12, sense_sigma=math.sqrt(S1 / (2 * self.bench.nt_s)))
        self.cal_jobs = bench_mod.calibration_jobs(self.bench, self.tup)
        hook = bench_mod.design_hook([self.bench.design.read_text()])
        pdk = dataclasses.replace(
            bench_mod.sg13g2.Sg13g2Pdk(
                name="sg13g2",
                path=self.root,
                variant="ihp-sg13g2",
                source="x",
                model_lib_rel="m",
                design_include_rel=None,
                release="0.3.0",
            )
        )
        cal, _ = bench_mod.run_decks(
            self.cal_jobs,
            pdk,
            self.root / "cal",
            hook=hook,
            timeout_s=5,
            backend="local",
            run_point=run_point,
        )
        self.calibration = bench_mod.calibrate(self.bench, cal)
        na = self.calibration["amplitude_a"]
        self.calibration["amplitude_used_a"] = na
        self.jobs = [
            *bench_mod.transient_jobs(self.bench, self.tup, na),
            bench_mod.sense_job(self.bench, self.tup, na, "b"),
        ]
        self.outcomes, _ = bench_mod.run_decks(
            self.jobs,
            pdk,
            self.root / "tran",
            hook=hook,
            timeout_s=5,
            backend="local",
            run_point=run_point,
        )
        self.after = bench_mod.delivered(self.bench, self.outcomes[-1])

    def tearDown(self):
        self.tmp.cleanup()

    def _analyse(self, control=None, trials=None, startup=None):
        control = control or next(o for o in self.outcomes if o.job.kind == "control")
        trials = trials or [o for o in self.outcomes if o.job.kind == "trial"]
        return bench_mod.analyse_tuple(
            self.bench, self.tup, self.calibration, self.after, control, trials, self.after,
            startup,
        )

    def test_the_start_up_check_is_graded_only_when_the_decks_ran(self):
        result = self._analyse(startup=STARTUP)
        check = next(
            c for c in result["checks"] if c["name"] == "starts_unforced_with_noise"
        )
        self.assertTrue(check["pass"])
        self.assertIs(result["startup"], STARTUP)
        self.assertEqual(result["trial_tstop_s"], self.tup.tstop_s)
        lines = "\n".join(
            bench_mod.render_evidence(
                "20261219-000000-abcdef0",
                {"path": "design/x.sp", "sha256": "deadbeef", "name": "x", "note": "n", "stages": 5},
                [{**result, "startup": {**STARTUP, "ramp_s": 5e-9, "window_s": 6e-8,
                                        "startup_skip_s": 2e-8, "periods_target": 250,
                                        "tuple_tstop_s": self.tup.tstop_s}}],
                self.bench.nt_s,
                [],
            )
        )
        for needle in (
            "- **Start-up**: at every tuple the ring also ran with no `.ic`",
            "- **Start-up (no `.ic`, supply ramp over 5 ns, 60 ns deck)**:",
            "  - with the calibrated noise: the ring started, its first rising edge 7.0 ns",
            "  - noise-free: the ring did not start: 0 edges of VDD/2 after the ramp",
            "  - trial transient 300 ns: the 20 ns start-up skip plus the tuple's own `tstop_s`",
            "| 7.0 ns / no |",
        ):
            self.assertIn(needle, lines)
        result = self._analyse(
            startup={"startup-noise": FAILED, "startup-quiet": STUCK}
        )
        check = next(
            c for c in result["checks"] if c["name"] == "starts_unforced_with_noise"
        )
        self.assertFalse(check["pass"])
        self.assertTrue(
            all(
                c["pass"]
                for c in result["checks"]
                if c["name"] not in ("trial_count", "starts_unforced_with_noise")
            )
        )

    def test_a_start_up_deck_that_failed_is_read_as_not_started(self):
        outcome = next(o for o in self.outcomes if o.job.kind == "trial")
        broken = dataclasses.replace(
            outcome,
            job=dataclasses.replace(outcome.job, kind="startup-noise"),
            result=dataclasses.replace(outcome.result, status="error", message="ngspice exited 1"),
        )
        s = bench_mod.startup_result(self.bench, broken)
        self.assertEqual((s["started"], s["period_s"], s["error"]), (False, None, "ngspice exited 1"))
        renamed = dataclasses.replace(broken, result=outcome.result)
        # The fake's ring runs from time zero: its edges after the 5 ns ramp count.
        s = bench_mod.startup_result(self.bench, renamed)
        self.assertTrue(s["started"])
        self.assertAlmostEqual(s["first_edge_s"] * 1e9, 5.05, places=2)
        self.assertLess(abs(s["period_s"] / 1.01e-9 - 1), 1e-3)
        self.assertEqual(s["deck_sha256"], bench_mod._deck_sha(outcome))

    def _with_control(self, **changes):
        """The bench measuring its control, the first record's nominal row
        changed by ``changes``."""
        committed, *rest = self.bench.candidates
        rows = {
            name: dict(row, **changes.get(name, {}))
            for name, row in committed.control["tuples"].items()
        }
        control = {
            **committed.control,
            "tuples": rows,
            **{k: v for k, v in changes.items() if k in committed.control},
        }
        return bench_mod.select_candidate(
            dataclasses.replace(
                self.bench, candidates=(dataclasses.replace(committed, control=control), *rest)
            ),
            "committed",
        )

    def test_the_first_record_grades_every_noise_off_run_and_the_control(self):
        def failing(result):
            return {c["name"] for c in result["checks"] if not c["pass"]}

        quiet = next(o for o in self.outcomes if o.job.kind == "control")
        trials = [o for o in self.outcomes if o.job.kind == "trial"]

        def as_control(bench):
            return bench_mod.analyse_tuple(
                bench, self.tup, self.calibration, self.after, quiet, trials, self.after
            )

        # Not the control: its noise-off level is graded, nothing is reproduced.
        result = self._analyse()
        self.assertNotIn("noise_off_at_first_record_level", failing(result))
        self.assertNotIn(
            "control_reproduces_first_record", [c["name"] for c in result["checks"]]
        )
        lines = "\n".join(bench_mod._tuple_lines(result))
        self.assertIn(
            "Against the first record `20261219-023203-028e888`**: noise-off `sigma_1` "
            f"{bench_mod._sci(0.0, 3)} s beside the recorded 1.215e-16 s; not the control, so no "
            "reproduction is asked of this cell",
            lines,
        )
        check = next(c for c in result["checks"] if c["name"] == "noise_off_at_first_record_level")
        self.assertTrue(check["pass"])
        self.assertIn(
            "noise-off sigma_1 0 s <= 1.215e-15 s (10 x the first record's 1.215e-16 s at this "
            "tuple, 20261219-023203-028e888)",
            check["detail"],
        )
        # A noise-off run above the first record's level is graded against it.
        trial = next(o for o in self.outcomes if o.job.kind == "trial")
        self.assertIn("noise_off_at_first_record_level", failing(self._analyse(control=trial)))

        # The control with the first record's own rows: the synthetic ring sits
        # within 0.26 % of the recorded values, but a tolerance tighter than that
        # is not met. `a` is asked of the control alone.
        control = self._with_control(reproduction_tolerance=1e-3)
        result = as_control(control)
        self.assertEqual(
            failing(result), {"trial_count", "control_reproduces_first_record"}
        )
        self.assertEqual(result["first_record"]["record"], "20261219-023203-028e888")
        detail = next(
            c["detail"] for c in result["checks"] if c["name"] == "control_reproduces_first_record"
        )
        self.assertIn(f"`E_cycle` {bench_mod._fj(result['pooled']['e_cycle_j'])} against the recorded 11.301 fJ (-", detail)
        self.assertIn("period 1010.002 ps against the recorded 1011.006 ps (-0.099%); both within 0.1% of 20261219-023203-028e888", detail)

        # The synthetic ring's own account, at a 1 % tolerance: every check passes.
        p, a = result["pooled"], result["a"]
        control = self._with_control(
            reproduction_tolerance=0.01,
            noise_off_max_multiple=1.5,
            nominal={
                "a": a["mean"],
                "a_interval": [a["mean"] - 1.0, a["mean"] + 1.0],
                "e_cycle_j": p["e_cycle_j"],
                "period_s": p["period_s"],
                "noise_off_sigma_1_s": 0.0,
            },
        )
        result = as_control(control)
        self.assertEqual(failing(result), {"trial_count"})
        lines = "\n".join(bench_mod._tuple_lines(result))
        self.assertIn(
            f"control `E_cycle` {bench_mod._fj(p['e_cycle_j'])} beside the recorded "
            f"{bench_mod._fj(p['e_cycle_j'])}, period {bench_mod._ps(p['period_s'])} beside "
            f"the recorded {bench_mod._ps(p['period_s'])}, `a` {a['mean']:.2f} within the "
            "recorded 95 % interval [",
            lines,
        )
        self.assertIn("PASS `control_reproduces_first_record`", "\n".join(
            bench_mod.render_evidence("x", {"path": "d", "sha256": "s", "name": "n", "note": "n",
                                            "stages": 5},
                                      [{**result, "startup": {**STARTUP, "ramp_s": 5e-9,
                                                              "window_s": 6e-8, "startup_skip_s": 2e-8,
                                                              "periods_target": 250,
                                                              "tuple_tstop_s": self.tup.tstop_s}}],
                                      self.bench.nt_s, [])))

        # `a` outside the recorded interval fails its own check.
        control = self._with_control(
            reproduction_tolerance=0.01,
            nominal={
                "a": a["mean"],
                "a_interval": [a["mean"] + 5.0, a["mean"] + 6.0],
                "e_cycle_j": p["e_cycle_j"],
                "period_s": p["period_s"],
                "noise_off_sigma_1_s": 0.0,
            },
        )
        result = as_control(control)
        self.assertEqual(failing(result), {"trial_count", "control_a_within_recorded_interval"})

    def test_measured_a_matches_the_synthetic_ring(self):
        result = self._analyse()
        sigma1, period, power = 2e-12, 1.01e-9, VDD * 9.3e-6
        expected = jit.jitter_energy_constant(jit.random_walk_rate(sigma1, period), power, 298.15)
        self.assertLess(abs(result["a"]["mean"] / expected - 1), 0.12)
        self.assertTrue(result["a"]["lo"] <= expected <= result["a"]["hi"])
        self.assertEqual(result["a"]["n"], 4)
        self.assertAlmostEqual(result["pooled"]["e_cycle_j"], power * period)
        self.assertLess(abs(result["pooled"]["accumulation_exponent"] - 1.0), 0.25)
        self.assertEqual(len(result["runs"]), 4)
        self.assertEqual(len({r["edges_sha256"] for r in result["runs"]}), 4)
        self.assertTrue(all(r["stats"]["n_periods"] == 259 for r in result["runs"]))

    def test_checks_pass_on_a_good_run(self):
        checks = self._analyse()["checks"]
        names = {c["name"] for c in checks}
        self.assertEqual(
            names,
            {
                "oscillates_rail_to_rail",
                "noise_off_no_accumulated_jitter",
                "noise_off_at_first_record_level",
                "trials_distinct",
                "white_jitter_accumulation",
                "calibration_reproduces_noise_band",
                "pull_down_band_is_white",
                "pull_up_band_is_white",
            }
            | {"trial_count"},
        )
        self.assertEqual(
            [c["name"] for c in checks if not c["pass"]],
            ["trial_count"],
            "four trials are fewer than the eight the spec asks for",
        )

    def test_a_jittery_control_fails_the_noise_off_check(self):
        jittery = next(o for o in self.outcomes if o.job.kind == "trial")
        control = dataclasses.replace(jittery, job=dataclasses.replace(jittery.job, kind="control"))
        check = next(
            c
            for c in self._analyse(control=control)["checks"]
            if c["name"] == "noise_off_no_accumulated_jitter"
        )
        self.assertFalse(check["pass"])
        self.assertIn("exceeds", check["detail"])

    def test_an_injected_density_off_target_fails_the_calibration_check(self):
        after = {"by_node_a2_hz": [2 * S1 for _ in range(self.bench.nodes)], "median_a2_hz": 2 * S1}
        control = next(o for o in self.outcomes if o.job.kind == "control")
        trials = [o for o in self.outcomes if o.job.kind == "trial"]
        check = next(
            c
            for c in bench_mod.analyse_tuple(
                self.bench, self.tup, self.calibration, after, control, trials, after
            )["checks"]
            if c["name"] == "calibration_reproduces_noise_band"
        )
        self.assertFalse(check["pass"])
        self.assertIn("2.000", check["detail"])

    def test_planning_statement_names_the_tuple_and_the_floor(self):
        result = self._analyse()
        lines = "\n".join(
            bench_mod.render_evidence(
                "20261219-000000-abcdef0",
                {
                    "path": "design/starved-ring/sro_ring.sp",
                    "sha256": "deadbeef",
                    "name": "bench.json default",
                    "note": bench_mod.DEFAULT_CANDIDATE_NOTE,
                    "stages": 5,
                },
                [result],
                self.bench.nt_s,
                [
                    {"phase": "cal-nominal", "resolved": "batch", "job_id": "job-1"},
                    {"phase": "sense-a-nominal", "resolved": "local"},
                ],
            )
        )
        self.assertNotIn("Start-up", lines)
        self.assertIn("| not run |", lines)
        self.assertIn("5 series-starved `sg13_lv` inverters", lines)
        self.assertIn(
            "cal-nominal: batch job job-1; sense-a-nominal: local `ngspice -b` on the "
            "submitting host",
            lines,
        )
        for needle in (
            "CHARACTERIZATION, not acceptance",
            "Transient-noise trials",
            "deadbeef",
            "`tt` / 25 C / 1.20 V",
            "8.0 MHz floor is",
            "trnoise exposes no seed",
            "| 4 |",
            "Noise-off control",
            "Planning window (DR-0001)",
        ):
            self.assertIn(needle, lines)
        self.assertIn("outside" if not result["planning"]["floor_inside"] else "inside", lines)


class BindingTests(unittest.TestCase):
    """Which tuple a full-grid record names, on results with known counts."""

    @staticmethod
    def _tuple(name, corner, temp_c, vdd, a, half, *, ok=True):
        power, energy = 1e-5, 6e-15
        return {
            "tuple": name, "corner": corner, "temp_c": temp_c, "vdd": vdd,
            "a": {"mean": a, "lo": a - half, "hi": a + half},
            "pooled": {"e_cycle_j": energy, "power_w": power, "period_s": energy / power},
            "planning": jit.planning_window(a, energy, temp_c + 273.15, power),
            "checks": [{"name": "some_check", "pass": ok, "detail": ""}],
        }

    def test_the_most_rings_bind_and_the_near_and_unmeasured_ones_are_named(self):
        tup = bench_mod.Tuple("lost", "fs", 125.0, 1.08, 1e-7)
        results = [
            self._tuple("slow_hot_low", "ss", 125.0, 1.08, 12.0, 0.1),
            self._tuple("cold", "ss", -40.0, 1.08, 6.0, 0.5),
            self._tuple("near", "sf", -40.0, 1.08, 6.2, 0.5, ok=False),
            bench_mod.failed_tuple(tup, "cal", jit.TraceError("timed out")),
        ]
        b = bench_mod.binding_summary(results)
        self.assertEqual((b["tuple"], b["is_expected"]), ("cold", False))
        self.assertEqual(b["rings"], results[1]["planning"]["rings_needed"])
        self.assertEqual(b["within_interval"], ["near"])
        self.assertEqual(b["not_measured"], ["lost"])
        self.assertEqual(b["expected"]["tuple"], "slow_hot_low")
        text = "\n".join(bench_mod.render_grid(results, b, None))
        self.assertIn("**not** the tuple the spec expects", text)
        self.assertIn("could be the binding one", text)
        # A failing tuple still binds by its number, and the record says so.
        results[2] = self._tuple("near", "sf", -40.0, 1.08, 5.0, 0.1, ok=False)
        b = bench_mod.binding_summary(results)
        self.assertEqual((b["tuple"], b["binding_among_passing"]), ("near", "cold"))
        self.assertIn("fails at least one bench check",
                      "\n".join(bench_mod.render_grid(results, b, None)))
        self.assertIsNone(bench_mod.binding_summary(results[3:]))

    def test_instance_hours_add_up_every_job_and_never_guess(self):
        shard = lambda i, s: {  # noqa: E731
            "job_id": f"j{i}", "remote": {"instance_type": "m6i.4xlarge", "elapsed_seconds": s}
        }
        report = {"environment": {"remote": {"split": True, "shards": [shard(1, 1800), shard(2, 900)]}}}
        self.assertEqual(
            [j["elapsed_seconds"] for j in klt_request.job_times(report)], [1800.0, 900.0]
        )
        single = {"environment": {"remote": {"job_id": "j3", "elapsed_seconds": 900}}}
        self.assertEqual(klt_request.job_times(single)[0]["job_id"], "j3")
        self.assertEqual(klt_request.job_times({}), [])
        with tempfile.TemporaryDirectory() as tmp:
            run = mock.Mock(workspace=Path(tmp), dispatches=[
                {"phase": "cal", "resolved": "batch"}, {"phase": "tran", "resolved": "batch"},
            ])
            for phase, body in (("cal", single), ("tran", report)):
                out = Path(tmp) / phase / "klt" / klt_request.ARTIFACTS_DIRNAME
                out.mkdir(parents=True)
                (out / klt_request.REPORT_FILENAME).write_text(json.dumps(body))
            self.assertEqual(bench_mod.fleet_time(run)["instance_hours"], 1.0)
            (Path(tmp) / "cal" / "klt" / "klt" / klt_request.REPORT_FILENAME).unlink()
            time = bench_mod.fleet_time(run)
            self.assertIsNone(time["instance_hours"])
            self.assertEqual((time["known_instance_hours"], time["unknown_jobs"]), (0.75, 1))
            # An earlier submission of a phase counts beside the one that finished it.
            (Path(tmp) / "tran" / "klt" / "klt-report-prior-1.json").write_text(json.dumps(single))
            run.dispatches = [
                {"phase": "tran", "resolved": "batch", "prior_report": "klt-report-prior-1.json"},
                {"phase": "tran", "resolved": "batch"},
            ]
            self.assertEqual(bench_mod.fleet_time(run)["instance_hours"], 1.0)
            # The final report can also list a shard from the first attempt.
            previous = Path(tmp) / "tran" / "klt" / "klt-report-prior-1.json"
            previous.write_text(json.dumps({"environment": {"remote": {
                "split": True, "shards": [shard(1, None), shard(3, 900)],
            }}}))
            time = bench_mod.fleet_time(run)
            self.assertEqual(time["instance_hours"], 1.0)
            self.assertCountEqual([j["job_id"] for j in time["jobs"]], ["j1", "j2", "j3"])
            run.dispatches = [{"phase": "cal", "resolved": "local"}]
            self.assertIsNone(bench_mod.fleet_time(run))


class BenchCase(unittest.TestCase):
    """A temporary copy of the experiment, run with the simulator and the
    fleet injected."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        sim = self.root / "sim"
        (sim / bench_mod.EXPERIMENT).mkdir(parents=True)
        shutil.copytree(
            SIM_DIR / bench_mod.EXPERIMENT / "testbench", sim / bench_mod.EXPERIMENT / "testbench"
        )
        shutil.copytree(SIM_DIR.parent / "design", self.root / "design")
        bench_path = sim / bench_mod.EXPERIMENT / "testbench" / bench_mod.BENCH_FILENAME
        raw = json.loads(bench_path.read_text())
        raw["transient"]["sense_tstop_s"] = 3.0e-8
        bench_path.write_text(json.dumps(raw))
        shutil.copy(SIM_DIR / "pdk.json", sim / "pdk.json")
        shutil.copy(SIM_DIR / "toolchain.json", sim / "toolchain.json")
        self.variant = _fake_pdk.write_fake_pdk(self.root)
        self.env = _fake_pdk.env(self.variant)
        self.env.__enter__()
        self.sim = sim

    def tearDown(self):
        self.env.__exit__()
        self.tmp.cleanup()

    def _run(self, **kwargs):
        injections = dict(
            backend="local",
            which=lambda name: f"/fake/bin/{name}",
            osdi_support=lambda: (True, "fake osdi"),
            ngspice_version=lambda: "ngspice-47",
            run_point=_fake_run_point(2e-12, sense_sigma=math.sqrt(S1 / (2 * NT))),
        )
        trials = kwargs.pop("trials", 8)
        injections.update(kwargs)
        return bench_mod.run_bench(
            self.sim, self.root / "scratch", trials=trials, **injections
        )

    def _record(self, report) -> Path:
        return self.sim / bench_mod.EXPERIMENT / "records" / f"{report['record_id']}.md"


class EndToEndTests(BenchCase):
    """The whole bench from the configuration to the record."""

    def test_no_write_run_passes_and_records_nothing(self):
        report = self._run(no_write=True)
        self.assertEqual(report["status"], "pass", report.get("reason"))
        self.assertFalse((self.sim / bench_mod.EXPERIMENT / "records").exists())
        self.assertFalse((self.sim / bench_mod.EXPERIMENT / "corners").exists())
        self.assertTrue(all(c["pass"] for c in report["checks"] if c["name"] != "trial_count"))

    def test_recorded_run_writes_an_append_only_record(self):
        report = self._run(trials=8)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        experiment = self.sim / bench_mod.EXPERIMENT
        record = experiment / "records" / f"{report['record_id']}.md"
        self.assertTrue(record.is_file())
        text = record.read_text()
        for needle in (
            "CHARACTERIZED",
            "Transient-noise trials",
            "CHARACTERIZATION, not acceptance",
            "`ss` / 125 C / 1.08 V",
            "`ff` / -40 C / 1.32 V",
            "trnoise exposes no seed",
            "Subset of the mandated PVT matrix",
            "ngspice-47",
            "sim/jitter-energy/testbench/bench.json",
            "- **Start-up**: at every tuple the ring also ran with no `.ic`",
            "PASS `starts_unforced_with_noise`",
        ):
            self.assertIn(needle, text)
        self.assertNotIn("five series-starved", text)
        bundle = experiment / "corners" / report["record_id"]
        self.assertFalse((bundle / "INCOMPLETE").exists())
        self.assertTrue((bundle / "design-snapshot.sp").is_file())
        self.assertTrue((bundle / "evidence" / "jitter-energy.json").is_file())
        self.assertEqual(len(list((bundle / "evidence" / "edges").glob("*.txt"))), 24)
        # 12 calibration decks, 3 sense runs before the correction each beside
        # its two start-up decks, then per tuple the control, 8 trials and the
        # sense run after it.
        self.assertEqual(
            len(list((bundle / "units").glob("*.spice"))), 12 + 3 * 3 + 3 * (1 + 8 + 1)
        )
        evidence = json.loads((bundle / "evidence" / "jitter-energy.json").read_text())
        self.assertEqual(evidence["design"]["stages"], 5)
        self.assertEqual(evidence["design"]["name"], "bench.json default")
        self.assertEqual(evidence["design"]["path"], "design/starved-ring/sro_ring.sp")
        self.assertTrue(all(r["startup"]["startup-noise"]["started"] for r in evidence["tuples"]))
        # Append-only: the same record is never rewritten.
        before = record.read_text()
        with self.assertRaises(report_mod.RecordExists):
            report_mod.write_record(
                {"record_id": report["record_id"], "experiment": bench_mod.EXPERIMENT}, experiment
            )
        self.assertEqual(record.read_text(), before)
        self.assertTrue(
            all(r["a"]["lo"] <= r["a"]["mean"] <= r["a"]["hi"] for r in report["tuples"])
        )

    def test_a_stalled_trial_aborts_with_the_reason_on_the_report(self):
        # entropy.jitter_variance raises on the three edges of a stalled ring;
        # the abort path must take it, not let it out of run_bench.
        healthy = _fake_run_point(2e-12, sense_sigma=math.sqrt(S1 / (2 * NT)))

        def stalled_trial(tb, pdk, point, workdir, **kwargs):
            result = healthy(tb, pdk, point, workdir, **kwargs)
            if tb.name.endswith("-trial"):
                wave = _wave_text([0.0, 1.01e-9, 2.02e-9], 1.01e-9, point.vdd)
                Path(result.deck_path).with_name(bench_mod.WAVE_FILE).write_text(wave)
            return result

        report = self._run(trials=2, run_point=stalled_trial)
        self.assertEqual((report["status"], report["exit"]), ("fail", bench_mod.EXIT_FAIL))
        self.assertIn("TraceError: need at least 9 edge times, got 3", report["reason"])
        corners_dir = self.sim / bench_mod.EXPERIMENT / "corners"
        marker = corners_dir / report["record_id"] / "INCOMPLETE"
        self.assertIn(report["reason"], marker.read_text())
        self.assertFalse((self.sim / bench_mod.EXPERIMENT / "records").exists())

    def test_a_failed_check_makes_the_record_fail(self):
        # A jittery "control" (the fake ignores na=0): the noise-off check fails.
        def jittery_control(tb, pdk, point, workdir, **kwargs):
            if tb.params.get("na") == 0.0:
                tb = dataclasses.replace(tb, params={**tb.params, "na": 1e-7})
            return _fake_run_point(2e-12, sense_sigma=math.sqrt(S1 / (2 * NT)))(
                tb, pdk, point, workdir, **kwargs
            )

        report = self._run(trials=8, run_point=jittery_control)
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["exit"], bench_mod.EXIT_FAIL)
        text = (
            self.sim / bench_mod.EXPERIMENT / "records" / f"{report['record_id']}.md"
        ).read_text()
        self.assertIn("**FAIL**", text)

    def test_a_full_grid_records_every_tuple_and_a_failed_one_as_failed(self):
        healthy = _fake_run_point(2e-12, sense_sigma=math.sqrt(S1 / (2 * NT)))
        phases = []
        real = bench_mod.run_decks

        def run_decks(jobs, *args, **kwargs):
            phases.append(len(jobs))
            return real(jobs, *args, **kwargs)

        def one_bad_deck(tb, pdk, point, workdir, **kwargs):
            result = healthy(tb, pdk, point, workdir, **kwargs)
            # One calibration deck errors at one tuple; one trial of another
            # comes back from a ring that stalled.
            if point.corner_id == "fs-cal-pull_up-ac_125c_1.08v":
                result.status, result.message = "error", "ngspice exited 1"
            if point.corner_id == "sf_-40c_1.32v_seed1":
                wave = _wave_text([0.0, 1.01e-9, 2.02e-9], 1.01e-9, point.vdd)
                Path(result.deck_path).with_name(bench_mod.WAVE_FILE).write_text(wave)
            return result

        with mock.patch.object(bench_mod, "run_decks", run_decks):
            report = self._run(
                trials=1, grid="full", candidate="l050-3s", run_point=one_bad_deck,
            )
        # Three phases for the whole grid; the failed tuple leaves the later two.
        self.assertEqual(phases, [45 * 4, 44 * 3, 44 * 3])
        self.assertEqual((report["status"], report["exit"]), ("fail", bench_mod.EXIT_FAIL))
        self.assertEqual(
            [r["tuple"] for r in report["tuples"] if r.get("failed")],
            ["fs_125c_1.08v", "sf_-40c_1.32v"],
        )
        self.assertEqual(len([c for c in report["checks"] if c["name"] == "tuple_measured"]), 2)
        binding = report["binding"]
        self.assertEqual(binding["not_measured"], ["fs_125c_1.08v", "sf_-40c_1.32v"])
        experiment = self.sim / bench_mod.EXPERIMENT
        text = (experiment / "records" / f"{report['record_id']}.md").read_text()
        self.assertIn("**Status**: fail", text)
        self.assertIn("at all 45 tuples of the analog grid;", text)
        self.assertIn("all 45 combinations present", text)
        self.assertNotIn("three fixed tuples", text)
        self.assertNotIn("45-point grid", text)
        self.assertIn("- **Binding tuple (most rings)**: `", text)
        self.assertIn(
            "- **Not measured**: `fs` / 125 C / 1.08 V, `sf` / -40 C / 1.32 V. No ring count", text
        )
        self.assertIn("- **Instance-hours**: none", text)
        grid = text.split("### Rings needed across the grid")[1].split("### Summary per tuple")[0]
        rows = [line.split("|")[1] for line in grid.splitlines() if line.startswith("| `")]
        self.assertEqual((len(rows), len(set(rows))), (45, 45))
        self.assertEqual(grid.count("**FAIL** `tuple_measured`"), 2)
        self.assertIn("ngspice exited 1", text)
        evidence = json.loads(
            (experiment / "corners" / report["record_id"] / "evidence" / "jitter-energy.json")
            .read_text()
        )
        self.assertEqual(len({r["tuple"] for r in evidence["tuples"]}), 45)
        # The start-up decks went to the tuples that passed calibration only.
        self.assertIn(
            "- **Start-up**: at 44 of 45 tuples (not at `fs` / 125 C / 1.08 V, where calibration "
            "failed) the ring also ran", text
        )
        self.assertNotIn("**Start-up**: at every tuple", text)

    def test_one_trial_has_no_interval_and_the_evidence_is_strict_json(self):
        report = self._run(trials=1, grid="full", tuples="nominal", candidate="l050-3s")
        record = self._record(report)
        evidence = strict_json.loads_strict(
            (record.parent.parent / "corners" / report["record_id"] / "evidence"
             / "jitter-energy.json").read_text()
        )
        a = evidence["tuples"][0]["a"]
        self.assertEqual([a[k] for k in ("n", "sd", "se", "t", "lo", "hi")], [1] + [None] * 5)
        self.assertIsNone(evidence["binding"]["rings_interval"])
        self.assertEqual(evidence["binding"]["no_interval"], ["nominal"])
        text = record.read_text()
        self.assertIn("before rounding up; no interval: one trial)", text)
        self.assertIn("| unavailable |", text)
        self.assertIn("95 % interval unavailable over 1 trial;", text)
        self.assertNotIn("over the 95 % interval of `a`", text)
        self.assertNotIn("no other tuple reaches its count", text)
        self.assertIn("**Start-up**: at every tuple", text)
        self.assertIn("unavailable", bench_mod.format_report(report))

    def test_recorded_decks_include_their_stimulus_inside_the_bundle(self):
        report = self._run(trials=2)
        experiment = self.sim / bench_mod.EXPERIMENT
        self.assertTrue((experiment / "records" / f"{report['record_id']}.md").is_file())
        units = experiment / "corners" / report["record_id"] / "units"
        fragments = {path.name: path.read_bytes() for path in (experiment / "testbench").glob("*.sp")}
        self.assertEqual(
            sorted(path.name for path in (units / "frozen").iterdir()),
            ["cell.sp", "ring.sp", "ring_startup.sp"],
        )
        decks = sorted(units.glob("*.spice"))
        # 12 calibration decks, 3 sense runs before the correction each beside
        # its two start-up decks, then per tuple the control, 2 trials and the
        # sense run after it.
        self.assertEqual(len(decks), 12 + 3 * 3 + 3 * (1 + 2 + 1))
        for deck in decks:
            with self.subTest(deck=deck.name):
                text = deck.read_text()
                includes = [
                    line.split('"')[1]
                    for line in text.splitlines()
                    if line.startswith(".include ")
                ]
                # The PDK's files stay at their installed paths; the bench's
                # own stimulus is the one relative include, resolved here
                # from the bundle alone.
                stimulus = [i for i in includes if not i.startswith(("/", "$"))]
                self.assertEqual(len(stimulus), 1, includes)
                self.assertEqual(
                    (units / stimulus[0]).read_bytes(), fragments[Path(stimulus[0]).name]
                )
                self.assertNotIn(str(self.root / "scratch"), text)

    def test_a_candidate_is_measured_under_its_own_name(self):
        report = self._run(trials=8, tuples="nominal", candidate="l050-3s")
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual(report["design"]["name"], "l050-3s")
        self.assertEqual(report["design"]["stages"], 3)
        self.assertTrue(report["design"]["path"].endswith("design/starved-ring/candidates/l050-3s.sp"))
        experiment = self.sim / bench_mod.EXPERIMENT
        text = (experiment / "records" / f"{report['record_id']}.md").read_text()
        self.assertIn("- **Candidate**: `l050-3s` -- three stages", text)
        self.assertIn("candidate cell l050-3s at one fixed tuple (nominal)", text)
        self.assertIn("-- 3 series-starved `sg13_lv` inverters in the ring", text)
        bundle = experiment / "corners" / report["record_id"]
        evidence = json.loads((bundle / "evidence" / "jitter-energy.json").read_text())
        self.assertEqual(evidence["design"]["stages"], 3)
        sense = (bundle / "units" / "tt-sense-a_25c_1.20v.spice").read_text()
        self.assertIn("i(v.xr.vsen3)", sense)
        self.assertNotIn("i(v.xr.vsen4)", sense)
        self.assertIn("X3 out  n2   vdd sro_cell", (bundle / "design-snapshot.sp").read_text())
        rendered = bench_mod.format_report(report)
        self.assertIn("candidate: l050-3s (", rendered)

    def test_the_trial_transient_holds_250_unforced_periods(self):
        report = self._run(trials=1, tuples="nominal", no_write=True)
        # The fake ring runs at 1.01 ns: 20 ns + 250 x 1.01 ns = 272.6 ns.
        self.assertEqual(report["tuples"][0]["trial_tstop_s"], 2.73e-7)
        self.assertLess(report["tuples"][0]["trial_tstop_s"], report["tuples"][0]["startup"]["tuple_tstop_s"])

    def test_a_ring_that_does_not_start_unforced_is_reported_and_still_measured(self):
        real = _fake_run_point(2e-12, sense_sigma=math.sqrt(S1 / (2 * NT)))

        def stuck_start(tb, pdk, point, workdir, **kwargs):
            result = real(tb, pdk, point, workdir, **kwargs)
            if "t_ramp" in tb.params:
                # The output follows the supply to a level and stays there.
                (Path(result.deck_path).parent / "wave.txt").write_text(
                    f"0 0\n5e-9 {0.49 * point.vdd:.9e}\n6e-8 {0.49 * point.vdd:.9e}\n"
                )
            return result

        report = self._run(trials=8, tuples="nominal", run_point=stuck_start)
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["exit"], bench_mod.EXIT_FAIL)
        self.assertEqual(
            [c["name"] for c in report["checks"] if not c["pass"]],
            ["starts_unforced_with_noise"],
        )
        result = report["tuples"][0]
        self.assertFalse(result["startup"]["startup-noise"]["started"])
        self.assertEqual(result["trial_tstop_s"], result["startup"]["tuple_tstop_s"])
        self.assertTrue(result["a"]["lo"] <= result["a"]["mean"] <= result["a"]["hi"])
        experiment = self.sim / bench_mod.EXPERIMENT
        text = (experiment / "records" / f"{report['record_id']}.md").read_text()
        self.assertIn("**FAIL** `starts_unforced_with_noise`", text)
        self.assertIn("-- it needs a forced initial condition", text)
        self.assertIn("| no / no |", text)
        self.assertIn("(the unforced ring gave no period)", text)

    def test_an_unusable_measurement_fails_its_own_tuple_alone(self):
        healthy = _fake_run_point(2e-12, sense_sigma=math.sqrt(S1 / (2 * NT)))
        bad = "fs_125c_1.08v"
        silent = _sense_text(0.0, 2e-8, 4e-8)
        edges = [i * 1.01e-9 for i in range(260)]
        cases = (
            ("fs-cal-pull_up-noise_125c", bench_mod.NOISE_FILE, "", "cal", "noise export is empty"),
            ("fs-cal-pull_up-ac_125c", bench_mod.AC_FILE, "", "cal", "at least two points"),
            ("fs-sense-a_125c", bench_mod.SENSE_FILE, silent, "sense-a", "carries no noise"),
            ("fs_125c", bench_mod.WAVE_FILE, _wave_text(edges, 1.01e-9, 1.08), "tran", "exactly periodic"),
        )
        for prefix, name, text, phase, reason in cases:

            def one_bad_tuple(tb, pdk, point, workdir, **kwargs):
                result = healthy(tb, pdk, point, workdir, **kwargs)
                if point.corner_id.startswith(prefix):
                    Path(result.deck_path).with_name(name).write_text(text)
                return result

            with self.subTest(deck=prefix):
                report = self._run(
                    grid="full", tuples=f"nominal,{bad}", candidate="l050-3s",
                    run_point=one_bad_tuple,
                )
                self.assertEqual(report["status"], "fail", report.get("reason"))
                good, failed = sorted(report["tuples"], key=lambda r: r["tuple"] == bad)
                self.assertTrue(all(c["pass"] for c in good["checks"]))
                self.assertGreater(good["a"]["mean"], 0.0)
                self.assertEqual(failed["failed"]["phase"], phase)
                self.assertIn(reason, failed["failed"]["reason"])
                self.assertEqual(
                    [(c["name"], c["pass"]) for c in failed["checks"]], [("tuple_measured", False)]
                )
                self.assertEqual(report["binding"]["tuple"], "nominal")
                self.assertIn("**Status**: fail", self._record(report).read_text())

    def test_a_start_up_deck_that_did_not_run_fails_the_record(self):
        healthy = _fake_run_point(2e-12, sense_sigma=math.sqrt(S1 / (2 * NT)))

        def timed_out(tb, pdk, point, workdir, **kwargs):
            result = healthy(tb, pdk, point, workdir, **kwargs)
            if point.corner_id == "tt-startup-quiet_25c_1.20v":
                result.status, result.message = "error", "ngspice timed out after 600s"
            return result

        report = self._run(
            grid="full", tuples="nominal", candidate="l050-3s", run_point=timed_out
        )
        self.assertEqual((report["status"], report["exit"]), ("fail", bench_mod.EXIT_FAIL))
        self.assertEqual(
            [c["name"] for c in report["checks"] if not c["pass"]], ["starts_unforced_with_noise"]
        )
        self.assertGreater(report["tuples"][0]["a"]["mean"], 0.0)
        self.assertIn("**FAIL** `starts_unforced_with_noise`", self._record(report).read_text())

    def test_a_truncated_startup_export_is_not_a_quiet_non_start(self):
        healthy = _fake_run_point(2e-12, sense_sigma=math.sqrt(S1 / (2 * NT)))

        def trace(tb, pdk, point, workdir, **kwargs):
            result = healthy(tb, pdk, point, workdir, **kwargs)
            if point.corner_id == f"tt-startup-{kind}_25c_1.20v":
                (Path(workdir) / bench_mod.WAVE_FILE).write_text(
                    f"0 0\n{end / 2} 0.58\n{end} 0.58\n"
                )
            return result

        for kind, end in (("quiet", 1e-15), ("noise", 1e-15), ("quiet", 6e-9), ("quiet", 60e-9)):
            with self.subTest(kind=kind, end=end):
                report = self._run(grid="full", tuples="nominal", run_point=trace)
                check = next(c for c in report["checks"] if c["name"] == "starts_unforced_with_noise")
                if end == 60e-9:
                    self.assertTrue(check["pass"])
                    self.assertIn("noise-free the ring did not start", check["detail"])
                    self.assertEqual(report["status"], "characterized")
                else:
                    self.assertFalse(check["pass"])
                    self.assertIn("start-up", check["detail"])
                    self.assertIn("truncated", check["detail"])
                    self.assertEqual(report["status"], "fail")

    def test_a_resumed_phase_records_the_jobs_of_its_earlier_submission(self):
        scratch = self.root / "finished"
        (scratch / "cal" / "klt").mkdir(parents=True)
        shard = lambda i, version: {  # noqa: E731
            "job_id": f"old-{i}", "unit_ids": [f"u{i}"],
            "worker_pdk": {"install": {"version": version}} if version else None,
        }
        for version, drifted in (("0.3.0", False), ("0.2.0", True)):
            units = [{"id": "u1", "exit_code": 0}, {"id": "u2", "exit_code": None}]
            prior = {"units": units, "environment": {"engine_version": "47", "remote": {
                "split": True, "shard_count": 2, "shards": [shard(1, version), shard(2, None)],
            }}}
            (scratch / "cal" / "klt" / "klt-report-prior-1.json").write_text(json.dumps(prior))
            dispatch = {
                "resolved": "batch", "source": "default", "requested": None, "replayed": True,
                "job_id": "new", "engine_version": "47",
                "worker_pdk": {"install": {"version": "0.3.0"}},
            }
            run = bench_mod.BenchRun(
                bench_mod.EXPERIMENT, self.sim, None, error=jit.TraceError,
                run_decks=None, timeout_s=1, resume=scratch,
            )
            run.workspace, run.bundle, run.pdk, run.hook = scratch, None, None, None
            run.toolchain = {"pins": {"pdk_version": "0.3.0", "ngspice_min_major": 46}}
            with (
                self.subTest(version=version),
                mock.patch.object(bench_mod, "replay_decks", return_value=([], dispatch)),
            ):
                run.phase("cal", [])
                self.assertEqual(
                    [d.get("job_ids") or d["job_id"] for d in run.dispatches],
                    [["old-1", "old-2"], "new"],
                )
                self.assertEqual(run.drift_refused(), drifted)
                self.assertIn("an earlier submission of this phase",
                              bench_mod.phase_lines(run.dispatches))

    def test_worker_drift_in_an_earlier_phase_is_refused_or_recorded(self):
        real = bench_mod.run_decks
        phases = ["cal-nominal", "sense-a-nominal", "tran-nominal"]

        def as_fleet_jobs(versions):
            """``run_decks`` as if each phase had run on the fleet: the decks
            still run locally, but each phase reports the next worker PDK
            release of ``versions``."""
            seen = []

            def run_decks(jobs, pdk, workdir, **kwargs):
                outcomes, _ = real(jobs, pdk, workdir, **kwargs)
                version = versions[min(len(seen), len(versions) - 1)]
                seen.append(version)
                dispatch = {
                    "resolved": klt_request.BATCH,
                    "source": "auto",
                    "requested": None,
                    "job_id": f"job-{len(seen)}",
                    "engine_version": "47",
                    "worker_pdk": {"install": {"version": version}},
                }
                for o in outcomes:
                    o.result.dispatch = dict(dispatch)
                return outcomes, dispatch

            return run_decks, seen

        for versions in (["0.2.0", "0.3.0", "0.3.0"], ["0.3.0", "0.3.0", "0.2.0"]):
            phase = phases[versions.index("0.2.0")]
            with self.subTest(drift_in=phase):
                run_decks, seen = as_fleet_jobs(versions)
                with mock.patch.object(bench_mod, "run_decks", run_decks):
                    report = self._run(trials=2, tuples="nominal")
                self.assertEqual(seen, versions)
                self.assertEqual(report["exit"], bench_mod.EXIT_DRIFT)
                self.assertIn(f"fleet worker toolchain drift: {phase}: pdk:", report["reason"])
                self.assertIn("found 0.2.0", report["reason"])
                self.assertNotIn("found 0.3.0", report["reason"])
                experiment = self.sim / bench_mod.EXPERIMENT
                bundle = experiment / "corners" / report["record_id"]
                self.assertIn(report["reason"], (bundle / "INCOMPLETE").read_text())
                self.assertFalse((experiment / "records").exists())

        run_decks, _ = as_fleet_jobs(["0.2.0", "0.3.0", "0.3.0"])
        with mock.patch.object(bench_mod, "run_decks", run_decks):
            report = self._run(trials=8, tuples="nominal", allow_toolchain_drift=True)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertFalse(report["toolchain"]["conforms"])
        drift = report["toolchain"]["worker"]["drift"]
        self.assertEqual(
            [(d["phase"], d["tool"], d["found"]) for d in drift], [("cal-nominal", "pdk", "0.2.0")]
        )
        text = (
            self.sim / bench_mod.EXPERIMENT / "records" / f"{report['record_id']}.md"
        ).read_text()
        self.assertIn("Toolchain pins: **DRIFTED**", text)
        self.assertIn("Fleet worker (cal-nominal) pdk: pinned 0.3.0, found 0.2.0", text)

    def test_missing_pdk_skips_a_disposable_run_and_fails_a_recorded_one(self):
        skipped = self._run(which=lambda name: None, no_write=True)
        self.assertIn("not found on PATH", skipped["skipped"])
        self.assertEqual(skipped["exit"], bench_mod.EXIT_OK)
        recorded = self._run(which=lambda name: None)
        self.assertEqual(recorded["exit"], bench_mod.EXIT_FAIL)
        self.assertIn("not found on PATH", recorded["skipped"])

    def test_cli_reports_usage_errors_and_json(self):
        with tempfile.TemporaryDirectory():
            import contextlib
            import io

            buffer, errors = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(errors):
                code = bench_mod.main(["--sim-dir", str(self.root / "nowhere")])
                self.assertEqual(code, bench_mod.EXIT_USAGE)
                self.assertIn("error:", errors.getvalue())
                errors.seek(0)
                errors.truncate()
                # Refused before any tool is looked up.
                code = bench_mod.main(
                    ["--sim-dir", str(self.sim), "--candidate", "nope", "--no-write"]
                )
                self.assertEqual(code, bench_mod.EXIT_USAGE)
                self.assertIn("unknown candidate 'nope'", errors.getvalue())
                errors.seek(0)
                errors.truncate()
                code = bench_mod.main(
                    ["--sim-dir", str(self.sim), "--max-workers", "0", "--no-write"]
                )
                self.assertEqual(code, bench_mod.EXIT_USAGE)
                self.assertIn("max_workers must be a positive integer", errors.getvalue())
                errors.seek(0)
                errors.truncate()
                code = bench_mod.main(
                    ["--sim-dir", str(self.sim), "--capacity-wait-s", "-1", "--no-write"]
                )
                self.assertEqual(code, bench_mod.EXIT_USAGE)
                self.assertIn(
                    "capacity_wait_s must be a non-negative number of seconds", errors.getvalue()
                )


class ResumeTests(BenchCase):
    """``--resume``: only what the earlier run retained and the fleet
    vouches for is graded again."""

    def _fleet_run(self, fleet, **kwargs):
        settings = dict(grid="full", tuples="nominal", candidate="l050-3s", backend="batch")
        return self._run(**{**settings, "submitter": fleet, **kwargs})

    def _finished(self, **kwargs) -> Path:
        report = self._fleet_run(RingFleet(), **kwargs)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        return Path(report["scratch_workspace"])

    @staticmethod
    def _files(workspace):
        return {p: p.read_bytes() for p in Path(workspace).rglob("*") if p.is_file()}

    def _refused(self, workspace, reason, **kwargs):
        """Resuming is refused, submits nothing, records nothing and leaves
        every file of the workspace as it was."""
        before, fleet = self._files(workspace), RingFleet()
        report = self._fleet_run(fleet, resume=workspace, **kwargs)
        self.assertEqual(report["status"], "fail")
        self.assertIn("KltReplayError", report.get("reason", ""))
        self.assertIn(reason, report["reason"])
        self.assertEqual(fleet.calls, [])
        self.assertFalse(report.get("record"))
        if "record_id" in report:
            self.assertFalse(self._record(report).exists())
        self.assertEqual(self._files(workspace), before)

    @staticmethod
    def _report_path(workspace, phase="tran"):
        return (
            workspace / phase / "klt" / klt_request.ARTIFACTS_DIRNAME / klt_request.REPORT_FILENAME
        )

    def _edit(self, path, change):
        body = json.loads(path.read_text())
        change(body)
        path.write_text(json.dumps(body))

    def test_a_finished_run_is_replayed_without_a_submission(self):
        workspace, fleet = self._finished(), RingFleet()
        report = self._fleet_run(fleet, resume=workspace, capacity_wait_s=2700)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual(fleet.calls, [])

    def test_a_local_workspace_cannot_supply_old_outputs_to_a_new_run(self):
        workspace = self._finished(backend="local")
        local = mock.Mock(side_effect=AssertionError("started a local deck"))
        for candidate in ("l050-3s", "l050-3s-ob"):
            with self.subTest(candidate=candidate):
                self._refused(
                    workspace, "local", backend="local", candidate=candidate, run_point=local
                )
        local.assert_not_called()
        self._refused(workspace, "backend")

    def test_duplicate_ids_cannot_hide_a_changed_stream(self):
        workspace = self._finished()
        path = self._report_path(workspace)
        unit = "tt_25c_1.20v_seed1"
        stdout = path.parent / unit / "stdout.bin"
        stdout.write_text(stdout.read_text().replace("9.3e-06", "1.7e-05"))
        self._edit(path, lambda r: r["units"].append({"id": unit, "timed_out": True}))
        self._refused(workspace, f"duplicate unit id {unit}")

    def test_campaign_options_are_checked_before_an_incomplete_phase_runs(self):
        workspace = self._finished()
        self._edit(self._report_path(workspace, "cal"), lambda r: r["units"].pop())
        with mock.patch.object(
            report_mod, "reserve_record_id", side_effect=AssertionError("reserved")
        ):
            for key, value in (
                ("trials", 9), ("timeout_s", 17), ("max_workers", 3),
                ("max_units_per_job", 8), ("job_timeout_s", 600),
            ):
                with self.subTest(option=key):
                    self._refused(workspace, key, **{key: value})
            # Even an input used only after calibration must be checked now.
            ring = self.sim / bench_mod.EXPERIMENT / "testbench" / "ring.sp"
            ring.write_text(ring.read_text() + "\n")
            self._refused(workspace, "inputs")
            (workspace / "jitter-campaign.json").unlink()
            self._refused(workspace, "cannot verify the original campaign")

    def test_retry_preserves_distinct_jobs_and_their_elapsed_time(self):
        workspace = self._finished()
        for phase in ("cal", "sense-a", "tran"):
            self._edit(
                self._report_path(workspace, phase),
                lambda r: r["environment"]["remote"].update(job_id=phase, elapsed_seconds=900),
            )
        path = self._report_path(workspace)
        self._edit(path, lambda r: r["units"].pop())
        partial = path.read_bytes()
        prior = path.parent.parent / "klt-report-prior-1.json"

        fleet = RingFleet()

        def retry(request_path, **kwargs):
            report = fleet(request_path, **kwargs)
            report["environment"]["remote"].update(job_id="replacement", elapsed_seconds=900)
            path.write_text(json.dumps(report))
            return report

        report = self._fleet_run(retry, resume=workspace)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual(len(fleet.calls), 1)
        time = report["fleet_time"]
        self.assertEqual(time["instance_hours"], 1.0)
        self.assertCountEqual(
            [j["job_id"] for j in time["jobs"]], ["cal", "sense-a", "tran", "replacement"]
        )
        self.assertEqual(prior.read_bytes(), partial)
        self.assertIn("1.00 over 4 fleet job(s)", self._record(report).read_text())

        # A second incomplete attempt has no elapsed time and must not
        # overwrite the saved first attempt.
        self._edit(path, lambda r: r["units"].pop())
        self._edit(path, lambda r: r["environment"]["remote"].pop("elapsed_seconds"))
        partial = path.read_bytes()
        report = self._fleet_run(RingFleet(), resume=workspace)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        time = report["fleet_time"]
        self.assertIsNone(time["instance_hours"])
        self.assertEqual((time["known_instance_hours"], time["unknown_jobs"]), (0.75, 2))
        units = self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"] / "units"
        self.assertEqual((units / "tran-klt-report-prior-2.json").read_bytes(), partial)
        self.assertIn("at least 0.75", self._record(report).read_text())

    def test_a_file_the_report_does_not_describe_is_not_graded(self):
        workspace = self._finished()
        unit = "tt_25c_1.20v_seed1"
        out = self._report_path(workspace).parent
        wave, stdout = out / unit / bench_mod.WAVE_FILE, out / unit / "stdout.bin"
        other = (out / "tt_25c_1.20v_seed2" / bench_mod.WAVE_FILE).read_text()
        for path, text in ((wave, other), (stdout, "m_i_supply_a = 1e-06\n"), (wave, None)):
            kept = path.read_bytes()
            path.write_text(text) if text is not None else path.unlink()
            with self.subTest(file=path.name, text=text is not None):
                self._refused(workspace, f"cannot replay {unit}: {path.name}")
            path.write_bytes(kept)
        report_path = self._report_path(workspace)
        kept = report_path.read_text()
        for key in ("deck_sha256", "output_sha256", "stdout_sha256", "include_sha256"):
            self._edit(report_path, lambda r: next(
                u for u in r["units"] if u["id"] == unit).pop(key))
            with self.subTest(missing=key):
                self._refused(workspace, f"cannot replay {unit}: the report states no")
            report_path.write_text(kept)

    def test_another_campaign_is_refused_before_the_workspace_changes(self):
        workspace = self._finished()
        self._refused(workspace, "tuples", tuples=None)
        self._refused(workspace, "candidate", candidate="l050-3s-ob")
        self._refused(workspace, "workspace is another campaign's", grid="fixed")
        self._refused(workspace, "backend local", backend="local")
        # Nor does an incomplete report let another campaign clear it.
        self._edit(self._report_path(workspace, "cal"), lambda r: r["units"].pop())
        self._refused(workspace, "tuples", tuples=None)
        self._refused(workspace, "candidate", candidate="l050-3s-ob")
        # Matching settings still require the actual staged files to agree.
        directory = workspace / "cal" / "klt"
        deck = next(directory.glob("*.spice"))
        deck.write_text(deck.read_text() + "\n")
        self._refused(workspace, "file is not this phase's")
        request = directory / klt_request.REQUEST_FILENAME
        self._edit(request, lambda r: r["decks"].pop())
        self._refused(workspace, "request is not this phase's")

    def _lose_a_job(self, workspace):
        """Rewrite the trial phase as two submissions: of the first one's two
        jobs one was lost, and its decks ran again in a third job."""
        path = self._report_path(workspace)
        final = json.loads(path.read_text())
        kept = [u["id"] for u in final["units"]][:3]
        prior = json.loads(path.read_text())
        pdk = final["environment"]["remote"]["worker_environment"]["pdk"]
        for unit in prior["units"]:
            if unit["id"] not in kept:
                unit.update(status="error", exit_code=None, deck_sha256=None, outputs=[])
        prior["environment"]["remote"] = {"split": True, "shard_count": 2, "shards": [
            {"job_id": "old-1", "unit_ids": kept, "worker_pdk": pdk,
             "remote": {"job_id": "old-1", "elapsed_seconds": 1800}},
            {"job_id": "old-2", "worker_pdk": None,
             "unit_ids": [u["id"] for u in prior["units"] if u["id"] not in kept]},
        ]}
        for unit in final["units"]:
            unit["resumed"] = unit["id"] in kept
        final["environment"]["resume"] = {"resumed_units": 3, "resumed_ids": kept}
        final["environment"]["remote"]["elapsed_seconds"] = 900
        path.write_text(json.dumps(final))
        prior_path = workspace / "tran" / "klt" / "klt-report-prior-1.json"
        prior_path.write_text(json.dumps(prior))
        return prior_path

    @staticmethod
    def _split(report, lost=(), jobs=("job-1", "job-2")):
        """Rewrite a one-job report as two shards.  The ``lost`` decks are the
        second one, in the shape ``klt`` gives an abandoned shard."""
        ids = [u["id"] for u in report["units"]]
        second = list(lost) or ids[3:]
        pdk = report["environment"]["remote"]["worker_environment"]["pdk"]
        shards = [
            {"index": i, "job_id": job, "state": "collected", "unit_ids": group,
             "worker_pdk": pdk, "remote": {"job_id": job, "elapsed_seconds": 900}}
            for i, (job, group) in enumerate(
                zip(jobs, ([u for u in ids if u not in second], second))
            )
        ]
        report["environment"]["remote"] = {"split": True, "shard_count": 2, "shards": shards}
        if lost:
            report["status"] = "error"
            report["environment"]["remote"]["interrupted"] = True
            shards[1].update(state="failed", worker_pdk=None, remote={"error": "client interrupted"})
            for unit in report["units"]:
                if unit["id"] in second:
                    unit.update(
                        status="error", exit_code=None, timed_out=False, deck_sha256=None,
                        outputs=[], diagnostics=[{"code": "batch_client_interrupted"}],
                    )

    def _changing(self, fleet, phase, change):
        """``fleet`` with its report of ``phase`` changed by ``change``."""

        def submit(request_path, **kwargs):
            report = fleet(request_path, **kwargs)
            if Path(request_path).parent.parent.name == phase:
                change(report)
                path = Path(kwargs["outdir"]) / klt_request.REPORT_FILENAME
                path.write_text(json.dumps(report))
            return report

        return submit

    def test_a_lost_job_stops_the_run_before_any_later_phase(self):
        bad = "fs_125c_1.08v"
        fleet = RingFleet()

        def lose(report):
            self._split(report, lost=[u["id"] for u in report["units"] if u["id"].startswith("fs-")])

        first = self._fleet_run(self._changing(fleet, "cal", lose), tuples=f"nominal,{bad}")
        self.assertIn("KltInterrupted: 4 deck(s) never ran", first["reason"])
        self.assertEqual(len(fleet.calls), 1)
        self.assertFalse(self._record(first).exists())

        # The resumed run keeps that report and runs the whole phase again.
        workspace = Path(first["scratch_workspace"])
        partial = self._report_path(workspace, "cal").read_bytes()
        fleet = RingFleet()
        report = self._fleet_run(fleet, resume=workspace, tuples=f"nominal,{bad}")
        self.assertIn("record", report, report.get("reason"))
        self.assertEqual([len(c["decks"]) for c in fleet.calls][0], 8)
        self.assertEqual(len(fleet.calls), 3)
        self.assertEqual((workspace / "cal/klt/klt-report-prior-1.json").read_bytes(), partial)
        time = report["fleet_time"]
        self.assertIsNone(time["instance_hours"])
        self.assertLessEqual({"job-1", "job-2"}, {j["job_id"] for j in time["jobs"]})

    def test_an_interrupted_report_with_every_deck_named_is_retried(self):
        workspace = self._finished()
        path = self._report_path(workspace)
        self._edit(path, lambda r: self._split(r, lost=[u["id"] for u in r["units"]][-4:]))
        fleet = RingFleet()
        report = self._fleet_run(fleet, resume=workspace)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual(len(fleet.calls), 1)
        self.assertTrue((workspace / "tran/klt/klt-report-prior-1.json").is_file())

    def test_a_deck_that_failed_on_its_worker_is_graded_not_retried(self):
        unit_id = "tt_25c_1.20v_seed1"
        cases = (
            dict(status="timeout", exit_code=None, timed_out=True),
            dict(status="error", exit_code=None, diagnostics=[{"code": "engine_not_started"}]),
        )
        for split in (False, True):
            for fields in cases:

                def change(report):
                    next(u for u in report["units"] if u["id"] == unit_id).update(fields)
                    if split:
                        self._split(report)

                with self.subTest(split=split, status=fields["status"]):
                    first = self._fleet_run(self._changing(RingFleet(), "tran", change))
                    fleet = RingFleet()
                    again = self._fleet_run(fleet, resume=Path(first["scratch_workspace"]))
                    self.assertEqual(fleet.calls, [])
                    for report in (first, again):
                        self.assertEqual(report["status"], "fail")
                        self.assertEqual(
                            [c["name"] for c in report["checks"] if not c["pass"]],
                            ["tuple_measured"],
                        )
                        self.assertTrue(self._record(report).is_file())

    def test_a_recorded_job_without_a_report_blocks_the_retry(self):
        workspace = self._finished()
        path = self._report_path(workspace)
        kept = path.read_bytes()
        shard_map, receipt = path.with_name("batch-shards.json"), path.with_name("batch-receipt.json")
        row = lambda **f: {"shards": [{"index": 0, "job_id": "job-gone", **f}]}  # noqa: E731
        refused = {"state": "submitted", "last_capacity_refusal": "MaxSpotInstanceCountExceeded"}
        for record, body in (
            (shard_map, row(state="launched", launched_at="2027-01-02T16:42:31Z")),
            (shard_map, row(state="launching")),
            (shard_map, row(state="submitted")),
            (shard_map, row()),
            (shard_map, row(**refused, launch_outcome_unknown=True)),
            (receipt, {"job_id": "job-gone", "state": None}),
        ):
            record.write_text(json.dumps(body))
            for present in (False, True):  # a stale report does not vouch for it either
                path.write_bytes(kept) if present else path.unlink()
                with self.subTest(record=record.name, body=body, report=present):
                    self._refused(workspace, f"1 fleet job(s) in {record.name} are in no")
            record.unlink()
        path.unlink()
        shard_map.write_text("{")
        self._refused(workspace, "unreadable job record")
        # A job the fleet refused spent nothing, so its phase can just run.
        # klt leaves the refusal's error envelope where the report would be.
        shard_map.write_text(json.dumps(row(**refused)))
        path.write_text(json.dumps({"error": {"code": "batch_no_capacity"}}))
        fleet = RingFleet()
        report = self._fleet_run(fleet, resume=workspace)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual(len(fleet.calls), 1)
        self.assertEqual(list(workspace.glob("tran/klt/klt-report-prior-*")), [])

    def test_shards_must_cover_every_graded_deck_once(self):
        workspace = self._finished()
        path = self._report_path(workspace)
        self._edit(path, self._split)
        kept = path.read_text()
        fleet = RingFleet()
        report = self._fleet_run(fleet, resume=workspace)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual(fleet.calls, [])

        def dropped(remote):
            remote["shards"].pop()
            remote["shard_count"] = 1

        cases = {
            "shard_count=2 but lists 1": lambda r: r["shards"].pop(),
            "shard_count=None": lambda r: r.pop("shard_count"),
            "ran in no listed job": dropped,
            "more than one shard in klt report claims":
                lambda r: r["shards"][1]["unit_ids"].append(r["shards"][0]["unit_ids"][0]),
            "more than one shard in klt report is job":
                lambda r: r["shards"][1].update(job_id="job-1"),
            "has no list of unit_ids": lambda r: r["shards"][1].pop("unit_ids"),
            "deck(s) in klt report ran in no": lambda r: r["shards"][1].update(job_id=None),
            "not marked split": lambda r: r.pop("split"),
            "no list of shards": lambda r: r.pop("shards"),
        }
        for reason, change in cases.items():
            self._edit(path, lambda r: change(r["environment"]["remote"]))
            with self.subTest(reason=reason):
                self._refused(workspace, reason)
            path.write_text(kept)
        # The same holds for an earlier report that reused decks rely on.
        path.write_text(kept)
        other = self._finished()
        prior = self._lose_a_job(other)
        self._edit(prior, lambda r: r["environment"]["remote"]["shards"].pop())
        self._refused(other, "shard_count=2 but lists 1")

    def test_a_fresh_report_with_a_missing_shard_is_not_graded(self):
        def change(report):
            self._split(report)
            report["environment"]["remote"]["shards"].pop()

        fleet = RingFleet()
        report = self._fleet_run(self._changing(fleet, "cal", change))
        self.assertIn("shard_count=2 but lists 1", report["reason"])
        self.assertEqual(len(fleet.calls), 1)

    def test_the_committed_reports_cover_every_deck(self):
        corners = SIM_DIR / bench_mod.EXPERIMENT / "corners"
        seen = 0
        for record in ("20270102-162457-55b3ef9", "20270102-172247-0a41545"):
            for path in sorted((corners / record / "units").glob("*-klt-report*.json")):
                report = json.loads(path.read_text())
                units = klt_request.units_by_id(report)
                with self.subTest(report=path.name):
                    klt_request.check_coverage(report, units)
                    self.assertEqual(
                        len(klt_request.lost_units(report, units)), 56 if "prior" in path.name else 0
                    )
                seen += 1
                if record.startswith("20270102-162457") and path.name.startswith("tran"):
                    remote = report["environment"]["remote"]
                    remote["shards"].pop()
                    remote["shard_count"] -= 1
                    with self.assertRaisesRegex(klt_request.KltReplayError, "^56 deck"):
                        klt_request.check_coverage(report)
        self.assertEqual(seen, 7)

    def test_every_reused_deck_is_traced_to_the_job_that_ran_it(self):
        workspace = self._finished()
        prior = self._lose_a_job(workspace)
        kept = prior.read_text()

        report = self._fleet_run(RingFleet(), resume=workspace)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertTrue(report["toolchain"]["conforms"])
        # The lost job has no worker to hold, and its time is not guessed.
        time = report["fleet_time"]
        self.assertIsNone(time["instance_hours"])
        self.assertIn("old-2", [j["job_id"] for j in time["jobs"] if j["elapsed_seconds"] is None])

        prior.unlink()
        self._refused(workspace, "3 deck(s) reused from an earlier submission")

        # A report of some other run of the decks does not vouch for them.
        prior.write_text(kept)
        self._edit(prior, lambda r: r["units"][0].update(output_sha256={"wave.txt": "0" * 64}))
        self._refused(workspace, "1 deck(s) reused from an earlier submission")

        # A job that supplied decks and names no PDK is an unknown worker.
        prior.write_text(kept)
        self._edit(prior, lambda r: r["environment"]["remote"]["shards"][0].update(worker_pdk=None))
        report = self._fleet_run(RingFleet(), resume=workspace)
        self.assertEqual(report["exit"], bench_mod.EXIT_DRIFT)
        self.assertIn("found unknown", report["reason"])
        self.assertFalse(self._record(report).exists())
        report = self._fleet_run(RingFleet(), resume=workspace, allow_toolchain_drift=True)
        self.assertFalse(report["toolchain"]["conforms"])

    def test_reuse_counts_and_the_originating_inputs_must_agree(self):
        workspace = self._finished()
        prior = self._lose_a_job(workspace)
        final = self._report_path(workspace)
        original = prior.read_bytes()
        for field in ("include_sha256", "input_sha256"):
            with self.subTest(field=field):
                self._edit(prior, lambda r: r["units"][0].update({field: {"wrong.sp": "0" * 64}}))
                self._refused(workspace, "1 deck(s) reused")
                prior.write_bytes(original)
        self._edit(prior, lambda r: r["units"].append(r["units"][0]))
        self._refused(workspace, "duplicate unit id")
        prior.unlink()

        def remove_ids(report):
            report["environment"]["resume"].pop("resumed_ids")
            for unit in report["units"]:
                unit.pop("resumed")

        self._edit(final, remove_ids)
        self._refused(workspace, "resumed_units")

    def test_reuse_ids_and_flags_cannot_disagree(self):
        report = {
            "environment": {"resume": {"resumed_ids": ["u"], "resumed_units": 1}},
            "units": [{"id": "u", "resumed": False}],
        }
        with self.assertRaisesRegex(klt_request.KltReplayError, "resumed_ids"):
            klt_request.unaccounted_units(report, [])
        report["units"][0].pop("resumed")
        self.assertEqual(klt_request.unaccounted_units(report, []), ["u"])
        report["environment"]["resume"].pop("resumed_ids")
        report["units"][0]["resumed"] = True
        self.assertEqual(klt_request.unaccounted_units(report, []), ["u"])

    def test_the_committed_resubmission_accounts_for_every_reused_deck(self):
        units = (
            SIM_DIR / bench_mod.EXPERIMENT / "corners" / "20270102-172247-0a41545" / "units"
        )
        final = json.loads((units / "tran-klt-report.json").read_text())
        prior = json.loads((units / "tran-klt-report-prior-1.json").read_text())
        self.assertEqual(klt_request.unaccounted_units(final, [prior]), [])
        self.assertEqual(len(klt_request.unaccounted_units(final, [])), 394)
        pdks = klt_request.supplied_pdks(prior)
        self.assertEqual([p["install"]["version"] for p in pdks], ["0.3.0"] * 7)

    def test_a_submission_that_lost_every_job_has_no_worker_to_hold(self):
        lost = [{"id": "a", "exit_code": None}, {"id": "b", "exit_code": None}]
        remote = {"split": True, "shards": [{"job_id": "j", "unit_ids": ["a", "b"]}]}
        for environment in ({"remote": remote}, {"remote": {"job_id": "j"}}):
            prior = {"units": lost, "environment": environment}
            self.assertEqual(klt_request.supplied_pdks(prior), [])
        # A job whose decks the report does not name may have supplied some.
        remote["shards"][0].pop("unit_ids")
        self.assertEqual(
            klt_request.supplied_pdks({"units": lost, "environment": {"remote": remote}}), [None]
        )


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Hermetic unit tests for ``sim/harness/entropy.py`` (jitter-variance and
stochastic min-entropy estimators, and the trace grader).

Standard library only: no ngspice, no PDK. Every waveform is synthetic
(``harness/synthetic.py``) with a closed-form expected value or range, and each
estimator is exercised on both a passing trace and planted negative-control
traces (zero-noise, injection-locked) that must fail the configured checks.
"""

from __future__ import annotations

import math
import sys
import tempfile
import unittest
from pathlib import Path

SIM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SIM_DIR))

from harness import entropy as ent  # noqa: E402
from harness import synthetic as synth  # noqa: E402

PERIOD_S = 400e-12
SIGMA_1_S = 3e-12
T_SAMPLE_S = 500e-9
N_EDGES = 4000


def _noisy_edges(seed: int = 1) -> list[float]:
    return synth.ring_edges(N_EDGES, PERIOD_S, SIGMA_1_S, seed=seed)


def _limits(**overrides) -> ent.JitterLimits:
    base = dict(
        min_sigma_1_s=1e-13,
        t_sample_s=T_SAMPLE_S,
        min_h_bound=0.5,
        max_linearity_residual=0.25,
    )
    base.update(overrides)
    return ent.JitterLimits(**base)


class CrossingTests(unittest.TestCase):
    def test_ramp_crossing_is_interpolated_exactly(self):
        time = [i * 0.1e-9 for i in range(11)]
        voltage = [t / 1e-9 for t in time]
        self.assertEqual(ent.crossing_times(time, voltage, 0.5), [0.5e-9])

    def test_every_rising_crossing_is_found_and_falling_ones_are_not(self):
        time = [i * 0.25e-9 for i in range(9)]
        voltage = [0.0, 1.0, 0.0, 1.0, 0.0, 1.0, 0.0, 1.0, 0.0]
        for got, want in zip(
            ent.crossing_times(time, voltage, 0.5, edge="rising"),
            [0.125e-9, 0.625e-9, 1.125e-9, 1.625e-9],
        ):
            self.assertAlmostEqual(got, want)
        for got, want in zip(
            ent.crossing_times(time, voltage, 0.5, edge="falling"),
            [0.375e-9, 0.875e-9, 1.375e-9, 1.875e-9],
        ):
            self.assertAlmostEqual(got, want)

    def test_mismatched_or_short_waveforms_are_refused(self):
        with self.assertRaises(ent.TraceError):
            ent.crossing_times([0.0, 1.0], [0.0], 0.5)
        with self.assertRaises(ent.TraceError):
            ent.crossing_times([0.0], [0.0], 0.5)
        with self.assertRaises(ent.TraceError):
            ent.crossing_times([0.0, 1.0], [0.0, 1.0], 0.5, edge="sideways")

    def test_nonfinite_samples_are_refused(self):
        with self.assertRaises(ent.TraceError):
            ent.crossing_times([0.0, float("nan")], [0.0, 1.0], 0.5)


class WrdataTests(unittest.TestCase):
    def test_wrdata_file_parses_into_edge_times(self):
        time = [i * 0.05e-9 for i in range(41)]
        voltage = synth.ramp_waveform(time, 0.0, 1.0, 1e-9)
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "ro_out.txt"
            path.write_text(
                "#index time v\n"
                + "".join(f"{t:.6e} {v:.6e}\n" for t, v in zip(time, voltage))
            )
            edges = ent.edge_times_from_wrdata(path, threshold_v=0.5)
        self.assertEqual(len(edges), 2)
        for edge in edges:
            self.assertAlmostEqual((edge % 1e-9) / 1e-9, 0.5, delta=1e-5)

    def test_missing_file_is_a_trace_error(self):
        with self.assertRaises(ent.TraceError):
            ent.edge_times_from_wrdata(Path("/nonexistent/ro_out.txt"), threshold_v=0.5)


class JitterVarianceTests(unittest.TestCase):
    def test_white_jitter_recovers_sigma_1_and_period(self):
        stats = ent.jitter_variance(_noisy_edges())
        self.assertEqual(stats.n_edges, N_EDGES)
        self.assertAlmostEqual(stats.mean_period_s / PERIOD_S, 1.0, delta=1e-3)
        self.assertAlmostEqual(stats.sigma_period_s / SIGMA_1_S, 1.0, delta=0.15)
        self.assertAlmostEqual(stats.sigma_1_fit_s / SIGMA_1_S, 1.0, delta=0.25)
        self.assertLess(stats.linearity_residual, 0.25)

    def test_accumulated_variance_is_linear_in_the_number_of_periods(self):
        stats = ent.jitter_variance(_noisy_edges(seed=2))
        self.assertEqual(sorted(stats.sigma_k_s), [1, 2, 4, 8])
        for k, sigma_k in stats.sigma_k_s.items():
            with self.subTest(k=k):
                self.assertAlmostEqual(
                    sigma_k / (SIGMA_1_S * math.sqrt(k)), 1.0, delta=0.3
                )

    def test_zero_noise_trace_has_no_jitter(self):
        stats = ent.jitter_variance(synth.ring_edges(N_EDGES, PERIOD_S))
        self.assertLess(stats.sigma_period_s, 1e-18)
        self.assertLess(stats.sigma_1_fit_s, 1e-18)
        self.assertEqual(stats.linearity_residual, 0.0)

    def test_locked_trace_has_no_jitter(self):
        stats = ent.jitter_variance(synth.locked_edges(N_EDGES, 1e-9, ratio=8))
        self.assertLess(stats.sigma_1_fit_s, 1e-18)
        self.assertAlmostEqual(stats.mean_period_s, 8e-9, delta=1e-20)

    def test_flicker_dominated_trace_is_flagged_as_non_white(self):
        white = ent.jitter_variance(_noisy_edges())
        flicker = ent.jitter_variance(
            synth.ring_edges(
                N_EDGES, PERIOD_S, SIGMA_1_S, seed=1, flicker_s=10 * SIGMA_1_S
            )
        )
        self.assertGreater(flicker.linearity_residual, 0.5)
        self.assertLess(white.linearity_residual, flicker.linearity_residual)

    def test_too_few_edges_are_refused(self):
        with self.assertRaises(ent.TraceError):
            ent.jitter_variance([0.0, PERIOD_S])
        with self.assertRaises(ent.TraceError):
            ent.jitter_variance([0.0, PERIOD_S, 2 * PERIOD_S], ks=(4,))
        with self.assertRaises(ent.TraceError):
            ent.jitter_variance([0.0, PERIOD_S, float("nan"), 3 * PERIOD_S])
        with self.assertRaises(ent.TraceError):
            ent.jitter_variance([0.0, 0.5 * PERIOD_S, 0.2 * PERIOD_S])

    def test_stats_round_trip_through_as_dict(self):
        as_dict = ent.jitter_variance(_noisy_edges()).as_dict()
        self.assertEqual(as_dict["n_edges"], N_EDGES)
        self.assertEqual(sorted(as_dict["sigma_k_s"]), ["1", "2", "4", "8"])


class StochasticModelTests(unittest.TestCase):
    def test_q_ring_grows_linearly_with_sigma_1_squared_and_sample_period(self):
        q = ent.q_ring(SIGMA_1_S, PERIOD_S, T_SAMPLE_S)
        self.assertAlmostEqual(ent.q_ring(2 * SIGMA_1_S, PERIOD_S, T_SAMPLE_S), 4 * q)
        self.assertAlmostEqual(ent.q_ring(SIGMA_1_S, PERIOD_S, 2 * T_SAMPLE_S), 2 * q)
        self.assertAlmostEqual(ent.q_ring(SIGMA_1_S, 2 * PERIOD_S, T_SAMPLE_S), q / 8)

    def test_conditional_min_entropy_bound_is_monotonic_and_inverts(self):
        self.assertEqual(ent.h_from_q(0.0), 0.0)
        self.assertEqual(ent.q_for_h(0.0), 0.0)
        self.assertGreater(ent.h_from_q(1.0), ent.h_from_q(0.1))
        self.assertLessEqual(ent.h_from_q(100.0), 1.0)
        for h in (0.01, 0.6, 0.9, 0.99):
            with self.subTest(h=h):
                self.assertAlmostEqual(ent.h_from_q(ent.q_for_h(h)), h, delta=1e-12)
        self.assertGreater(ent.q_for_h(0.75), ent.q_for_h(0.5))

    def test_bound_against_integrated_gaussian_at_a_half_cycle_center(self):
        # At Q=1/8, integrate N(0,Q) over the repeated high half-cycles
        # around their centers. This uses Gaussian interval masses directly.
        q = 0.125
        scale = math.sqrt(2 * q)
        p_high = sum(
            (math.erf((k + 0.25) / scale) - math.erf((k - 0.25) / scale)) / 2
            for k in range(-5, 6)
        )
        reference = -math.log2(p_high)
        bound = ent.h_from_q(q)
        self.assertLessEqual(bound, reference)
        self.assertGreater(bound, reference - 0.001)

    def test_q_for_h_refuses_unreachable_entropy(self):
        with self.assertRaises(ValueError):
            ent.q_for_h(-0.01)
        with self.assertRaises(ValueError):
            ent.q_for_h(1.0)

    def test_negative_jitter_is_refused(self):
        with self.assertRaises(ValueError):
            ent.q_ring(-1e-12, PERIOD_S, T_SAMPLE_S)


class McvMinEntropyTests(unittest.TestCase):
    def test_biased_coin_recovers_its_closed_form_entropy(self):
        bits = synth.biased_bits(40000, 0.8, seed=3)
        estimate = ent.mcv_min_entropy(bits)
        self.assertEqual(estimate["n"], 40000)
        self.assertAlmostEqual(estimate["h_hat_bits"], -math.log2(0.8), delta=0.01)
        self.assertLess(estimate["h_hat_bits"], -math.log2(0.8))
        self.assertLess(estimate["p_u_99"], 1.0)

    def test_uniform_coin_estimates_full_entropy(self):
        estimate = ent.mcv_min_entropy(synth.biased_bits(40000, 0.5, seed=4))
        self.assertGreater(estimate["h_hat_bits"], 0.95)

    def test_stuck_tap_has_zero_entropy(self):
        estimate = ent.mcv_min_entropy(synth.stuck_bits(1000, 1))
        self.assertEqual(estimate["h_hat_bits"], 0.0)
        self.assertEqual(estimate["p_hat"], 1.0)

    def test_empty_or_non_binary_input_is_refused(self):
        with self.assertRaises(ValueError):
            ent.mcv_min_entropy([])
        with self.assertRaises(ValueError):
            ent.mcv_min_entropy([0, 1, 2])


class RingBitModelTests(unittest.TestCase):
    def test_jittery_ring_yields_a_high_entropy_balanced_bitstream(self):
        import random

        n = 400000
        bits = ent.ring_bits(PERIOD_S, SIGMA_1_S, T_SAMPLE_S, n, random.Random(5))
        self.assertEqual(len(bits), n)
        self.assertGreater(ent.mcv_min_entropy(bits)["h_hat_bits"], 0.98)
        self.assertGreater(sum(bits), n // 3)

    def test_zero_jitter_ring_yields_a_periodic_bitstream(self):
        import random

        advance = 0.373
        first = ent.ring_bits(PERIOD_S, 0.0, advance * PERIOD_S, 400, random.Random(6))
        second = ent.ring_bits(
            PERIOD_S, 0.0, advance * PERIOD_S, 400, random.Random(66)
        )
        self.assertEqual(first, second)
        self.assertEqual(
            first, [int(2.0 * ((k * advance) % 1.0)) & 1 for k in range(400)]
        )

    def test_model_is_deterministic_for_a_seed(self):
        import random

        first = ent.ring_bits(PERIOD_S, SIGMA_1_S, T_SAMPLE_S, 500, random.Random(9))
        second = ent.ring_bits(PERIOD_S, SIGMA_1_S, T_SAMPLE_S, 500, random.Random(9))
        self.assertEqual(first, second)


class GradeJitterTests(unittest.TestCase):
    def test_noisy_trace_passes_the_configured_checks(self):
        verdict = ent.grade_jitter(ent.jitter_variance(_noisy_edges()), _limits())
        self.assertEqual(verdict["status"], "pass")
        self.assertEqual(
            [c["name"] for c in verdict["checks"]],
            ["sigma_1_min", "h_bound_min", "white_jitter_fit"],
        )
        self.assertTrue(all(c["pass"] for c in verdict["checks"]))
        self.assertGreater(verdict["h_bound"], 0.5)

    def test_zero_noise_trace_fails_the_checks(self):
        verdict = ent.grade_jitter(
            ent.jitter_variance(synth.ring_edges(N_EDGES, PERIOD_S)), _limits()
        )
        self.assertEqual(verdict["status"], "fail")
        failing = {c["name"] for c in verdict["checks"] if not c["pass"]}
        self.assertIn("sigma_1_min", failing)
        self.assertIn("h_bound_min", failing)

    def test_deterministic_period_modulation_receives_zero_entropy_credit(self):
        stats = ent.jitter_variance(
            synth.ring_edges(N_EDGES, PERIOD_S, 0.0, flicker_s=2e-11)
        )
        verdict = ent.grade_jitter(stats, _limits())
        self.assertGreater(stats.sigma_1_fit_s, _limits().min_sigma_1_s)
        self.assertEqual(verdict["status"], "fail")
        self.assertEqual(verdict["h_bound"], 0.0)
        self.assertFalse(
            next(
                c["pass"] for c in verdict["checks"] if c["name"] == "white_jitter_fit"
            )
        )

    def test_one_span_cannot_establish_variance_growth(self):
        stats = ent.jitter_variance(_noisy_edges(), ks=[1])
        verdict = ent.grade_jitter(stats, _limits())
        self.assertEqual(verdict["status"], "fail")
        self.assertEqual(verdict["h_bound"], 0.0)

    def test_locked_trace_fails_the_checks(self):
        verdict = ent.grade_jitter(
            ent.jitter_variance(synth.locked_edges(N_EDGES, 1e-9)), _limits()
        )
        self.assertEqual(verdict["status"], "fail")
        self.assertFalse(verdict["checks"][0]["pass"])

    def test_jitter_alone_does_not_pass_when_the_bound_is_short(self):
        verdict = ent.grade_jitter(
            ent.jitter_variance(_noisy_edges()), _limits(min_h_bound=0.999999)
        )
        self.assertEqual(verdict["status"], "fail")
        self.assertTrue(verdict["checks"][0]["pass"])
        self.assertFalse(verdict["checks"][1]["pass"])

    def test_malformed_limits_are_refused(self):
        for bad in (
            dict(min_sigma_1_s=0.0),
            dict(min_sigma_1_s=-1e-12),
            dict(t_sample_s=float("nan")),
            dict(t_sample_s=0.0),
            dict(min_h_bound=1.5),
            dict(max_linearity_residual=float("nan")),
            dict(min_h_bound=float("inf")),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _limits(**bad)


class GradeBitsTests(unittest.TestCase):
    def test_healthy_bitstream_passes_and_stuck_fails(self):
        healthy = ent.mcv_min_entropy(synth.biased_bits(20000, 0.5, seed=8))
        self.assertEqual(ent.grade_bits(healthy, min_h_bits=0.5)["status"], "pass")
        stuck = ent.mcv_min_entropy(synth.stuck_bits(20000, 0))
        verdict = ent.grade_bits(stuck, min_h_bits=0.5)
        self.assertEqual(verdict["status"], "fail")
        self.assertEqual([c["name"] for c in verdict["checks"]], ["h_mcv_min"])

    def test_invalid_floor_is_refused(self):
        with self.assertRaises(ValueError):
            ent.grade_bits(ent.mcv_min_entropy([0, 1]), min_h_bits=-0.1)


if __name__ == "__main__":
    unittest.main()

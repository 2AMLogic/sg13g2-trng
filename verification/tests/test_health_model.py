#!/usr/bin/env python3
"""Hermetic unit tests for ``verification/health_model.py``, the independent
RCT / APT reference models, and for the fixture configuration the cocotb
bench and the models share.

Standard library only: no simulator, no cocotb.  Each test is stated in
terms of the standard's rule (a run of ``cutoff`` identical samples, a
window whose reference recurs ``cutoff`` times), not in terms of the RTL.
"""

from __future__ import annotations

import json
import re
import sys
import unittest
from decimal import Decimal
from pathlib import Path

VERIFICATION_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = VERIFICATION_DIR.parent
sys.path.insert(0, str(VERIFICATION_DIR))

import health_model as hm  # noqa: E402

FIXTURE = json.loads((VERIFICATION_DIR / "health_test_fixture.json").read_text())
ALPHA = FIXTURE["alpha"]
H = FIXTURE["assumed_h"]
WINDOW = FIXTURE["window"]


def monitor(**overrides) -> hm.HealthMonitor:
    base = dict(c_rct=5, c_apt=3, window=4)
    base.update(overrides)
    return hm.HealthMonitor(**base)


class CutoffTests(unittest.TestCase):
    def test_cutoffs_reproduce_the_sp800_90b_table_at_alpha_2e_20(self):
        for h, c_rct in ((0.5, 41), (0.6, 35), (0.8, 26), (1.0, 21)):
            with self.subTest(h=h):
                self.assertEqual(hm.c_rct(h, 2.0**-20), c_rct)

    def test_cutoffs_at_h_half_and_alpha_2e_40(self):
        self.assertEqual(hm.c_rct(0.5, 2.0**-40), 81)
        self.assertEqual(hm.c_apt(0.5, 2.0**-40, 1024), 824)

    def test_apt_cutoff_brackets_alpha_exactly(self):
        for h, alpha, cutoff in (
            (H, ALPHA, FIXTURE["c_apt"]),
            (1.0, 2.0**-14, 575),
            (1.0, 2.0**-40, 626),
        ):
            with self.subTest(h=h, alpha=alpha):
                self.assertEqual(hm.c_apt(h, alpha, WINDOW), cutoff)
                self.assertLessEqual(
                    hm.apt_tail_probability(cutoff, h, WINDOW), Decimal(alpha)
                )
                self.assertGreater(
                    hm.apt_tail_probability(cutoff - 1, h, WINDOW), Decimal(alpha)
                )

    def test_apt_requires_an_attainable_cutoff(self):
        self.assertEqual(hm.apt_tail_probability(1, 1.0, 1), Decimal(1))
        self.assertEqual(hm.apt_tail_probability(2, 1.0, 2), Decimal("0.5"))
        self.assertEqual(hm.c_apt(1.0, 0.5, 2), 2)
        for alpha, window in ((0.5, 1), (0.25, 2)):
            with self.subTest(window=window), self.assertRaisesRegex(
                ValueError, "APT degeneracy"
            ):
                hm.c_apt(1.0, alpha, window)

    def test_fixture_cutoffs_match_their_formulas(self):
        self.assertEqual(hm.c_rct(H, ALPHA), FIXTURE["c_rct"])
        self.assertEqual(hm.c_apt(H, ALPHA, WINDOW), FIXTURE["c_apt"])
        derived = hm.HealthMonitor.from_h(H, ALPHA, WINDOW)
        self.assertEqual(
            (derived.c_rct, derived.c_apt, derived.window),
            (FIXTURE["c_rct"], FIXTURE["c_apt"], WINDOW),
        )

    def test_lower_entropy_tightens_the_cutoffs(self):
        self.assertGreater(hm.c_rct(0.4, ALPHA), hm.c_rct(0.9, ALPHA))
        self.assertGreater(hm.c_apt(0.4, ALPHA, WINDOW), hm.c_apt(0.9, ALPHA, WINDOW))

    def test_degenerate_and_invalid_arguments_are_refused(self):
        for bad in ((0, ALPHA), (-1, ALPHA), (0.5, 0.0), (0.5, 1.0), (0.5, 2.0)):
            with self.subTest(c_rct=bad), self.assertRaises(ValueError):
                hm.c_rct(*bad)
        for bad in ((0, ALPHA, WINDOW), (0.5, 0.0, WINDOW), (0.5, ALPHA, 0)):
            with self.subTest(c_apt=bad), self.assertRaises(ValueError):
                hm.c_apt(*bad)
        with self.assertRaises(ValueError):
            hm.apt_tail_probability(WINDOW + 1, H, WINDOW)

    def test_float_alpha_is_taken_exactly(self):
        self.assertEqual(
            hm.c_rct(0.5, 2.0**-40), hm.c_rct(Decimal("0.5"), Decimal(2) ** -40)
        )


class RepetitionCountTests(unittest.TestCase):
    def test_trips_exactly_on_the_cutoff_th_identical_sample(self):
        rct = hm.RepetitionCountTest(cutoff=4)
        self.assertEqual(
            [rct.update(1) for _ in range(6)], [False, False, False, True, False, False]
        )

    def test_a_value_change_restarts_the_run(self):
        rct = hm.RepetitionCountTest(cutoff=3)
        self.assertEqual(
            [rct.update(b) for b in (1, 1, 0, 0, 1, 1, 1)], [False] * 6 + [True]
        )

    def test_cutoff_one_trips_on_every_sample(self):
        rct = hm.RepetitionCountTest(cutoff=1)
        self.assertEqual([rct.update(0), rct.update(1)], [True, True])

    def test_invalid_cutoff_is_refused(self):
        with self.assertRaises(ValueError):
            hm.RepetitionCountTest(cutoff=0)


class AdaptiveProportionTests(unittest.TestCase):
    def test_trips_once_on_the_cutoff_match(self):
        apt = hm.AdaptiveProportionTest(window=4, cutoff=3)
        self.assertEqual(
            [apt.update(b) for b in (1, 1, 1, 0)], [False, False, True, False]
        )

    def test_cutoff_one_counts_the_reference_once_per_window(self):
        apt = hm.AdaptiveProportionTest(window=3, cutoff=1)
        self.assertEqual(
            [apt.update(b) for b in (0, 1, 0, 1)], [True, False, False, True]
        )

    def test_does_not_trip_below_the_cutoff(self):
        apt = hm.AdaptiveProportionTest(window=4, cutoff=3)
        self.assertEqual(
            [apt.update(b) for b in (1, 0, 0, 1)], [False, False, False, False]
        )

    def test_windows_are_non_overlapping_and_restart_immediately(self):
        apt = hm.AdaptiveProportionTest(window=4, cutoff=3)
        bits = (1, 1, 1, 1, 0, 0, 0, 0, 0, 1, 0, 1)
        self.assertEqual(
            [apt.update(b) for b in bits],
            [False, False, True, False] * 2 + [False] * 4,
        )

    def test_the_reference_is_the_first_sample_and_counts_once(self):
        apt = hm.AdaptiveProportionTest(window=5, cutoff=5)
        self.assertEqual(
            [apt.update(b) for b in (0, 0, 0, 0, 0)], [False, False, False, False, True]
        )
        apt = hm.AdaptiveProportionTest(window=5, cutoff=5)
        self.assertEqual([apt.update(b) for b in (0, 0, 0, 0, 1)], [False] * 5)

    def test_invalid_window_or_cutoff_is_refused(self):
        with self.assertRaises(ValueError):
            hm.AdaptiveProportionTest(window=0, cutoff=1)
        with self.assertRaises(ValueError):
            hm.AdaptiveProportionTest(window=4, cutoff=5)
        with self.assertRaises(ValueError):
            hm.AdaptiveProportionTest(window=4, cutoff=0)


class MonitorTests(unittest.TestCase):
    def test_flags_are_sticky_and_fault_is_their_or(self):
        m = monitor(c_rct=3, c_apt=2, window=2)
        self.assertEqual(m.update(1), (False, False))
        self.assertEqual(m.update(1), (False, True))
        self.assertEqual((m.fault_rct, m.fault_apt, m.fault), (False, True, True))
        self.assertEqual(m.update(1), (True, False))
        self.assertEqual((m.fault_rct, m.fault_apt, m.fault), (True, True, True))
        self.assertEqual(m.update(0), (False, False))
        self.assertEqual(m.fault, True)
        m.reset()
        self.assertEqual((m.fault_rct, m.fault_apt, m.fault), (False, False, False))

    def test_expected_trace_is_the_state_after_each_prefix(self):
        m = monitor(c_rct=3, c_apt=2, window=2)
        trace = hm.expected_trace([1, 1, 1, 0], m)
        self.assertEqual(
            trace,
            [(False, False), (False, False), (False, True), (True, True), (True, True)],
        )

    def test_first_trip_reports_one_based_sample_indices(self):
        m = monitor(c_rct=3, c_apt=2, window=2)
        self.assertEqual(hm.first_trip([1, 1, 1, 1], m), (3, 2))
        self.assertEqual(hm.first_trip([0, 1, 0, 1], m), (None, None))


def fixture_monitor() -> hm.HealthMonitor:
    return hm.HealthMonitor(
        c_rct=FIXTURE["c_rct"], c_apt=FIXTURE["c_apt"], window=WINDOW
    )


def fixture_stream(name: str) -> list[int]:
    spec = FIXTURE["streams"][name]
    n = int(spec["n_bits"])
    if spec["kind"] == "uniform":
        return hm.uniform_bits(int(spec["seed"]), n)
    if spec["kind"] == "stuck":
        return hm.stuck_bits(int(spec["value"]), n)
    return hm.periodic_bits(spec["pattern"], n)


class FixtureStreamTests(unittest.TestCase):
    """The three fixture streams, graded by the reference model alone."""

    def test_healthy_stream_never_trips(self):
        bits = fixture_stream("healthy")
        self.assertGreaterEqual(len(bits), 2 * WINDOW)
        self.assertAlmostEqual(hm.ones_fraction(bits), 0.5, delta=0.05)
        self.assertLess(hm.longest_run(bits), FIXTURE["c_rct"])
        self.assertEqual(hm.first_trip(bits, fixture_monitor()), (None, None))

    def test_stuck_at_stream_trips_rct_exactly_at_the_cutoff(self):
        bits = fixture_stream("stuck_at")
        rct_at, apt_at = hm.first_trip(bits, fixture_monitor())
        self.assertEqual(rct_at, FIXTURE["c_rct"])
        self.assertLess(len(bits), FIXTURE["c_apt"])
        self.assertIsNone(apt_at)
        before, _ = hm.first_trip(bits[: FIXTURE["c_rct"] - 1], fixture_monitor())
        self.assertIsNone(before)

    def test_biased_stream_trips_apt_inside_one_window_and_never_rct(self):
        bits = fixture_stream("biased")
        self.assertGreaterEqual(len(bits), 2 * WINDOW)
        self.assertLess(hm.longest_run(bits), FIXTURE["c_rct"])
        self.assertGreaterEqual(hm.ones_fraction(bits) * WINDOW, FIXTURE["c_apt"])
        rct_at, apt_at = hm.first_trip(bits, fixture_monitor())
        self.assertIsNone(rct_at)
        self.assertEqual(apt_at, 906)  # 113 full 8-bit patterns, then two more ones

    def test_streams_are_reproducible(self):
        for name in FIXTURE["streams"]:
            with self.subTest(stream=name):
                self.assertEqual(fixture_stream(name), fixture_stream(name))
        self.assertNotEqual(fixture_stream("healthy"), hm.uniform_bits(2, 4096))


class StreamGeneratorTests(unittest.TestCase):
    def test_uniform_bits_rejects_bad_sizes_and_is_packed_msb_first_per_word(self):
        self.assertEqual(hm.uniform_bits(1, 0), [])
        with self.assertRaises(ValueError):
            hm.periodic_bits([], 8)
        self.assertEqual(hm.periodic_bits([1, 0], 5), [1, 0, 1, 0, 1])
        self.assertEqual(hm.stuck_bits(3, 3), [1, 1, 1])

    def test_longest_run_and_ones_fraction(self):
        self.assertEqual(hm.longest_run([1, 1, 0, 1, 1, 1]), 3)
        self.assertEqual(hm.longest_run([]), 0)
        self.assertEqual(hm.ones_fraction([]), 0.0)
        self.assertEqual(hm.ones_fraction([1, 0, 1, 1]), 0.75)


class RtlDefaultsTests(unittest.TestCase):
    """The RTL's ``TRNG_HEALTH_*`` defaults must equal the fixture (the
    gf180-trng ``RtlDefaultParameterTests`` pattern): a fixture change that
    leaves the RTL defaults behind fails here until both move together."""

    def test_rtl_default_defines_equal_the_fixture(self):
        text = (REPO_ROOT / "rtl" / "trng_health_test.v").read_text()
        for name, key in (
            ("TRNG_HEALTH_C_RCT", "c_rct"),
            ("TRNG_HEALTH_C_APT", "c_apt"),
            ("TRNG_HEALTH_W", "window"),
        ):
            with self.subTest(define=name):
                match = re.search(rf"`define\s+{name}\s+(\d+)\s", text)
                self.assertIsNotNone(
                    match, f"no `define {name} in rtl/trng_health_test.v"
                )
                self.assertEqual(int(match.group(1)), FIXTURE[key])

    def test_rtl_exposes_the_fixture_ports(self):
        text = (REPO_ROOT / "rtl" / "trng_health_test.v").read_text()
        ports = re.search(r"module\s+trng_health_test[^)]*\)\s*\((.*?)\);", text, re.S)
        self.assertIsNotNone(ports)
        names = {
            line.strip().split()[-1].rstrip(",")
            for line in ports.group(1).strip().splitlines()
            if line.strip()
        }
        self.assertEqual(
            names,
            {"clk", "rst_n", "raw_bit", "raw_valid", "fault_rct", "fault_apt", "fault"},
        )


if __name__ == "__main__":
    unittest.main()

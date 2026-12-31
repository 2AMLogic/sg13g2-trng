#!/usr/bin/env python3
"""Hermetic tests for the sampler-aperture bench (issue #31).

``harness.sampler_aperture`` (the waveform readers, the sweep extractor and
the bench that composes, routes, analyses and records decks) is exercised on
synthetic waveforms with known answers, a fake PDK, an injected simulator and
an injected fleet: no ngspice, no ``klt``, no PDK install and no network.

The synthetic sampler, its waveforms and the fake fleet are the fixtures
``_sampler_fixtures.py`` shares with the mismatch suite.
"""

from __future__ import annotations

import dataclasses
import gzip
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

SIM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SIM_DIR))
sys.path.append(str(Path(__file__).resolve().parent))

import _fake_pdk  # noqa: E402
import _sampler_fixtures  # noqa: E402
from _sampler_fixtures import (  # noqa: E402
    B_DOWN, B_UP, C_PIN, DI_SLEW, E0, EDGE_INDEX, FALL, H_DOWN, H_UP, I_HOLD, I_STATIC, I_TOGGLE,
    I_TRACK, PS, RISE, T_BARE, T_CB, T_DB_DOWN, T_DB_UP, T_LOADED, T_PULSE, T_SETTLE,
    WINDOW_LEAD, FakeFleet, data_edge, edge_wave, kind_of, measure_lines, parse_deck, ramp,
    synthetic, wave_text,
)

import harness.runner as runner  # noqa: E402
import harness.sampler_aperture as bench_mod  # noqa: E402
from harness import klt_request  # noqa: E402
from harness import report as report_mod  # noqa: E402

BENCH_PATH = SIM_DIR / bench_mod.EXPERIMENT / "testbench" / bench_mod.BENCH_FILENAME


def fake_run_point():
    """A ``run_point`` that answers every deck from the synthetic model."""

    def run_point(
        tb, pdk, point, workdir, timeout_s=None, num_threads=None, extra_subckts=None, seed=None,
        *, freeze_fragment=False,
    ):
        workdir = Path(workdir)
        staged = runner.stage_point(
            tb, pdk, point, workdir, num_threads=num_threads, extra_subckts=extra_subckts,
            seed=seed, freeze_fragment=freeze_fragment,
        )
        kind = kind_of(tb)
        direction = "up" if tb.params.get("old") == 0 else ("down" if "old" in tb.params else "")
        t_data = data_edge(direction) if direction else None
        t, vectors, values = synthetic(
            kind, tb.params, tb.analyses[0], point.vdd, direction, t_data
        )
        (workdir / "wave.txt").write_text(wave_text(t, vectors))
        staged.log_path.write_text("synthetic log\n" + measure_lines(tb.measure, values))
        return runner.PointResult(
            point=point,
            status="ok",
            measurements={n: values[n] for n in tb.measure},
            **staged.refs,
            seconds=0.5,
        )

    return run_point


# ---------------------------------------------------------------------------
# waveform readers
# ---------------------------------------------------------------------------


class WaveformTests(unittest.TestCase):
    def test_transition_slews_pair_each_crossing_with_the_next(self):
        vdd = 1.2
        t = [k * 1e-12 for k in range(0, 1001)]
        v = []
        for x in t:  # 0 -> vdd -> 0 -> vdd -> 0 with 100 ps linear edges, period 400 ps
            ph = x % 400e-12
            v.append(
                ramp(ph, 0.0, 100e-12, 0.0, vdd)
                if ph < 200e-12
                else ramp(ph, 200e-12, 300e-12, vdd, 0.0)
            )
        rises = bench_mod.transition_slews(t, v, vdd, rising=True)
        falls = bench_mod.transition_slews(t, v, vdd, rising=False)
        self.assertEqual((len(rises), len(falls)), (3, 2))
        for got in rises + falls:
            self.assertAlmostEqual(got / 80e-12, 1.0, places=9)
        self.assertEqual(bench_mod.transition_slews([0.0, 1.0], [0.0, 0.5], vdd, rising=True), [])
        # A kinked edge: 0.12 V at 0.126 ps, 1.08 V at 1.52 ps.
        got = bench_mod.transition_slews([0.0, 1.0, 2.0], [0.0, 0.95, 1.2], vdd, rising=True)
        self.assertAlmostEqual(got[0], 1.52 - 0.12 / 0.95, places=12)

    def test_probe_slew_uses_only_the_selected_transition(self):
        times = [0, 100 * PS, 200 * PS, 300 * PS]
        for rising in (True, False):
            for trace, mid_ps, expected in (
                ([0.0, 0.8, 0.0, 1.0], 62.5, None),  # Finishes short of the far threshold.
                ([0.0, 1.0, 0.2, 1.0], 237.5, None),  # Starts past the near threshold.
                ([0.0, 0.5, 0.0, 1.0], 100, None),  # Touches the midpoint and turns back.
                ([0.0, 0.8, 0.0, 1.0], 250, 80 * PS),  # A complete edge in the same trace.
            ):
                with self.subTest(rising=rising, trace=trace, mid_ps=mid_ps):
                    values = trace if rising else [1.0 - v for v in trace]
                    crossings = bench_mod._crossings(
                        times, values, 0.5, "rising" if rising else "falling"
                    )
                    mid = min(crossings, key=lambda t: abs(t - mid_ps * PS))
                    slew = bench_mod._edge_slew(times, values, 1.0, mid, rising=rising)
                    if expected is None:
                        self.assertIsNone(slew)
                    else:
                        self.assertAlmostEqual(slew, expected, places=23)

    def test_settle_time_is_the_last_entry_into_the_band(self):
        vdd, band = 1.2, 0.12
        t = [k * 1e-12 for k in range(0, 401)]
        v = []
        for x in t:  # enters the band at 308 ps, dips to 0.7 VDD, back in the band at 358.33 ps
            v.append(ramp(x, 290e-12, 310e-12, 0.0, vdd))
            if 325e-12 <= x < 335e-12:
                v[-1] = ramp(x, 325e-12, 335e-12, vdd, 0.7 * vdd)
            elif 335e-12 <= x < 345e-12:
                v[-1] = 0.7 * vdd
            elif x >= 345e-12:
                v[-1] = ramp(x, 345e-12, 365e-12, 0.7 * vdd, vdd)
        entry = 345e-12 + 20e-12 * 0.24 / 0.36
        self.assertAlmostEqual(bench_mod.settle_time(t, v, vdd, band, 0.0), entry, places=15)
        settled = bench_mod.settle_time(t, v, vdd, band, 350e-12)
        self.assertAlmostEqual(settled, entry - 350e-12, places=13)
        self.assertAlmostEqual(bench_mod.settle_time(t, v, vdd, band, 360e-12), 0.0)
        self.assertAlmostEqual(bench_mod.settle_time(t, v, 0.0, band, 0.0), 0.0)
        self.assertAlmostEqual(bench_mod.settle_time(t, v, vdd, band, 400e-12), 400e-12)

    def test_rail_bit(self):
        self.assertEqual(bench_mod.rail_bit(1.2, 1.2), 1)
        self.assertEqual(bench_mod.rail_bit(1.081, 1.2), 1)
        self.assertIsNone(bench_mod.rail_bit(1.07, 1.2))
        self.assertIsNone(bench_mod.rail_bit(0.13, 1.2))
        self.assertEqual(bench_mod.rail_bit(0.12, 1.2), 0)
        self.assertIsNone(bench_mod.rail_bit(0.6, 1.2))

    def test_window_integral_interpolates_the_ends(self):
        t = [0.0, 1.0, 2.0, 3.0]
        self.assertAlmostEqual(bench_mod.window_integral(t, [1.0, 1.0, 1.0, 1.0], 0.0, 3.0), 3.0)
        self.assertAlmostEqual(bench_mod.window_integral(t, [0.0, 1.0, 2.0, 3.0], 0.5, 2.5), 3.0)
        self.assertAlmostEqual(bench_mod.window_integral(t, [0.0, 1.0, 2.0, 3.0], 1.0, 1.0), 0.0)
        for start, stop in ((-1.0, 1.0), (1.0, 4.0)):
            with self.assertRaises(bench_mod.ApertureError):
                bench_mod.window_integral(t, [0.0, 1.0, 2.0, 3.0], start, stop)

    def test_an_export_window_a_few_femtoseconds_short_at_its_start_is_read(self):
        # The tran card writes its start with six significant digits, so a
        # window asked to start at t_clk - lead can begin a few femtoseconds
        # early (as ngspice-47 wrote it in the mismatch campaign's decks,
        # where 2 of 2438 probe decks began 0.8 fs and 4.8 fs before it);
        # a window that starts a step late is the interpolated first sample.
        lead, observe, step = 7e-10, 3e-9, 2e-12
        t_data = data_edge("up")
        t_clk = t_data + 60 * PS
        tran = f"tran {step:g} {t_clk + observe:g} {t_clk - lead:g} {step:g}"
        tup = bench_mod.Tuple("nominal", "tt", 25, 1.2, 0.0)

        def read(shift):
            n = int(round((observe + lead) / step))
            samples = [t_clk - lead + shift + k * step for k in range(n + 1)]
            with mock.patch.object(_sampler_fixtures, "grid", lambda _: samples):
                t, vectors, _ = synthetic(
                    "sweep", {"t_half": 0.5e-9, "t_high": 0.2e-9, "t_clk": t_clk},
                    tran, 1.2, "up", t_data,
                )
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / bench_mod.WAVE_FILE
                path.write_text(wave_text(t, vectors))
                outcome = mock.Mock(
                    result=mock.Mock(status="ok"),
                    files={bench_mod.WAVE_FILE: path},
                    job=mock.Mock(
                        t_data_s=t_data, offset_s=-60 * PS, point=mock.Mock(corner_id="tt-s1-up")
                    ),
                )
                return bench_mod.read_sweep(outcome, tup, "up", None, lead, observe)[0]

        for shift in (-5e-15, -0.8e-15, 0.0, step):
            with self.subTest(shift=shift):
                point = read(shift)
                self.assertEqual(point.captured_bit, 1)
                self.assertEqual(point.q_valid, True)
                self.assertAlmostEqual(point.nominal_offset_s, -60 * PS)
                self.assertLessEqual(abs(point.offset_s + 60 * PS), 1e-15)
        for shift in (-20 * PS, 20 * PS):
            with self.subTest(shift=shift), self.assertRaisesRegex(
                bench_mod.ApertureError, "the export window .* does not cover"
            ):
                read(shift)

    def test_ring_summary_recovers_a_known_ring(self):
        vdd = 1.2
        t = [k * 2e-12 for k in range(0, 6001)]
        out = [edge_wave(x, E0, T_LOADED, RISE, FALL, vdd) for x in t]
        s = bench_mod.ring_summary(t, out, vdd, 6)
        self.assertAlmostEqual(s["t0_s"] / T_LOADED, 1.0, places=6)
        self.assertLess(abs(s["rise_slew_s"] / RISE - 1.0), 0.02)
        self.assertLess(abs(s["fall_slew_s"] / FALL - 1.0), 0.03)
        self.assertAlmostEqual(s["rising_edges_s"][0] / E0, 1.0, places=6)
        self.assertAlmostEqual(s["falling_edges_s"][0], E0 + T_LOADED / 2, places=15)
        self.assertAlmostEqual(s["falling_edges_s"][4], data_edge("down"), places=15)
        self.assertAlmostEqual(s["rising_edges_s"][4], data_edge("up"), places=15)
        self.assertEqual((s["out_min_v"], s["out_max_v"]), (0.0, vdd))
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.ring_summary(t, out, vdd, 20)
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.ring_summary(t, [0.5 * vdd] * len(t), vdd, 2)
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.ring_summary(t, out, vdd, 0)

    def test_an_output_short_of_90_percent_has_no_slew_unless_asked_for(self):
        vdd = 1.2
        t = [k * 2e-12 for k in range(0, 6001)]
        out = [min(edge_wave(x, E0, T_LOADED, RISE, FALL, vdd), 0.83 * vdd) for x in t]
        with self.assertRaisesRegex(bench_mod.ApertureError, "10 % and 90 %"):
            bench_mod.ring_summary(t, out, vdd, 6)
        s = bench_mod.ring_summary(t, out, vdd, 6, complete_swing=False)
        self.assertAlmostEqual(s["t0_s"] / T_LOADED, 1.0, places=6)
        self.assertEqual((s["out_min_v"], s["out_max_v"]), (0.0, 0.83 * vdd))
        self.assertIsNone(s["rise_slew_s"])
        self.assertIsNone(s["fall_slew_s"])
        self.assertGreaterEqual(len(s["rising_edges_s"]), 6 + 2)

    def test_data_pin_charge(self):
        vdd = 1.2
        t = [k * 2e-12 for k in range(0, 2001)]
        d = [
            ramp(x, 100e-12, 300e-12, 0.0, vdd)
            if x < 1e-9
            else ramp(x, 1000e-12, 1200e-12, vdd, 0.0)
            for x in t
        ]
        i = [-2e-15 * (b - a) / 2e-12 for a, b in zip(d, d[1:])] + [0.0]
        windows = [(0.0, 900e-12, "up"), (900e-12, 2e-9, "down")]
        r = bench_mod.data_pin_charge(t, d, i, vdd, windows)
        self.assertAlmostEqual(r["c_up_f"], 2e-15, places=21)
        self.assertAlmostEqual(r["c_down_f"], 2e-15, places=21)
        self.assertAlmostEqual(r["q_up_c"], 2.4e-15, places=21)
        self.assertAlmostEqual(r["q_down_c"], 2.4e-15, places=21)
        self.assertEqual((r["n_up"], r["n_down"]), (1, 1))
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.data_pin_charge(t, d, i, vdd, [(0.0, 900e-12, "up")])
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.data_pin_charge(t, d, i, vdd, [(0.0, 900e-12, "up"), (900e-12, 5e-9, "down")])

    def test_a_later_ring_cycle_cannot_substitute_for_the_reference_crossing(self):
        # The slow-hot control at -707 ps: the old 700 ps export lead would
        # miss the selected rising edge but contain the next one and a valid Q.
        vdd, period = 1.08, 1996.03 * PS
        t_data = 4e-9
        tc = t_data + 707 * PS
        t = [tc - 700 * PS + (k + 1) * 2 * PS for k in range(1850)]
        out = [edge_wave(x, t_data, period, 400 * PS, 288 * PS, vdd) for x in t]
        clk = [ramp(x, tc - 625 * PS, tc + 625 * PS, 0, vdd) for x in t]
        q = [ramp(x, tc + 300 * PS, tc + 390 * PS, 0, vdd) for x in t]
        with self.assertRaisesRegex(bench_mod.ApertureError, "differs from the reference"):
            bench_mod.sample_point(t, out, clk, q, q, vdd, direction="up", t_data_s=t_data,
                                   max_edge_shift_s=5 * PS)

    def test_sample_point_reads_the_nearest_edge_of_the_right_kind(self):
        vdd = 1.2
        t = [k * 2e-12 for k in range(0, 2001)]
        tc = 300e-12
        clk = [ramp(x, tc - 100e-12, tc + 100e-12, 0.0, vdd) for x in t]
        # Rising 50 % crossings at 200 ps and 400 ps: both inside the window,
        # and the falling ones at 300 ps and 500 ps.
        out = [edge_wave(x, 400e-12, 200e-12, 60e-12, 40e-12, vdd) for x in t]
        sa = [ramp(x, 600e-12, 690e-12, 0.0, vdd) for x in t]
        r = bench_mod.sample_point(t, out, clk, sa, sa, vdd, direction="up", t_data_s=400e-12)
        self.assertAlmostEqual(r["offset_s"], 100e-12, places=15)
        self.assertEqual(r["captured_bit"], 1)
        self.assertAlmostEqual(r["clk_to_q_s"], 381e-12, places=13)
        self.assertAlmostEqual(r["q_delay_s"], 345e-12, places=13)
        self.assertTrue(r["q_valid"])
        self.assertIsNone(r["disturbance_v"])
        r = bench_mod.sample_point(t, out, clk, sa, sa, vdd, direction="down", t_data_s=500e-12)
        self.assertAlmostEqual(r["offset_s"], 200e-12, places=15)
        self.assertEqual(r["captured_bit"], 1)  # 0 -> vdd is the new bit only for a rising edge
        # A held value with a dip that re-enters the band: resolved by the
        # settle criterion, and the dip is reported as the disturbance.
        held = [vdd if not 400e-12 <= x <= 430e-12 else 0.7 * vdd for x in t]
        rail_v = [vdd] * len(t)
        r = bench_mod.sample_point(
            t, out, clk, held, rail_v, vdd, direction="down", t_data_s=500e-12
        )
        self.assertEqual(r["captured_bit"], 1)
        self.assertAlmostEqual(r["clk_to_q_s"], 131e-12, places=12)
        self.assertAlmostEqual(r["disturbance_v"], 0.36, places=12)
        self.assertEqual(r["q_disturbance_v"], 0.0)
        self.assertTrue(r["q_valid"])
        self.assertIsNone(r["q_delay_s"])
        r = bench_mod.sample_point(
            t, out, clk, rail_v, held, vdd, direction="down", t_data_s=500e-12
        )
        self.assertAlmostEqual(r["q_disturbance_v"], 0.36, places=12)
        self.assertFalse(r["q_valid"])
        # Q crosses halfway but fails to reach the final rail.
        r = bench_mod.sample_point(
            t, out, clk, sa, [0.8 * v for v in sa], vdd, direction="up", t_data_s=400e-12
        )
        self.assertIsNotNone(r["q_delay_s"])
        self.assertFalse(r["q_valid"])
        r = bench_mod.sample_point(
            t, out, clk, rail_v, rail_v, vdd, direction="down", t_data_s=500e-12
        )
        self.assertEqual((r["captured_bit"], r["clk_to_q_s"], r["disturbance_v"]), (1, 0.0, 0.0))
        # A node that ends between the rails captures no bit and has no clock-to-Q.
        mid = [0.5 * vdd] * len(t)
        r = bench_mod.sample_point(t, out, clk, mid, mid, vdd, direction="up", t_data_s=400e-12)
        self.assertIsNone(r["captured_bit"])
        self.assertIsNone(r["clk_to_q_s"])
        flat = [0.0] * len(t)
        with self.assertRaises(bench_mod.ApertureError):  # the clock never crosses
            bench_mod.sample_point(t, out, flat, sa, sa, vdd, direction="up", t_data_s=400e-12)
        with self.assertRaises(bench_mod.ApertureError):  # the data never crosses
            bench_mod.sample_point(t, flat, clk, sa, sa, vdd, direction="up", t_data_s=400e-12)


# ---------------------------------------------------------------------------
# the sweep extractor
# ---------------------------------------------------------------------------


def synthetic_sweep(direction, offsets):
    """``Point``s of the synthetic sampler on ``offsets`` (the nominal grid)."""
    b_su, b_ho = (B_UP, H_UP) if direction == "up" else (B_DOWN, H_DOWN)
    new = bench_mod.NEW_BIT[direction]
    mid = 0.5 * (b_su + b_ho)
    points = []
    for k, off in enumerate(offsets):
        if off < b_su:
            bit, clk = new, T_SETTLE + (20 * PS if off >= b_su - 2 * PS else 0.0)
        elif off >= b_ho:
            bit, clk = 1 - new, (261 * PS if off < b_ho + 20 * PS else 0.0)
        elif abs(off - mid) < 0.5 * PS:
            bit, clk = None, None
        elif off < mid:
            bit, clk = new, 5 * T_SETTLE + 81 * PS
        else:
            bit, clk = 1 - new, 2.5 * T_SETTLE
        points.append(
            bench_mod.Point(
                offset_s=off,
                captured_bit=bit,
                clk_to_q_s=clk,
                nominal_offset_s=off,
                disturbance_v=0.36 if bit == 1 - new and clk else None,
                corner_id=f"{direction}-{k}",
            )
        )
    return points


def coarse(step=10 * PS, lo=-60 * PS, hi=60 * PS):
    n = int(round((hi - lo) / step))
    return [lo + k * step for k in range(n + 1)]


class ExtractorTests(unittest.TestCase):
    def test_unresolved_gaps_on_either_plateau_are_refused(self):
        for bits, plateau in (
            ([1, 1, None, 1, 0, 0, 0], "capture"),
            ([1, 1, 1, 0, None, 0, 0], "hold"),
        ):
            with self.subTest(plateau=plateau):
                points = [
                    bench_mod.Point(offset * PS, bit, 100 * PS if bit is not None else None)
                    for offset, bit in zip(range(-3, 4), bits)
                ]
                with self.assertRaisesRegex(bench_mod.ApertureError, f"on the clean {plateau} plateau"):
                    bench_mod.extract_aperture(points, new_bit=1, nominal_clk_to_q_s=100 * PS)

    def test_adjacent_capture_and_hold_have_zero_lower_bound(self):
        points = [bench_mod.Point(i * PS, bit, 100 * PS) for i, bit in enumerate((1, 1, 0))]
        aperture = bench_mod.extract_aperture(points, new_bit=1, nominal_clk_to_q_s=100 * PS)
        self.assertEqual(aperture["aperture_inner_s"], 0.0)

    def test_coarse_sweep_brackets_the_window_within_one_step(self):
        for direction, (b_su, b_ho), (last, first) in (
            ("up", (B_UP, H_UP), (-50 * PS, -10 * PS)),
            ("down", (B_DOWN, H_DOWN), (40 * PS, 60 * PS)),
        ):
            with self.subTest(direction):
                new = bench_mod.NEW_BIT[direction]
                ap = bench_mod.extract_aperture(
                    synthetic_sweep(direction, coarse()), new, nominal_clk_to_q_s=T_SETTLE
                )
                self.assertAlmostEqual(ap["last_clean_capture_offset_s"], last, places=19)
                self.assertAlmostEqual(ap["first_clean_hold_offset_s"], first, places=19)
                truth = b_ho - b_su
                step = 10 * PS
                self.assertTrue(
                    truth - 2 * step <= ap["aperture_inner_s"] <= truth, ap["aperture_inner_s"]
                )
                self.assertTrue(truth <= ap["aperture_s"] <= truth + 2 * step, ap["aperture_s"])
                self.assertTrue(ap["aperture_inner_s"] <= truth <= ap["aperture_s"])
                self.assertEqual(ap["nominal_clk_to_q_s"], T_SETTLE)
                self.assertAlmostEqual(
                    ap["clk_to_q_limit_s"], bench_mod.CLK_TO_Q_DEGRADATION * T_SETTLE
                )
                self.assertEqual(ap["n_points"], 13)
                self.assertEqual(len(ap["inside"]), ap["n_inside"])
                self.assertEqual(ap["unresolved_offsets_s"], [])
                self.assertAlmostEqual(ap["disturbance_max_v"], 0.36)
                # Offsets below -30 ps are the setup plateau: two of them for a
                # rising edge (its window reaches further down), four for a falling one.
                plateau_n = 2 if direction == "up" else 4
                self.assertEqual(ap["plateau_clk_to_q_s"], [T_SETTLE] * plateau_n)
                for got, want in zip(
                    ap["capture_bracket_nominal_s"] + ap["hold_bracket_nominal_s"],
                    [last, last + 10 * PS, first - 10 * PS, first],
                ):
                    self.assertAlmostEqual(got, want, places=19)

    def test_fine_pass_narrows_the_window_to_the_fine_step(self):
        for direction, b_su, b_ho, last, first in (
            ("up", B_UP, H_UP, -41 * PS, -15 * PS),
            ("down", B_DOWN, H_DOWN, 40 * PS, 56 * PS),
        ):
            with self.subTest(direction):
                new = bench_mod.NEW_BIT[direction]
                pts = synthetic_sweep(direction, coarse())
                ap = bench_mod.extract_aperture(pts, new, nominal_clk_to_q_s=T_SETTLE)
                fine_offsets_of = lambda a: bench_mod.fine_offsets(a, 10 * PS, PS)
                fine = fine_offsets_of(ap)
                self.assertEqual(len(fine), 18)
                self.assertTrue(all(x not in coarse() for x in fine))
                merged = bench_mod.extract_aperture(
                    pts + synthetic_sweep(direction, fine), new, nominal_clk_to_q_s=T_SETTLE
                )
                truth = b_ho - b_su
                self.assertTrue(merged["aperture_inner_s"] <= truth <= merged["aperture_s"])
                self.assertAlmostEqual(merged["last_clean_capture_offset_s"], last, places=19)
                self.assertAlmostEqual(merged["first_clean_hold_offset_s"], first, places=19)
                self.assertAlmostEqual(merged["aperture_s"], truth + PS, places=19)
                self.assertAlmostEqual(merged["aperture_inner_s"], truth - PS, places=19)
                self.assertEqual(merged["n_points"], 31)
                grid_offsets = coarse() + fine
                self.assertEqual(merged["n_inside"], sum(b_su <= o < b_ho for o in grid_offsets))
                # The centre is simulated only where a bracket holds it.
                middle = 0.5 * (b_su + b_ho)
                centre = [middle] if any(abs(x - middle) < 0.5 * PS for x in fine) else []
                self.assertEqual(len(merged["unresolved_offsets_s"]), len(centre))
                for got, want in zip(merged["unresolved_offsets_s"], centre):
                    self.assertAlmostEqual(got / PS, want / PS, places=9)
                self.assertEqual(len(fine_offsets_of(ap)), 18)

    def test_an_unresolved_offset_is_inside_the_window(self):
        every = [(-60 + k) * PS for k in range(121)]
        for direction, b_su, b_ho in (("up", B_UP, H_UP), ("down", B_DOWN, H_DOWN)):
            with self.subTest(direction):
                pts = synthetic_sweep(direction, every)
                ap = bench_mod.extract_aperture(
                    pts, bench_mod.NEW_BIT[direction], nominal_clk_to_q_s=T_SETTLE
                )
                self.assertEqual(ap["unresolved_offsets_s"], [0.5 * (b_su + b_ho)])
                self.assertEqual(ap["n_inside"], int(round((b_ho - b_su) / PS)))
                self.assertTrue(all(p.clean is None for p in pts if b_su <= p.offset_s < b_ho))
                self.assertTrue(all(p.clean == "new" for p in pts if p.offset_s < b_su))
                self.assertTrue(all(p.clean == "old" for p in pts if p.offset_s >= b_ho))
                self.assertAlmostEqual(ap["aperture_s"], b_ho - b_su + PS, places=19)
                self.assertAlmostEqual(ap["aperture_inner_s"], b_ho - b_su - PS, places=19)
                # A slower capture two picoseconds below the setup bound is still clean.
                self.assertTrue(
                    all(p.clean == "new" and p.clk_to_q_s == T_SETTLE + 20 * PS
                        for p in pts if b_su - 2 * PS <= p.offset_s < b_su)
                )

    def test_a_window_narrower_than_a_coarse_step_shares_its_bracket(self):
        # The last clean capture and the first clean hold are neighbouring
        # coarse offsets: one bracket, simulated once.
        def answer(o):
            return bench_mod.Point(
                offset_s=o, captured_bit=1 if o < 0 else 0, clk_to_q_s=T_SETTLE, nominal_offset_s=o
            )

        points = [answer(o) for o in (-30 * PS, -20 * PS, -10 * PS, 0.0, 10 * PS)]
        ap = bench_mod.extract_aperture(points, 1, nominal_clk_to_q_s=T_SETTLE)
        self.assertEqual(ap["capture_bracket_nominal_s"], [-10 * PS, 0.0])
        self.assertEqual(ap["hold_bracket_nominal_s"], [-10 * PS, 0.0])
        self.assertAlmostEqual(ap["aperture_s"], 10 * PS, places=19)
        fine = bench_mod.fine_offsets(ap, 10 * PS, PS)
        self.assertEqual(len(fine), 9)  # -9 ps .. -1 ps, once
        for got, want in zip(fine, [(-9 + k) * PS for k in range(9)]):
            self.assertAlmostEqual(got, want, places=20)
        merged = bench_mod.extract_aperture(
            points + [answer(o) for o in fine], 1, nominal_clk_to_q_s=T_SETTLE
        )
        self.assertAlmostEqual(merged["aperture_s"], PS, places=19)  # -1 ps .. 0 ps
        self.assertEqual(merged["n_inside"], 0)
        self.assertAlmostEqual(ap["hold_disturbance_max_v"], 0.0)

    def test_boundary_check_judges_the_simulated_grid_not_the_measured_offsets(self):
        # The sampling pulse moves the swept ring edge by a fraction of a
        # picosecond, so the measured offsets sit off the fine grid; the
        # boundary check must judge the grid the fine pass simulated.
        bench = bench_mod.load_bench(BENCH_PATH)
        tup, direction, t_ref = bench.tuples[0], "up", 4.67e-9
        fine, coarse_step = bench.sweep["fine_step_s"], bench.sweep["coarse_step_s"]
        grid = coarse()
        ap = bench_mod.extract_aperture(
            synthetic_sweep(direction, grid), 1, nominal_clk_to_q_s=T_SETTLE
        )
        grid += bench_mod.fine_offsets(ap, coarse_step, fine)

        def measured(points):
            # What read_sweep hands back: the measured offset and data edge
            # carry the pulse's shift, which steps up at the hold boundary.
            def shift(o):
                return (0.3 if o < H_UP else 0.4) * PS

            return [
                dataclasses.replace(
                    p,
                    offset_s=p.nominal_offset_s + shift(p.nominal_offset_s),
                    t_data_s=t_ref + shift(p.nominal_offset_s),
                    energy_sample_j=1.0e-15,
                )
                for p in points
            ]

        r = bench_mod.direction_result(
            bench, tup, direction, measured(synthetic_sweep(direction, grid)),
            with_fine=True, t_data_ref_s=t_ref, baseline={"clk_to_q_s": T_SETTLE},
        )
        self.assertEqual(
            [c["name"] for c in r["checks"]],
            [
                "window_bracketed_up",
                "plateau_delay_stable_up",
                "data_edge_unchanged_by_pulse_up",
                "fine_pass_resolved_boundaries_up",
            ],
        )
        self.assertEqual([c for c in r["checks"] if not c["pass"]], [])
        # The measured hold bracket is a fine step plus the pulse's shift.
        slack = r["aperture"]["aperture_s"] - r["aperture"]["aperture_inner_s"]
        self.assertAlmostEqual(slack, 2 * fine + 0.1 * PS, places=16)
        # A fine pass that left a boundary a coarse step wide is caught.
        r = bench_mod.direction_result(
            bench, tup, direction, measured(synthetic_sweep(direction, coarse())),
            with_fine=True, t_data_ref_s=t_ref, baseline={"clk_to_q_s": T_SETTLE},
        )
        (bad,) = [c for c in r["checks"] if c["name"] == "fine_pass_resolved_boundaries_up"]
        self.assertFalse(bad["pass"])
        self.assertIn("more than", bad["detail"])

    def test_fine_offsets_are_refused_for_an_incommensurate_grid(self):
        ap = bench_mod.extract_aperture(
            synthetic_sweep("up", coarse()), 1, nominal_clk_to_q_s=T_SETTLE
        )
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.fine_offsets(ap, 10 * PS, 3 * PS)
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.fine_offsets(ap, 10 * PS, 10 * PS)

    def test_negative_controls_are_refused(self):
        good = synthetic_sweep("up", coarse())

        def edited(overrides):
            out = []
            for p in good:
                bit, clk = overrides.get(round(p.offset_s / PS), (p.captured_bit, p.clk_to_q_s))
                out.append(dataclasses.replace(p, captured_bit=bit, clk_to_q_s=clk))
            return out

        every = {round(o / PS): None for o in coarse()}
        cases = {
            "never captures the new value": edited({k: (0, 0.0) for k in every}),
            "never holds the old value": edited({k: (1, T_SETTLE) for k in every}),
            "window not bracketed below": edited({-60: (None, None)}),
            "window not bracketed above, a slow hold": edited({60: (0, 9 * T_SETTLE)}),
            "window not bracketed above, the new value": edited({60: (1, T_SETTLE)}),
            "clean captures and holds interleave": edited({40: (1, T_SETTLE), 50: (0, 0.0)}),
            "a resolved point without a clock-to-Q": edited({-20: (1, None)}),
            "a negative clock-to-Q": edited({-20: (1, -1e-12)}),
        }
        for label, points in cases.items():
            with self.subTest(label):
                with self.assertRaises(bench_mod.ApertureError):
                    bench_mod.extract_aperture(points, 1, nominal_clk_to_q_s=T_SETTLE)
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.extract_aperture(good[:2], 1, nominal_clk_to_q_s=T_SETTLE)
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.extract_aperture(
                good + [dataclasses.replace(good[5])], 1, nominal_clk_to_q_s=T_SETTLE
            )
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.extract_aperture(
                [dataclasses.replace(p, offset_s=math.nan) for p in good], 1, nominal_clk_to_q_s=T_SETTLE
            )
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.classify(
                [dataclasses.replace(p, captured_bit=2) for p in good], 1, nominal_clk_to_q_s=T_SETTLE
            )
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.classify(
                [dataclasses.replace(p, clk_to_q_s=math.inf) for p in good], 1, nominal_clk_to_q_s=T_SETTLE
            )
        # The wrong data direction for a sweep: the falling-data sweep's new bit is 0.
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.extract_aperture(
                synthetic_sweep("down", coarse()), 1, nominal_clk_to_q_s=T_SETTLE
            )

    def test_plateau_energies_and_union(self):
        up = synthetic_sweep("up", coarse())
        down = synthetic_sweep("down", coarse())
        for p in up + down:
            p.energy_sample_j = 12e-15 if p.captured_bit == 1 else 6e-15
        ap_up = bench_mod.extract_aperture(up, 1, nominal_clk_to_q_s=T_SETTLE)
        ap_down = bench_mod.extract_aperture(down, 0, nominal_clk_to_q_s=T_SETTLE)
        e_up = bench_mod.plateau_energies(up)
        self.assertEqual((e_up["e_toggle_j"], e_up["e_hold_j"]), (12e-15, 6e-15))
        e_down = bench_mod.plateau_energies(down)
        self.assertEqual((e_down["e_toggle_j"], e_down["e_hold_j"]), (6e-15, 12e-15))
        union = bench_mod.union_window({"up": ap_up, "down": ap_down})
        self.assertAlmostEqual(union["start_s"], -50 * PS, places=19)
        self.assertAlmostEqual(union["end_s"], 60 * PS, places=19)
        self.assertAlmostEqual(union["aperture_s"], 110 * PS, places=19)
        self.assertAlmostEqual(union["aperture_inner_s"] / PS, 90, places=9)
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.union_window({"up": ap_up, "down": None})
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.union_window({"up": ap_up})
        for p in up:
            p.energy_sample_j = None
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.plateau_energies(up)


# ---------------------------------------------------------------------------
# the sweep limits (issue #115)
# ---------------------------------------------------------------------------


#: A fast synthetic ring: half-periods of 200 ps, inside the bench's +-200 ps
#: extent, with edges fast enough for them.
FAST_PERIOD, FAST_SLEW = 400 * PS, 40 * PS


@contextmanager
def fast_ring():
    """Patches the fixture into a fast ring with 400 ps periods and 40 ps edges."""
    with (
        mock.patch.object(_sampler_fixtures, "T_LOADED", FAST_PERIOD),
        mock.patch.object(_sampler_fixtures, "RISE", FAST_SLEW),
        mock.patch.object(_sampler_fixtures, "FALL", FAST_SLEW),
    ):
        yield


class SweepLimitTests(unittest.TestCase):
    #: What record 20261228-171600-d20d7d2 states for l050-3s-ob (issue #115):
    #: the loaded half-periods and the probe decks' clock delays, in ps.
    L050_NOMINAL = (
        {"t_high_s": 357.2 * PS, "t_low_s": 284.7 * PS},
        {"up": 147.9 * PS, "down": 123.9 * PS},
    )
    L050_FAST = (
        {"t_high_s": 225.1 * PS, "t_low_s": 176.8 * PS},
        {"up": 80.1 * PS, "down": 62.5 * PS},
    )
    #: The same from record 20261228-161601-d20d7d2 for the committed ring.
    COMMITTED_FAST = (
        {"t_high_s": 332.6 * PS, "t_low_s": 390.8 * PS},
        {"up": 53.8 * PS, "down": 54.2 * PS},
    )

    def limits(self, halves, delays, direction, lo=-200 * PS, hi=200 * PS):
        keys = ("t_high_s", "t_low_s") if direction == "up" else ("t_low_s", "t_high_s")
        neighbours = {"after_s": halves[keys[0]], "before_s": halves[keys[1]]}
        return bench_mod.sweep_limits(
            neighbours, delays, direction, lo_cap_s=lo, hi_cap_s=hi, step_s=10 * PS
        )

    def test_half_periods_are_the_means_of_the_trailing_ones(self):
        vdd = 1.2
        t = [k * 2e-12 for k in range(0, 6001)]
        out = [edge_wave(x, E0, T_LOADED, RISE, FALL, vdd) for x in t]
        halves = bench_mod.half_periods(bench_mod.ring_summary(t, out, vdd, 6), 6)
        self.assertAlmostEqual(halves["t_high_s"], T_LOADED / 2, places=19)
        self.assertAlmostEqual(halves["t_low_s"], T_LOADED / 2, places=19)
        self.assertAlmostEqual(halves["t_high_min_s"], halves["t_high_max_s"], places=19)
        # An unequal duty: every high half 300 ps, every low one 500 ps.
        def uneven(t, e0, period, rise, fall, vdd):
            ph = (t - e0) % period
            return vdd if ph < 300e-12 else 0.0

        with mock.patch.object(_sampler_fixtures, "edge_wave", uneven):
            out = [_sampler_fixtures.edge_wave(x, E0, 800 * PS, 1e-12, 1e-12, vdd) for x in t]
            halves = bench_mod.half_periods(bench_mod.ring_summary(t, out, vdd, 4), 4)
        self.assertAlmostEqual(halves["t_high_s"], 300 * PS, places=15)
        self.assertAlmostEqual(halves["t_low_s"], 500 * PS, places=15)
        with self.assertRaises(bench_mod.ApertureError):
            bench_mod.half_periods({"rising_edges_s": [0.0], "falling_edges_s": [1.0]}, 2)

    def test_clock_path_reads_both_buffers_against_the_pins(self):
        for direction, delay, data_buffer in (
            ("up", 22 * PS, T_DB_UP),
            ("down", 98 * PS, T_DB_DOWN),
        ):
            with self.subTest(direction):
                t_data = data_edge(direction)
                tran = f"tran 2e-12 {t_data + 3e-9:g} 0 2e-12"
                t, v, _ = synthetic(
                    "sweep",
                    {"t_half": 0.5e-9, "t_high": 0.2e-9, "t_clk": t_data},
                    tran,
                    1.2,
                    direction,
                    t_data,
                )
                path = bench_mod.clock_path(
                    t, v["v(out)"], v["v(clk)"], v["v(xs.di)"], v["v(xs.c0)"], 1.2,
                    direction=direction, t_data_s=t_data,
                )
                self.assertAlmostEqual(path["offset_s"], 0.0, places=15)
                self.assertAlmostEqual(path["clock_buffer_delay_s"], T_CB, places=15)
                self.assertAlmostEqual(path["data_buffer_delay_s"], data_buffer, places=14)
                self.assertAlmostEqual(path["clock_delay_s"], delay, places=14)
                self.assertAlmostEqual(path["data_slew_at_latch_s"], DI_SLEW, places=14)
                self.assertAlmostEqual(path["clock_slew_at_latch_s"], 40 * PS, places=14)
                # The probe's data edge must be the reference's own.
                with self.assertRaisesRegex(bench_mod.ApertureError, "differs from the reference"):
                    bench_mod.clock_path(
                        t, v["v(out)"], v["v(clk)"], v["v(xs.di)"], v["v(xs.c0)"], 1.2,
                        direction=direction, t_data_s=t_data + 100 * PS, max_edge_shift_s=5 * PS,
                    )
        # The window centre lies a lead ahead of the clock delay: the limits
        # derived from it must still hold the window.
        for direction, centre in (("up", 0.5 * (B_UP + H_UP)), ("down", 0.5 * (B_DOWN + H_DOWN))):
            delay = T_CB - (T_DB_UP if direction == "up" else T_DB_DOWN)
            self.assertAlmostEqual(delay - centre, WINDOW_LEAD, places=15)

    def test_delayed_buffer_crossing_is_paired_by_cycle(self):
        # A rising pin crossing at 1000 ps causes di to fall at 1110 ps.
        # The fall at 910 ps belongs to the preceding cycle.
        period, first, tc = 200 * PS, 200 * PS, 1000 * PS
        t = [i * PS for i in range(1601)]

        def pin(x):
            if x < first - 20 * PS:
                return 0.0
            return edge_wave(x, first, period, 20 * PS, 20 * PS, 1.0)

        path = bench_mod.clock_path(
            t, [pin(x) for x in t],
            [ramp(x, tc - 10 * PS, tc + 10 * PS, 0., 1.) for x in t],
            [1.0 - pin(x - 110 * PS) for x in t],
            [ramp(x, tc + 115 * PS, tc + 135 * PS, 0., 1.) for x in t],
            1.0, direction="up", t_data_s=tc,
        )
        self.assertAlmostEqual(path["data_buffer_delay_s"] / PS, 110)
        self.assertAlmostEqual(path["clock_delay_s"] / PS, 15)
        limits = self.limits({"t_high_s": period / 2, "t_low_s": period / 2},
                             {"up": path["clock_delay_s"]}, "down")
        self.assertEqual((limits["lo_s"], limits["hi_s"]), (-50 * PS, 60 * PS))

    def test_limits_follow_the_other_edges_kind_and_the_extent(self):
        # l050-3s-ob at nominal: the falling-edge sweep may start at -100 ps
        # only, where its next rising edge is clear of the clock; the rising
        # one keeps the whole extent.
        halves, delays = self.L050_NOMINAL
        up, down = self.limits(halves, delays, "up"), self.limits(halves, delays, "down")
        self.assertEqual((up["lo_s"], up["hi_s"]), (-200 * PS, 200 * PS))
        self.assertEqual((up["capped_lo"], up["capped_hi"]), (False, True))
        self.assertAlmostEqual(up["derived_lo_s"], -203.3 * PS, places=15)
        self.assertEqual((down["lo_s"], down["hi_s"]), (-100 * PS, 200 * PS))
        self.assertEqual(down["other_direction"], "up")
        self.assertAlmostEqual(down["half_after_s"], 284.7 * PS, places=15)
        self.assertAlmostEqual(down["half_before_s"], 357.2 * PS, places=15)
        self.assertAlmostEqual(down["clock_delay_s"], 147.9 * PS, places=15)
        self.assertEqual(down["n_points"], 31)
        # At fast/cold/high both of its sweeps narrow, the rising one at the
        # top too: the previous falling edge must have been taken.
        halves, delays = self.L050_FAST
        up, down = self.limits(halves, delays, "up"), self.limits(halves, delays, "down")
        self.assertEqual((up["lo_s"], up["hi_s"]), (-130 * PS, 180 * PS))
        self.assertEqual((up["capped_lo"], up["capped_hi"]), (False, False))
        self.assertEqual((down["lo_s"], down["hi_s"]), (-60 * PS, 200 * PS))
        self.assertEqual((down["capped_lo"], down["capped_hi"]), (False, True))
        # The committed ring's half-periods keep every sweep at the full extent.
        halves, delays = self.COMMITTED_FAST
        for d in ("up", "down"):
            lim = self.limits(halves, delays, d)
            self.assertEqual((lim["lo_s"], lim["hi_s"]), (-200 * PS, 200 * PS), d)
            self.assertEqual((lim["capped_lo"], lim["capped_hi"]), (True, True), d)
            self.assertEqual(lim["n_points"], 41, d)
        self.assertEqual(bench_mod.coarse_offsets(up["lo_s"], up["hi_s"], 10 * PS)[0], up["lo_s"])
        self.assertEqual(len(bench_mod.coarse_offsets(-200 * PS, 200 * PS, 10 * PS)), 41)

    def test_bounds_come_from_the_reference_edges_own_neighbours(self):
        # Every rise is 400 ps after the last, but from the sixth cycle on the
        # ring is high for only 150 ps where the earlier half-periods, and so
        # the trailing mean, say 200 ps.
        rising = [100 * PS + 400 * PS * k for k in range(12)]
        falling = [r + (150 if k == 4 else 200) * PS for k, r in enumerate(rising)]
        summary = {"t_data_s": rising[4], "rising_edges_s": rising, "falling_edges_s": falling}
        self.assertAlmostEqual(
            bench_mod.half_periods(summary, 6)["t_high_s"], 200 * PS, places=18
        )
        near = bench_mod.neighbour_distances(summary, "up")
        self.assertAlmostEqual(near["after_s"], 150 * PS, places=18)
        self.assertAlmostEqual(near["before_s"], 200 * PS, places=18)
        lim = bench_mod.sweep_limits(
            near, {"up": 22 * PS, "down": 98 * PS}, "up",
            lo_cap_s=-200 * PS, hi_cap_s=200 * PS, step_s=10 * PS,
        )
        # The next fall reaches the latch 30 ps or more after the clock.
        self.assertEqual(lim["lo_s"], -20 * PS)
        self.assertGreaterEqual(
            lim["lo_s"] + near["after_s"] - 98 * PS, bench_mod.NEXT_EDGE_CLEARANCE_S
        )
        down = bench_mod.neighbour_distances({**summary, "t_data_s": falling[4]}, "down")
        self.assertAlmostEqual(down["before_s"], 150 * PS, places=18)
        self.assertAlmostEqual(down["after_s"], 250 * PS, places=18)
        with self.assertRaisesRegex(bench_mod.ApertureError, "lacks an opposite crossing"):
            bench_mod.neighbour_distances({**summary, "t_data_s": falling[-1]}, "down")

    def test_a_ring_too_fast_for_any_clear_range_is_not_searched(self):
        halves = {"t_high_s": 45 * PS, "t_low_s": 45 * PS}
        lim = self.limits(halves, {"up": 100 * PS, "down": 100 * PS}, "up")
        self.assertFalse(lim["usable"])
        self.assertEqual((lim["lo_s"], lim["hi_s"], lim["n_points"]), (90 * PS, 90 * PS, 1))
        self.assertIn("no range clear of the ring's other edges", lim["reason"])
        self.assertIn("which leaves 1 coarse offsets", lim["reason"])
        unsearched = bench_mod.unsearched_direction("up", lim["reason"])
        self.assertEqual([c["name"] for c in unsearched["checks"]], ["window_bracketed_up"])
        self.assertEqual(unsearched["points"], [])

# ---------------------------------------------------------------------------
# recorded controls, configuration and decks
# ---------------------------------------------------------------------------


class RecordedControlTests(unittest.TestCase):
    def test_settled_controls_reproduce_the_recorded_windows(self):
        corners = SIM_DIR / bench_mod.EXPERIMENT / "corners"
        traces = corners / "20261229-010314-af2adc0" / "evidence"
        sweeps = {}
        for record_id in ("20261228-161601-d20d7d2", "20261228-171600-d20d7d2"):
            source = corners / record_id / "evidence/sampler-aperture.json"
            evidence = json.loads(source.read_text())
            sweeps[record_id] = {t["tuple"]: t["directions"] for t in evidence["tuples"]}

        bench = bench_mod.load_bench(BENCH_PATH)
        with tempfile.TemporaryDirectory() as tmp:
            wave = Path(tmp) / bench_mod.WAVE_FILE
            for tup in bench.tuples:
                for d in bench_mod.DIRECTIONS:
                    # Both ring configurations produced this same control trace.
                    job = bench_mod.baseline_job(bench, tup, d)
                    trace = traces / f"{job.point.corner_id}.txt.gz"
                    wave.write_bytes(gzip.decompress(trace.read_bytes()))
                    outcome = bench_mod.DeckOutcome(
                        job, runner.PointResult(job.point, "ok"), {bench_mod.WAVE_FILE: wave}
                    )
                    control = bench_mod.read_baseline(outcome, bench)
                    self.assertNotIn("error", control, job.point.corner_id)
                    for record_id, directions in sweeps.items():
                        with self.subTest(record=record_id, pvt=tup.name, direction=d):
                            sweep = directions[tup.name][d]
                            points = [
                                bench_mod.Point(**{**p, "clean": None}) for p in sweep["points"]
                            ]
                            aperture = bench_mod.extract_aperture(
                                points, bench_mod.NEW_BIT[d],
                                nominal_clk_to_q_s=control["clk_to_q_s"],
                            )
                            self.assertEqual(
                                [p.clean for p in points], [p["clean"] for p in sweep["points"]]
                            )
                            for edge in ("last_clean_capture_offset_s", "first_clean_hold_offset_s"):
                                self.assertEqual(aperture[edge], sweep["aperture"][edge])


class ConfigTests(unittest.TestCase):
    def test_committed_ring_recipe_matches_its_record(self):
        readme = (SIM_DIR / "harness" / "README.md").read_text()
        recipe = readme.split("### Reproducing the committed-ring record", 1)[1]
        intro, command, _ = recipe.split("```", 2)
        link = re.search(r"\]\(\.\./sampler-aperture/records/([^/)]+)\.md\)", intro)
        self.assertIsNotNone(link, "missing link to the committed-ring record")
        record_id = link.group(1)
        experiment = SIM_DIR / bench_mod.EXPERIMENT
        record = (experiment / "records" / f"{record_id}.md").read_text()
        evidence = json.loads(
            (experiment / "corners" / record_id / "evidence" / "sampler-aperture.json").read_text()
        )

        with self.subTest(field="source revision"):
            # The run stamped its dirty parent d20d7d2. This clean commit
            # contains the measured harness and the manifest used by the run.
            # Keep the pair verifiable even in CI's shallow checkout.
            pin = re.search(r"\bat commit `([0-9a-f]{40})`", intro)
            self.assertIsNotNone(pin, "missing full source commit in the recipe")
            self.assertEqual(
                (record_id, pin.group(1)),
                ("20261228-161601-d20d7d2", "77350853fec7a0dc85f2b1b585860c210d058d32"),
            )

        with self.subTest(field="klt version"):
            version = re.search(r"\bklt `([^`]+)`", intro)
            self.assertIsNotNone(version, "missing klt version in the recipe")
            self.assertEqual({version.group(1)}, {d["klt_version"] for d in evidence["dispatches"]})

        with self.subTest(field="predecessor"):
            args = command.split()
            predecessor = args[args.index("--supersedes") + 1]
            recorded = re.search(r"^\*\*Supersedes\*\*: (\S+)$", record, re.MULTILINE)
            self.assertIsNotNone(recorded, "linked record has no predecessor")
            self.assertEqual(predecessor, recorded.group(1))

    def test_committed_bench_loads(self):
        bench = bench_mod.load_bench(BENCH_PATH)
        self.assertEqual(
            [t.name for t in bench.tuples], ["nominal", "slow_hot_low", "fast_cold_high"]
        )
        self.assertEqual(
            [(t.corner, t.temp_c, t.vdd) for t in bench.tuples],
            [("tt", 25.0, 1.2), ("ss", 125.0, 1.08), ("ff", -40.0, 1.32)],
        )
        self.assertEqual(bench.clock["slew_10_90_s"], 1.0e-9)
        self.assertAlmostEqual(bench.half_swing_s, 0.625e-9)
        self.assertEqual(bench.sweep["edge_index"], EDGE_INDEX)
        # The configured extent is the most any sweep reaches: the coarse
        # grid over all of it is 41 offsets with 0 in the middle.
        extent = bench_mod.coarse_offsets(
            bench.sweep["lo_s"], bench.sweep["hi_s"], bench.sweep["coarse_step_s"]
        )
        self.assertEqual(len(extent), 41)
        self.assertAlmostEqual(extent[20], 0.0, places=18)
        self.assertEqual(len(bench.design_netlists), 2)
        self.assertTrue(all(p.is_file() for p in bench.design_netlists))
        self.assertIn("interp", bench.options)
        # The ring decks must run past the swept edge and the whole window: the
        # loaded periods measured in bring-up are 1.13, 2.00 and 0.72 ns.
        for t, period in zip(bench.tuples, (1.14e-9, 2.0e-9, 0.73e-9)):
            swept = (
                0.1418e-9 + (EDGE_INDEX - 1) * period
                + bench.sweep["hi_s"] + bench.clock["observe_s"]
            )
            self.assertGreater(t.ring_tstop_s, swept, "the ring decks must cover the swept edge")

    def _copy(self, mutate):
        raw = json.loads(BENCH_PATH.read_text())
        mutate(raw)
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        root = Path(holder.name)
        testbench = root / "sim" / bench_mod.EXPERIMENT / "testbench"
        shutil.copytree(SIM_DIR / bench_mod.EXPERIMENT / "testbench", testbench)
        shutil.copytree(SIM_DIR.parent / "design", root / "design")
        path = testbench / bench_mod.BENCH_FILENAME
        path.write_text(json.dumps(raw))
        return path

    def test_an_earlier_manifest_uses_the_shipped_baseline_control(self):
        path = self._copy(lambda raw: raw["fragments"].pop("baseline"))
        bench = bench_mod.load_bench(path)
        self.assertEqual(bench.fragments["baseline"], BENCH_PATH.with_name("baseline.sp"))

    def test_bad_configurations_are_refused(self):
        cases = {
            "unknown top-level key": lambda r: r.update(extra=1),
            "missing fragment": lambda r: r["fragments"].pop("load"),
            "missing design file": lambda r: r["design_netlists"].append("../../design/none.sp"),
            "duplicate tuple name": lambda r: r["tuples"].append(dict(r["tuples"][0])),
            "clock lead shorter than half the ramp": lambda r: r["clock"].update(lead_s=0.6e-9),
            "observation shorter than the pulse": lambda r: r["clock"].update(observe_s=1.0e-9),
            "fine step not a divisor of the coarse step": lambda r: r["sweep"].update(
                fine_step_s=3e-12
            ),
            "range not on the coarse grid": lambda r: r["sweep"].update(hi_s=2.05e-10),
            "sweep range reversed": lambda r: r["sweep"].update(lo_s=2.0e-10),
            "edge index zero": lambda r: r["sweep"].update(edge_index=0),
            "periods zero": lambda r: r["sweep"].update(periods=0),
            "ring amplitude out of range": lambda r: r["checks"].update(min_ring_amplitude=1.5),
            "hold disturbance out of range": lambda r: r["checks"].update(max_hold_disturbance=0.9),
            "unknown check": lambda r: r["checks"].update(tolerance=1.0),
            "missing check": lambda r: r["checks"].pop("min_ring_amplitude"),
            "non-string option": lambda r: r.update(options=[1]),
            "empty design list": lambda r: r.update(design_netlists=[]),
            "tuple field missing": lambda r: r["tuples"][0].pop("ring_tstop_s"),
        }
        for label, mutate in cases.items():
            with self.subTest(label):
                with self.assertRaises(bench_mod.BenchError):
                    bench_mod.load_bench(self._copy(mutate))

    def test_duplicate_key_is_refused(self):
        for label, old, new in (
            ("sweep", '"edge_index": 5', '"edge_index": 5, "edge_index": 4'),
            (
                "checks",
                '"min_ring_amplitude": 0.9',
                '"min_ring_amplitude": 0.9, "min_ring_amplitude": 0.8',
            ),
        ):
            with self.subTest(label):
                path = self._copy(lambda r: None)
                path.write_text(path.read_text().replace(old, new))
                with self.assertRaises(bench_mod.BenchError):
                    bench_mod.load_bench(path)

    def test_comment_is_not_a_setting(self):
        sections = {
            "top level": lambda r: r,
            "fragments": lambda r: r["fragments"],
            "tuple": lambda r: r["tuples"][1],
            "clock": lambda r: r["clock"],
            "sweep": lambda r: r["sweep"],
            "transient": lambda r: r["transient"],
            "checks": lambda r: r["checks"],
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

    def test_fractional_picosecond_grid_is_refused_before_composing_decks(self):
        path = self._copy(lambda raw: raw["sweep"].update(fine_step_s=0.5e-12))
        with self.assertRaisesRegex(bench_mod.BenchError, "deck ID precision"):
            bench_mod.load_bench(path)


class DeckTests(unittest.TestCase):
    def setUp(self):
        self.bench = bench_mod.load_bench(BENCH_PATH)
        self.tup = self.bench.tuples[0]
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.variant = _fake_pdk.write_fake_pdk(self.root)
        self.env = _fake_pdk.env(self.variant)
        self.env.__enter__()
        self.pdk = bench_mod.sg13g2.find_sg13g2_pdk(SIM_DIR)
        self.hook = bench_mod.design_hook([p.read_text() for p in self.bench.design_netlists])

    def tearDown(self):
        self.env.__exit__()
        self.tmp.cleanup()

    def test_ring_jobs_have_unique_ids_and_their_own_analyses(self):
        for tup in self.bench.tuples:
            jobs = bench_mod.ring_jobs(self.bench, tup)
            ids = [j.point.corner_id for j in jobs]
            self.assertEqual(len(ids), len(set(ids)))
            self.assertEqual([j.kind for j in jobs], ["bare", "ref", "ref", "static", "static"])
            self.assertEqual([j.direction for j in jobs[1:3]], ["up", "down"])
            self.assertEqual(jobs[0].tb.netlist.name, "bare.sp")
            self.assertTrue(all(j.tb.netlist.name == "ring.sp" for j in jobs[1:3]))
            self.assertEqual((jobs[1].tb.params["old"], jobs[2].tb.params["old"]), (0, 1))
            # A t_clk beyond the run parks the clock low: the reference deck.
            self.assertGreater(jobs[1].tb.params["t_clk"], tup.ring_tstop_s)
            self.assertIn(f"tran 2e-12 {tup.ring_tstop_s:g} 0 2e-12", jobs[1].tb.analyses[0])
            self.assertIn("wrdata wave.txt v(out) v(xs.sa) v(q) i(vvq)", jobs[1].tb.analyses[1])
            self.assertIn("wrdata wave.txt v(out)", jobs[0].tb.analyses[1])
            levels = [j.tb.params["d_lev"] for j in jobs[3:]]
            self.assertEqual(levels, [0.0, tup.vdd])
            self.assertEqual(jobs[3].tb.netlist.name, "static.sp")
            self.assertIn("interp", jobs[0].tb.options)
            self.assertEqual(jobs[0].tb.claim, bench_mod.CLAIM)
            self.assertTrue(jobs[0].tb.evidence.is_characterization)

    def test_every_composed_deck_defines_the_parameters_its_fragment_reads(self):
        jobs = bench_mod.ring_jobs(self.bench, self.tup)
        jobs.append(bench_mod.baseline_job(self.bench, self.tup, "up"))
        jobs.append(bench_mod.load_job(self.bench, self.tup, RISE, FALL))
        jobs += bench_mod.sweep_jobs(self.bench, self.tup, "up", 4.6696e-9, [40 * PS], "c")
        self.assertEqual({j.tb.netlist.stem for j in jobs}, set(self.bench.fragments))
        for job in jobs:
            deck = runner.compose_deck(job.tb, self.pdk, job.point, extra_subckts=self.hook)
            defined = set(re.findall(r"(?m)^\.param (\w+)=", deck))
            read = bench_mod.testbench_mod.fragment_parameters(job.tb.netlist.read_text())
            self.assertTrue(read, job.tb.netlist.name)
            self.assertLessEqual(read, defined, job.tb.netlist.name)

    @unittest.skipUnless(shutil.which("ngspice"), "ngspice is not installed")
    def test_settled_data_decks_capture_both_polarities_in_ngspice(self):
        pdk = dataclasses.replace(self.pdk, osdi_names=())  # level-1 test devices
        for d in bench_mod.DIRECTIONS:
            with self.subTest(direction=d):
                job = bench_mod.baseline_job(self.bench, self.tup, d)
                work = self.root / d
                run = runner.run_point(job.tb, pdk, job.point, work, extra_subckts=self.hook)
                outcome = bench_mod.DeckOutcome(job, run, {"wave.txt": work / "wave.txt"})
                control = bench_mod.read_baseline(outcome, self.bench)
                self.assertNotIn("error", control)
                self.assertGreater(control["clk_to_q_s"], 0.0)

    def test_a_fragment_parameter_without_a_value_is_refused(self):
        self.assertEqual(
            bench_mod.testbench_mod.fragment_parameters(
                "* {in_comment}\nV1 a 0 pwl(0 {T_a-1e-9} {max(b, 2)*c} 0) ; {tail}\n"
            ),
            {"t_a", "b", "c"},
        )
        with self.assertRaisesRegex(bench_mod.BenchError, r"bare\.sp.*ring_mm"):
            bench_mod._testbench(self.bench, "bare", [], {}, {})

    def test_sweep_jobs_params_and_unique_ids(self):
        t_data = 4.6696e-9
        offsets = bench_mod.coarse_offsets(-200 * PS, 200 * PS, 10 * PS)
        jobs = []
        for d in ("up", "down"):
            jobs += bench_mod.sweep_jobs(self.bench, self.tup, d, t_data, offsets, "c")
        ids = [j.point.corner_id for j in jobs]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(jobs), 2 * len(offsets))
        up = jobs[0]
        self.assertEqual(up.tb.params["t_clk"], t_data - offsets[0])  # offset = t_data - t_clk
        self.assertEqual(up.tb.params["t_half"], self.bench.half_swing_s)
        self.assertEqual(up.tb.params["t_high"], 2.0e-10)
        self.assertEqual(up.tb.params["old"], 0)
        self.assertEqual(jobs[len(offsets)].tb.params["old"], 1)
        self.assertEqual(
            up.tb.analyses[0],
            f"tran 2e-12 {t_data - offsets[0] + 3e-09:g} {t_data - offsets[0] - 7e-10:g} 2e-12",
        )
        self.assertEqual(up.tb.analyses[1], "wrdata wave.txt " + " ".join(bench_mod.SWEEP_VECTORS))
        self.assertEqual(set(up.tb.measure), {"sa_final_v", "q_final_v", "t_end_s"})
        self.assertTrue(all(j.tb.netlist.name == "ring.sp" for j in jobs))
        self.assertEqual(up.tag, f"c-up-m{abs(offsets[0]) * 1e12:04.0f}")
        self.assertEqual((up.direction, up.offset_s, up.t_data_s), ("up", offsets[0], t_data))
        # The export window starts before the clock ramp and outlasts the pulse.
        clk, half, high = up.tb.params["t_clk"], up.tb.params["t_half"], up.tb.params["t_high"]
        self.assertLess(clk - 7e-10, clk - half)
        self.assertGreater(clk + 3e-09, clk + 3 * half + high)
        self.assertGreater(up.tb.params["t_stop"], clk + 3 * half + high)

    def test_load_job_geometry(self):
        job = bench_mod.load_job(self.bench, self.tup, RISE, FALL)
        g = bench_mod.load_geometry(RISE, FALL, 1.0e-9, 4e-12)
        # The cell's mm_ok rides along at the PDK's default.
        self.assertEqual(
            {k: v for k, v in job.tb.params.items() if k not in bench_mod.NOMINAL_MM},
            g["params"],
        )
        self.assertEqual(
            {k: job.tb.params[k] for k in bench_mod.NOMINAL_MM}, bench_mod.NOMINAL_MM
        )
        self.assertIn(f"tran 2e-12 {g['params']['t_stop']:g} 0 2e-12", job.tb.analyses[0])
        self.assertEqual(job.tb.netlist.name, "load.sp")
        self.assertEqual([w[2] for w in g["windows"]], ["up", "down", "up", "down"])
        self.assertTrue(all(w[1] < g["params"]["t_stop"] for w in g["windows"]))
        self.assertAlmostEqual(g["params"]["t_rise"], RISE / 0.8)
        self.assertAlmostEqual(g["params"]["t_fall"], FALL / 0.8)

    def test_composed_deck_inlines_the_design_and_takes_parameters(self):
        t_data = 4.6696e-9
        job = bench_mod.sweep_jobs(self.bench, self.tup, "up", t_data, [40 * PS], "c")[0]
        deck = runner.compose_deck(job.tb, self.pdk, job.point, extra_subckts=self.hook)
        self.assertIn(".subckt sampler d clk q vdd", deck)
        self.assertIn(".subckt sro_ring out vdd PARAMS: na=0 nt=2p", deck)
        self.assertIn("XCN3 c1 c0 0 0 sg13_lv_nmos w=0.30u l=0.15u", deck)
        self.assertIn("pre_osdi", deck)
        self.assertAlmostEqual(job.tb.params["t_clk"], 4.6296e-9, places=18)
        self.assertIn(".param t_clk=4.629", deck)
        self.assertIn(".param old=0", deck)
        self.assertIn(".options interp", deck)
        self.assertIn(f".temp {self.tup.temp_c!r}", deck)
        self.assertIn(".lib ", deck)
        self.assertIn("v(xs.sa)={old*vdd_val}", job.tb.netlist.read_text())
        self.assertEqual(deck.count(".control"), 2)  # the OSDI prelude and the measurement
        portable = runner.compose_deck(
            job.tb, self.pdk, job.point, extra_subckts=self.hook, portable=True
        )
        self.assertIn(f"$PDK_ROOT/{self.pdk.variant}/", portable)
        self.assertIn("frozen/ring.sp", portable)
        self.assertNotIn(str(self.variant), portable)
        ref = bench_mod.ring_jobs(self.bench, self.tup)[2]
        deck = runner.compose_deck(ref.tb, self.pdk, ref.point, extra_subckts=self.hook)
        self.assertIn(".param old=1", deck)
        self.assertNotIn(".options interp\n.options interp", deck)

    def test_an_absent_experiment_is_a_usage_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = bench_mod.run_bench(Path(tmp) / "nowhere", tuples="nominal")
            self.assertEqual(report["exit"], bench_mod.EXIT_USAGE)
            self.assertIn("No such file", report["reason"])


# ---------------------------------------------------------------------------
# the whole bench on synthetic waveforms
# ---------------------------------------------------------------------------


class EndToEndTests(unittest.TestCase):
    """The whole bench on a temporary copy of the experiment, with the
    simulator and the fleet injected."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        sim = self.root / "sim"
        (sim / bench_mod.EXPERIMENT).mkdir(parents=True)
        shutil.copytree(
            SIM_DIR / bench_mod.EXPERIMENT / "testbench", sim / bench_mod.EXPERIMENT / "testbench"
        )
        shutil.copytree(SIM_DIR.parent / "design", self.root / "design")
        self.bench_path = sim / bench_mod.EXPERIMENT / "testbench" / bench_mod.BENCH_FILENAME
        self._set_sweep(lo_s=-60 * PS, hi_s=60 * PS)
        shutil.copy(SIM_DIR / "pdk.json", sim / "pdk.json")
        shutil.copy(SIM_DIR / "toolchain.json", sim / "toolchain.json")
        self.variant = _fake_pdk.write_fake_pdk(self.root)
        self.env = _fake_pdk.env(self.variant)
        self.env.__enter__()
        self.sim = sim

    def tearDown(self):
        self.env.__exit__()
        self.tmp.cleanup()

    def _set_sweep(self, **settings):
        raw = json.loads(self.bench_path.read_text())
        raw["sweep"].update(settings)
        self.bench_path.write_text(json.dumps(raw))

    def _run(self, backend="local", **kwargs):
        injections = dict(
            which=lambda name: f"/fake/bin/{name}",
            osdi_support=lambda: (True, "fake osdi"),
            ngspice_version=lambda: "ngspice-47",
            run_point=fake_run_point(),
        )
        injections.update(kwargs)
        return bench_mod.run_bench(self.sim, self.root / "scratch", backend=backend, **injections)

    def _record_text(self, report):
        path = self.sim / bench_mod.EXPERIMENT / "records" / f"{report['record_id']}.md"
        self.assertTrue(path.is_file())
        return path.read_text()

    def _record_evidence(self, report):
        bundle = self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"]
        return json.loads((bundle / "evidence" / "sampler-aperture.json").read_text())

    def test_a_buffered_ring_is_started_on_a_loop_node_in_the_ring_decks(self):
        bench = bench_mod.load_bench(BENCH_PATH)
        ring = SIM_DIR.parent / "design" / "starved-ring" / "candidates" / "l050-3s-ob.sp"
        buffered = dataclasses.replace(
            bench, design_netlists=(ring, *bench.design_netlists[1:])
        )
        for chosen, expected in ((bench, ()), (buffered, (".ic v(xr.n1)=0",))):
            for job in bench_mod.ring_jobs(chosen, chosen.tuples[0]):
                with self.subTest(kind=job.kind, expected=expected):
                    self.assertEqual(
                        job.tb.deck_lines, expected if job.kind in ("bare", "ref") else ()
                    )

    def test_another_ring_drives_the_sampler_under_its_own_name(self):
        candidate = self.root / "design" / "starved-ring" / "candidates" / "l050-3s.sp"
        report = self._run(ring=str(candidate))
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        text = self._record_text(report)
        self.assertIn("design/starved-ring/candidates/l050-3s.sp`, sha256 `", text)
        self.assertNotIn("design/starved-ring/sro_ring.sp`", text)
        self.assertIn("the series-starved ring whose output node drives it", text)
        self.assertNotIn("five-stage", text)
        snapshot = (
            self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"] / "design-snapshot.sp"
        ).read_text()
        self.assertIn("X3 out  n2   vdd sro_cell", snapshot)
        for bad, message in (
            (self.root / "design" / "none.sp", "is not a file"),
            (self.root / "design" / "sampler" / "sampler.sp", "does not define sro_ring"),
        ):
            with self.subTest(bad=bad.name):
                report = self._run(no_write=True, ring=str(bad))
            self.assertEqual(report["exit"], bench_mod.EXIT_USAGE)
            self.assertIn(message, report["reason"])

    def test_a_ring_that_cannot_drive_the_sampler_is_recorded_not_searched(self):
        real_edge_wave = edge_wave

        def clipped(t, e0, period, rise_slew, fall_slew, vdd):
            v = real_edge_wave(t, e0, period, rise_slew, fall_slew, vdd)
            return min(v, 0.83 * vdd) if period == T_LOADED else v

        with mock.patch.object(_sampler_fixtures, "edge_wave", clipped):
            report = self._run()
        self.assertEqual(report["status"], "fail")
        text = self._record_text(report)
        self.assertIn("**Status**: fail", text)
        self.assertIn("**FAIL** `ring_reaches_both_rails`", text)
        self.assertIn("ref-up 0.000 / 0.996 V of a 1.2 V rail", text)
        self.assertIn("ref-down 0.000 / 0.996 V of a 1.2 V rail", text)
        self.assertIn("bare 0.000 / 1.200 V of a 1.2 V rail", text)
        self.assertIn("**Union window**: not searched:", text)
        self.assertIn("**Data-pin load**: not measured", text)
        self.assertIn("incomplete", text)
        self.assertNotIn("coarse-", text.split("### Summary per tuple")[1])
        self.assertNotIn("- PASS `window_bracketed_up`", text)
        self.assertNotIn("PASS `ring_period_covers_aperture`", text)
        phases = text.split("**Where each phase ran**: ")[1].splitlines()[0]
        self.assertTrue(phases.startswith("ring: "), phases)
        self.assertNotIn("coarse", phases)
        for r in report["tuples"]:
            self.assertFalse(r["searched"])
            self.assertEqual(r["load"], None)
            self.assertIsNone(r["sizing"])
            self.assertEqual(r["directions"]["up"]["points"], [])
        # With a ring that swings, the same bench searches as before.
        report = self._run()
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertTrue(all(r["searched"] for r in report["tuples"]))

    def test_an_incomplete_probe_slew_is_recorded_with_the_window(self):
        full_di = _sampler_fixtures.di_wave

        def limited_di(t, e0, period, vdd):
            # Keep the midpoint while removing the 10 % and 90 % crossings.
            return 0.15 * vdd + 0.7 * full_di(t, e0, period, vdd)

        with mock.patch.object(_sampler_fixtures, "di_wave", limited_di):
            report = self._run(tuples="nominal")

        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertIsNotNone(report["tuples"][0]["union"])
        evidence = self._record_evidence(report)
        for direction in bench_mod.DIRECTIONS:
            probe = evidence["tuples"][0]["clock_path"][direction]
            self.assertIsNone(probe["data_slew_at_latch_s"])
            self.assertIsNotNone(probe["clock_delay_s"])
        self.assertEqual(self._record_text(report).count("10-90 % slew at the latch unavailable"), 2)

    def test_a_load_measurement_and_probes_do_not_count_as_offset_sweeps(self):
        self._set_sweep(lo_s=-200 * PS, hi_s=200 * PS, coarse_step_s=200 * PS)
        with fast_ring():
            report = self._run(tuples="nominal")

        self.assertEqual(report["status"], "fail", report.get("reason"))
        self.assertEqual([o.job.kind for o in report["_outcomes"]], ["probe", "probe"])
        result, = self._record_evidence(report)["tuples"]
        self.assertIsNotNone(result["load"])
        self.assertFalse(result["searched"])
        self.assertIsNone(result["union"])
        for direction, count in (("up", 2), ("down", 1)):
            with self.subTest(direction=direction):
                sweep = result["directions"][direction]
                self.assertEqual(sweep["points"], [])
                self.assertEqual(sweep["limits"]["n_points"], count)
                self.assertFalse(sweep["checks"][0]["pass"])
        text = self._record_text(report)
        self.assertIn("0 offset-sweep decks and 2 clock-delay probes", text)
        self.assertIn(
            "**Union window**: not searched: neither direction has three coarse offsets "
            "clear of the ring's other edges",
            text,
        )
        self.assertNotIn("the loaded ring's output does not reach both rails", text)
        self.assertIn("sweep up=not searched down=not searched", bench_mod.format_report(report))

    def test_drives_sampler_is_the_rails_check_and_a_complete_edge(self):
        good = {"out_min_v": 0.0, "out_max_v": 1.2, "rise_slew_s": 4e-10, "fall_slew_s": 2e-10}
        self.assertTrue(bench_mod.drives_sampler({"up": good, "down": good}, 1.2, 0.9))
        short = dict(good, out_max_v=0.996)
        self.assertFalse(bench_mod.drives_sampler({"up": short, "down": good}, 1.2, 0.9))
        no_slew = dict(good, rise_slew_s=None)
        self.assertFalse(bench_mod.drives_sampler({"up": good, "down": no_slew}, 1.2, 0.9))
        high = dict(good, out_min_v=0.2)
        self.assertFalse(bench_mod.drives_sampler({"up": high, "down": good}, 1.2, 0.9))

    def test_no_write_run_passes_and_records_nothing(self):
        report = self._run(no_write=True)
        self.assertEqual(report["status"], "pass", report.get("reason"))
        self.assertFalse((self.sim / bench_mod.EXPERIMENT / "records").exists())
        self.assertFalse((self.sim / bench_mod.EXPERIMENT / "corners").exists())
        self.assertTrue(report["checks"])
        self.assertEqual([c for c in report["checks"] if not c["pass"]], [])
        self.assertEqual(len(report["_outcomes"]), 3 * (4 + 26 + 36))

    def test_measured_window_matches_the_synthetic_sampler(self):
        report = self._run(no_write=True)
        for r in report["tuples"]:
            with self.subTest(r["tuple"]):
                up, down = r["directions"]["up"]["aperture"], r["directions"]["down"]["aperture"]
                self.assertAlmostEqual(up["last_clean_capture_offset_s"], -41 * PS, places=19)
                self.assertAlmostEqual(up["first_clean_hold_offset_s"], -15 * PS, places=19)
                self.assertAlmostEqual(up["aperture_s"], 26 * PS, places=19)
                self.assertAlmostEqual(up["aperture_inner_s"], 24 * PS, places=19)
                self.assertAlmostEqual(up["nominal_clk_to_q_s"], 381 * PS, delta=1 * PS)
                self.assertEqual(up["unresolved_offsets_s"], [])
                self.assertEqual(len(down["unresolved_offsets_s"]), 1)
                self.assertAlmostEqual(down["last_clean_capture_offset_s"], 40 * PS, places=19)
                self.assertAlmostEqual(down["first_clean_hold_offset_s"], 56 * PS, places=19)
                self.assertAlmostEqual(down["aperture_s"], 16 * PS, places=19)
                self.assertAlmostEqual(r["union"]["start_s"], -41 * PS, places=19)
                self.assertAlmostEqual(r["union"]["end_s"], 56 * PS, places=19)
                self.assertAlmostEqual(r["union"]["aperture_s"], 97 * PS, places=19)
                sizing = r["sizing"]
                self.assertAlmostEqual(sizing["ratio_union"], T_LOADED / (2 * 97 * PS), places=6)
                self.assertAlmostEqual(sizing["ratio"]["up"], T_LOADED / (2 * 26 * PS), places=6)
                self.assertAlmostEqual(sizing["ratio"]["down"], T_LOADED / (2 * 16 * PS), places=6)
                self.assertEqual(sizing["margin"], bench_mod.SIZING_MARGIN)
                self.assertTrue(sizing["holds"])
                self.assertAlmostEqual(r["ring"]["t0_loaded_s"] / T_LOADED, 1.0, places=6)
                self.assertAlmostEqual(r["ring"]["t0_bare_s"] / T_BARE, 1.0, places=6)
                self.assertAlmostEqual(r["ring"]["rise_slew_s"] / RISE, 1.0, places=2)
                # The boxcar pulse's edges may fall on either side of a sample.
                sample = I_TOGGLE * 2e-12 * r["vdd"]
                self.assertAlmostEqual(
                    r["energy"]["e_toggle_j"], I_TOGGLE * T_PULSE * r["vdd"], delta=2 * sample
                )
                self.assertAlmostEqual(
                    r["energy"]["e_hold_j"], I_HOLD * T_PULSE * r["vdd"], delta=2 * sample
                )
                self.assertAlmostEqual(
                    r["energy"]["p_tracking_w"], -I_TRACK * r["vdd"], delta=1e-16
                )
                self.assertAlmostEqual(r["energy"]["p_static_w"], -I_STATIC * r["vdd"], places=20)
                self.assertAlmostEqual(
                    r["energy"]["e_per_sample_at_fs_j"],
                    r["energy"]["e_sample_balanced_j"] - I_TRACK * r["vdd"] / 8e6,
                    delta=1e-23,
                )
                # A trapezoid over the ramp's two corners loses about a sample's worth.
                self.assertAlmostEqual(r["load"]["c_up_f"] / C_PIN, 1.0, delta=0.01)
                self.assertAlmostEqual(r["load"]["c_down_f"] / C_PIN, 1.0, delta=0.01)
                self.assertEqual(len(r["directions"]["up"]["points"]), 13 + 18)
                self.assertTrue(r["fine_pass"])
                self.assertEqual(
                    [c["name"] for c in r["checks"]][:3],
                    [
                        "ring_reaches_both_rails",
                        "ring_period_settled",
                        "sampler_holds_between_edges",
                    ],
                )
        self.assertEqual(
            [c["name"] for c in report["checks"]],
            [
                "ring_reaches_both_rails",
                "ring_period_settled",
                "sampler_holds_between_edges",
                "window_bracketed_up",
                "plateau_delay_stable_up",
                "data_edge_unchanged_by_pulse_up",
                "fine_pass_resolved_boundaries_up",
                "window_bracketed_down",
                "plateau_delay_stable_down",
                "data_edge_unchanged_by_pulse_down",
                "fine_pass_resolved_boundaries_down",
                "ring_period_covers_aperture",
            ]
            * 3,
        )

    def test_a_fast_ring_is_swept_only_where_its_own_edges_are_clear(self):
        # Use one recorded sweep to check both the measured windows and their evidence.
        self._set_sweep(lo_s=-200 * PS, hi_s=200 * PS)
        with fast_ring():
            report = self._run()

        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual(
            [d["phase"] for d in report["_dispatches"]],
            ["ring", "probe"]
            + [
                f"{p}-{t}"
                for t in ("nominal", "slow_hot_low", "fast_cold_high")
                for p in ("coarse", "fine")
            ],
        )
        self.assertEqual(len(report["_outcomes"]), 3 * (4 + 28 + 32 + 18 + 18))
        for r in report["tuples"]:
            path, halves = r["clock_path"], r["ring"]["half_periods"]
            self.assertAlmostEqual(halves["t_high_s"], FAST_PERIOD / 2, places=18)
            self.assertAlmostEqual(halves["t_low_s"], FAST_PERIOD / 2, places=18)
            self.assertAlmostEqual(path["up"]["clock_delay_s"], T_CB - T_DB_UP, places=14)
            self.assertAlmostEqual(path["down"]["clock_delay_s"], T_CB - T_DB_DOWN, places=14)
            self.assertAlmostEqual(path["up"]["clock_buffer_delay_s"], T_CB, places=15)
            self.assertAlmostEqual(path["down"]["data_buffer_delay_s"], T_DB_DOWN, places=14)
            up, down = (r["directions"][d]["limits"] for d in ("up", "down"))
            self.assertEqual((up["lo_s"], up["hi_s"]), (-70 * PS, 200 * PS))
            self.assertEqual((up["capped_lo"], up["capped_hi"]), (False, True))
            self.assertEqual((down["lo_s"], down["hi_s"]), (-140 * PS, 170 * PS))
            self.assertEqual((down["capped_lo"], down["capped_hi"]), (False, False))
            self.assertEqual((up["n_points"], down["n_points"]), (28, 32))
            for d, first, hold, width in (("up", -41, -15, 26), ("down", 40, 56, 16)):
                ap = r["directions"][d]["aperture"]
                self.assertAlmostEqual(ap["last_clean_capture_offset_s"], first * PS, places=19)
                self.assertAlmostEqual(ap["first_clean_hold_offset_s"], hold * PS, places=19)
                self.assertAlmostEqual(ap["aperture_s"], width * PS, places=19)

        text = self._record_text(report)
        for needle in (
            "probe: local `ngspice -b` on the submitting host; coarse-nominal:",
            "- `tt-p-up-p0000_25c_1.20v` ok:",
            "- `ff-p-down-p0000_-40c_1.32v` ok:",
            "- **Sweep limits**: loaded half-periods high 200.0 ps, low 200.0 ps; clock delay at the latch",
            "`up` 22.0 ps (clock buffer 125.0 ps after the pin, data buffer 103.0 ps after the ring node",
            "`down` 98.0 ps (clock buffer 125.0 ps after the pin, data buffer 27.0 ps after the ring node",
            "`up` sweeps -70 ps to 200 ps (derived -72.0 ps to 248.0 ps; the next `down` edge "
            "is estimated to reach the latch at least 30 ps after the clock at the lower limit, the previous one "
            "at least 50 ps before it at the upper), the reference edge's opposite crossings 200.0 ps before "
            "and 200.0 ps after it; the configured extent bounds it above; `down` sweeps "
            "-140 ps to 170 ps (derived -148.0 ps to 172.0 ps;",
            "never beyond -200 ps to 200 ps",
        ):
            self.assertIn(needle, text)
        evidence = self._record_evidence(report)
        self.assertIn("NEXT_EDGE_CLEARANCE_S", evidence["sweep_limits"])
        nominal = evidence["tuples"][0]
        self.assertAlmostEqual(nominal["ring"]["half_periods"]["t_high_s"], FAST_PERIOD / 2, places=18)
        self.assertEqual(nominal["directions"]["down"]["limits"]["lo_s"], -140 * PS)
        self.assertEqual(nominal["directions"]["up"]["limits"]["hi_s"], 200 * PS)
        self.assertEqual(nominal["clock_path"]["up"]["corner_id"], "tt-p-up-p0000_25c_1.20v")

    def test_a_sweep_starting_inside_the_window_is_left_unresolved(self):
        # At 320 ps the rising sweep's limits start at -30 ps, inside the
        # true window [-40.5, -15.5) ps: its slow captures there must not
        # become the baseline they are graded against.
        self._set_sweep(lo_s=-200 * PS, hi_s=200 * PS)
        with fast_ring(), mock.patch.object(_sampler_fixtures, "T_LOADED", 320 * PS):
            report = self._run(no_write=True, tuples="nominal")

        self.assertEqual(report["status"], "fail", report.get("reason"))
        result, = report["tuples"]
        up = result["directions"]["up"]
        self.assertEqual(up["limits"]["lo_s"], -30 * PS)
        self.assertEqual(up["points"][0]["captured_bit"], 1)
        self.assertGreater(up["points"][0]["clk_to_q_s"], 4 * T_SETTLE)
        self.assertIsNone(up["aperture"])
        self.assertIn("within the resolution limit", up["error"])
        self.assertIsNone(result["union"])

    def test_shifted_window_cannot_supply_its_own_nominal_clock_to_q(self):
        self._set_sweep(lo_s=-200 * PS, hi_s=100 * PS)
        with (fast_ring(), mock.patch.object(_sampler_fixtures, "B_UP", -80.5 * PS),
              mock.patch.object(_sampler_fixtures, "H_UP", -55.5 * PS)):
            report = self._run(tuples="nominal")

        self.assertEqual(report["status"], "fail")
        result, = self._record_evidence(report)["tuples"]
        up = result["directions"]["up"]
        self.assertEqual(up["limits"]["lo_s"], -70 * PS)
        self.assertAlmostEqual(up["baseline"]["clk_to_q_s"] / PS, T_SETTLE / PS)
        self.assertGreater(up["points"][0]["clk_to_q_s"], 4 * T_SETTLE)
        self.assertIsNone(up["points"][0]["clean"])
        self.assertIsNone(up["aperture"])
        self.assertIsNone(result["union"])
        self.assertIn("within the resolution limit", up["error"])

    def test_missing_buffer_cycle_leaves_both_sweeps_unsearched(self):
        full_di = _sampler_fixtures.di_wave

        def missing_pulse(t, e0, period, vdd):
            if e0 < t < e0 + period:
                return vdd
            return full_di(t, e0, period, vdd)

        with mock.patch.object(_sampler_fixtures, "di_wave", missing_pulse):
            report = self._run(tuples="nominal")
        self.assertEqual(report["status"], "fail")
        result, = self._record_evidence(report)["tuples"]
        self.assertIsNone(result["union"])
        self.assertFalse(result["searched"])
        for d in bench_mod.DIRECTIONS:
            self.assertIn("ambiguous probe", result["clock_path"][d]["error"])
            self.assertEqual(result["directions"][d]["points"], [])
        self.assertIsNotNone(result["load"])
        self.assertIn("clock-delay probe unresolved", self._record_text(report))

    def test_settled_data_control_must_toggle_the_loaded_output(self):
        sim = fake_run_point()

        def stuck_control(tb, pdk, point, workdir, **kwargs):
            result = sim(tb, pdk, point, workdir, **kwargs)
            if kind_of(tb) == "baseline" and tb.params["old"] == 0:
                path = Path(workdir) / bench_mod.WAVE_FILE
                rows = [line.split() for line in path.read_text().splitlines()]
                for row in rows:
                    row[-1] = "0"  # Q stays low while the slave toggles
                path.write_text("\n".join(" ".join(row) for row in rows) + "\n")
            return result

        report = self._run(tuples="nominal", run_point=stuck_control)
        self.assertEqual(report["status"], "fail")
        result, = self._record_evidence(report)["tuples"]
        up = result["directions"]["up"]
        self.assertIn("settled-data control lacks a clocked Q toggle", up["error"])
        self.assertIsNone(up["baseline"]["clk_to_q_s"])
        self.assertIsNone(up["aperture"])
        self.assertIsNotNone(result["directions"]["down"]["aperture"])
        self.assertIsNone(result["union"])

    def test_settled_data_control_must_end_inside_the_rail_band(self):
        for node, column in (("slave", 3), ("Q", 5)):
            with self.subTest(node=node):
                sim = fake_run_point()

                def unsettled_control(tb, pdk, point, workdir, **kwargs):
                    result = sim(tb, pdk, point, workdir, **kwargs)
                    if kind_of(tb) == "baseline" and tb.params["old"] == 0:
                        path = Path(workdir) / bench_mod.WAVE_FILE
                        rows = [line.split() for line in path.read_text().splitlines()]
                        rows[-1][column] = str(1.11 * point.vdd)  # past the band
                        path.write_text("\n".join(" ".join(row) for row in rows) + "\n")
                    return result

                report = self._run(tuples="nominal", run_point=unsettled_control)
                self.assertEqual(report["status"], "fail")
                result, = report["tuples"]
                up = result["directions"]["up"]
                self.assertIn(f"control's {node} ends outside", up["error"])
                self.assertIsNone(up["baseline"]["clk_to_q_s"])
                self.assertIsNone(up["aperture"])
                self.assertIsNotNone(result["directions"]["down"]["aperture"])

    def test_a_skipped_direction_leaves_the_balanced_energy_unavailable(self):
        self._set_sweep(
            lo_s=-200 * PS, hi_s=100 * PS, coarse_step_s=100 * PS, fine_step_s=10 * PS
        )
        with fast_ring():
            report = self._run(tuples="nominal")

        result, = report["tuples"]
        up, down = (result["directions"][d] for d in ("up", "down"))
        self.assertEqual(up["points"], [])
        self.assertIsNotNone(down["energy"])
        energy = result["energy"]
        for key in ("e_toggle_j", "e_hold_j", "e_sample_balanced_j", "e_per_sample_at_fs_j"):
            self.assertIsNone(energy[key], key)
        text = self._record_text(report)
        self.assertIn("balanced-stream energy per sample is unavailable", text)
        self.assertIn("`down` toggling", text)
        self.assertNotIn("with a balanced stream", text)

    def test_the_fixed_extent_catches_the_wrong_edge_of_a_fast_ring(self):
        # One tuple and a sparse grid still exercise the wrong-edge capture
        # at both extremes and have clean captures on the setup plateau.
        self._set_sweep(lo_s=-200 * PS, hi_s=200 * PS, coarse_step_s=40 * PS)
        derived = bench_mod.sweep_limits

        def whole_extent(halves, delays, direction, *, lo_cap_s, hi_cap_s, step_s):
            limits = derived(
                halves, delays, direction, lo_cap_s=lo_cap_s, hi_cap_s=hi_cap_s, step_s=step_s
            )
            return {
                **limits,
                "lo_s": lo_cap_s,
                "hi_s": hi_cap_s,
                "n_points": len(bench_mod.coarse_offsets(lo_cap_s, hi_cap_s, step_s)),
                "usable": True,
            }

        with fast_ring(), mock.patch.object(bench_mod, "sweep_limits", whole_extent):
            report = self._run(no_write=True, tuples="nominal")

        self.assertEqual(report["status"], "fail", report.get("reason"))
        self.assertEqual(
            [c["name"] for c in report["checks"] if not c["pass"]],
            ["window_bracketed_up", "window_bracketed_down"],
        )
        result, = report["tuples"]
        self.assertFalse(result["fine_pass"])
        self.assertIsNone(result["union"])
        for direction, index, offset, boundary, clean, delay in (
            ("up", 0, -200, "below", "old", 0.0),
            ("down", -1, 200, "above", "new", T_SETTLE),
        ):
            with self.subTest(direction=direction):
                sweep = result["directions"][direction]
                self.assertIn(f"window not bracketed {boundary}", sweep["error"])
                end = sweep["points"][index]
                self.assertEqual(end["nominal_offset_s"], offset * PS)
                self.assertEqual(end["captured_bit"], 0)
                self.assertEqual(end["clean"], clean)
                self.assertAlmostEqual(end["clk_to_q_s"], delay, places=14)

    def test_recorded_run_writes_an_append_only_record(self):
        report = self._run()
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        experiment = self.sim / bench_mod.EXPERIMENT
        text = self._record_text(report)
        for needle in (
            "CHARACTERIZED",
            "CHARACTERIZATION, not acceptance",
            "`tt` / 25 C / 1.20 V",
            "`ss` / 125 C / 1.08 V",
            "`ff` / -40 C / 1.32 V",
            "Subset of the mandated PVT matrix",
            "ngspice-47",
            "sim/sampler-aperture/testbench/bench.json",
            "Resolution criterion",
            "A noise-free transient has no thermal noise",
            "design/sampler/sampler.sp",
            "design/starved-ring/sro_ring.sp",
            "Union window",
            "`T_0` / (2 `A_s`) = ",
            "Points within 60 ps of the window",
            "unresolved",
            "local `ngspice -b` on the submitting host",
        ):
            self.assertIn(needle, text)
        self.assertNotIn("**FAIL**", text)
        self.assertIn("Process: tt, ss, ff", text)
        self.assertIn("42 of 45 combinations absent", text)
        self.assertNotIn("ff/-40 C/1.32 V", text)
        self.assertIn(
            "3 PVT tuples, with 186 offset-sweep decks and 6 clock-delay probes at offset 0",
            text,
        )
        bundle = experiment / "corners" / report["record_id"]
        self.assertFalse((bundle / "INCOMPLETE").exists())
        evidence = json.loads((bundle / "evidence" / "sampler-aperture.json").read_text())
        self.assertEqual(len(evidence["tuples"]), 3)
        self.assertIn(evidence["criterion"], text)
        self.assertEqual(len(evidence["design_sha256"]), 2)
        snapshot = (bundle / "design-snapshot.sp").read_text()
        self.assertIn(".subckt sampler d clk q vdd", snapshot)
        self.assertIn(".subckt sro_ring out vdd PARAMS: na=0 nt=2p", snapshot)
        # 5 ring decks per tuple, then per tuple 2 probes, 2 settled-data controls, the load deck, 26 coarse
        # and 36 fine sweep decks.
        self.assertEqual(len(list((bundle / "units").glob("*.spice"))), 3 * 5 + 3 * (4 + 1 + 26 + 36))
        self.assertEqual(len(list((bundle / "units").glob("*.log"))), 3 * 5 + 3 * (4 + 1 + 26 + 36))
        self.assertEqual(text.count("- `tt-c-up-"), 13)
        self.assertEqual(text.count("- `tt-c-down-"), 13)
        self.assertEqual(text.count("- `tt-f-"), 36)
        before = text
        with self.assertRaises(report_mod.RecordExists):
            report_mod.write_record(
                {"record_id": report["record_id"], "experiment": bench_mod.EXPERIMENT}, experiment
            )
        self.assertEqual(self._record_text(report), before)

    def test_recorded_local_decks_replay_after_the_checkout_moves(self):
        experiment = self.sim / bench_mod.EXPERIMENT
        original_fragments = {
            path.name: path.read_bytes() for path in (experiment / "testbench").glob("*.sp")
        }
        executed = {}

        def simulate(argv, *, cwd, **kwargs):
            deck = Path(argv[-1])
            deck_bytes = deck.read_bytes()
            text = deck_bytes.decode()
            includes = [line.split('"')[1] for line in text.splitlines()
                        if line.startswith('.include "frozen/')]
            self.assertEqual(len(includes), 1)
            fragment = Path(cwd) / includes[0]
            self.assertEqual(fragment.read_bytes(), original_fragments[fragment.name])
            executed.setdefault(deck.name, deck_bytes)
            self.assertEqual(deck_bytes, executed[deck.name])
            kind, params, tran, measures, direction = parse_deck(text)
            t_data = data_edge(direction) if direction else None
            t, vectors, values = synthetic(kind, params, tran, params["vdd_val"], direction, t_data)
            (Path(cwd) / "wave.txt").write_text(wave_text(t, vectors))
            return subprocess.CompletedProcess(argv, 0, measure_lines(measures, values), "")

        with mock.patch.object(runner, "subprocess") as process:
            process.run.side_effect = simulate
            report = self._run(tuples="nominal", run_point=runner.run_point)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        bundle = experiment / "corners" / report["record_id"]
        moved_bundle = bundle.rename(self.root / "moved-bundle")
        shutil.rmtree(self.sim)
        shutil.rmtree(self.root / "design")
        shutil.rmtree(self.root / "scratch")

        units = moved_bundle / "units"
        decks = sorted(units.glob("*.spice"))
        self.assertEqual({deck.name for deck in decks}, executed.keys())
        self.assertTrue(decks)
        for deck in decks:
            with self.subTest(deck=deck.name):
                self.assertNotIn(str(self.sim), deck.read_text())
                self.assertEqual(simulate(["ngspice", "-b", deck], cwd=units).returncode, 0)

    def test_local_parallel_records_the_same_requests_used_for_execution(self):
        klt = FakeFleet()
        report = self._run(
            backend=klt_request.LOCAL_PARALLEL, tuples="nominal", max_workers=6,
            run_point=mock.Mock(side_effect=AssertionError("expected klt execution")), submitter=klt,
        )
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertTrue(report["toolchain"]["conforms"])
        self.assertEqual(klt.backends, [klt_request.LOCAL_PARALLEL] * 4)
        self.assertEqual(klt.pdk_roots, [self.variant.parent] * 4)
        self.assertEqual([len(request["decks"]) for request in klt.calls], [5, 2, 29, 36])
        units = self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"] / "units"
        for request, phase in zip(klt.calls, report["_dispatches"]):
            self.assertEqual(request["backend"], klt_request.LOCAL_PARALLEL)
            self.assertEqual(request["options"]["max_workers"], 6)
            self.assertEqual(phase["resolved"], klt_request.LOCAL_PARALLEL)
            self.assertEqual(phase["max_workers"], 6)
            path = units / f"{phase['phase']}-klt-request.json"
            self.assertEqual(json.loads(path.read_text()), request)
        self.assertIn("`klt sim --backend local-parallel`", self._record_text(report))
        # One waveform on disk per declared output: the file klt delivered,
        # which is the file every sweep outcome's map names.
        workspace = Path(report["scratch_workspace"])
        delivered = sorted(
            outdir / d["id"] / name
            for outdir, call in zip(klt.outdirs, klt.calls)
            for d in call["decks"]
            for name in d["outputs"]
        )
        payloads = sorted(
            p
            for p in workspace.rglob("*")
            if p.is_file() and p.name in {q.name for q in delivered}
        )
        self.assertEqual(payloads, delivered)
        mapped = [Path(o.files[bench_mod.WAVE_FILE]) for o in report["_outcomes"]]
        self.assertEqual(len(set(mapped)), len(report["_outcomes"]))
        self.assertTrue(set(mapped) <= set(delivered))

    def test_a_fleet_request_carries_the_worker_limit(self):
        klt = FakeFleet()
        report = self._run(
            backend=klt_request.BATCH, tuples="nominal", max_workers=2,
            run_point=mock.Mock(side_effect=AssertionError("expected klt execution")), submitter=klt,
        )
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual(klt.backends, [klt_request.BATCH] * 4)
        units = self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"] / "units"
        for request, phase in zip(klt.calls, report["_dispatches"]):
            self.assertEqual(request["backend"], klt_request.BATCH)
            self.assertEqual(request["options"]["max_workers"], 2)
            self.assertEqual(phase["resolved"], klt_request.BATCH)
            path = units / f"{phase['phase']}-klt-request.json"
            self.assertEqual(json.loads(path.read_text()), request)
        # Without the flag the fleet chooses the pool: nothing is staged,
        # and the launch waits klt_request's default for capacity.
        klt = FakeFleet()
        report = self._run(
            backend=klt_request.BATCH, tuples="nominal",
            run_point=mock.Mock(side_effect=AssertionError("expected klt execution")), submitter=klt,
        )
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertNotIn("max_workers", klt.calls[0]["options"])
        self.assertEqual(
            [request["batch"]["capacity_wait_s"] for request in klt.calls],
            [klt_request.DEFAULT_CAPACITY_WAIT_S] * 4,
        )
        # --capacity-wait-s rides every request and every launch.
        klt = FakeFleet()
        report = self._run(
            backend=klt_request.BATCH, tuples="nominal", capacity_wait_s=2700,
            run_point=mock.Mock(side_effect=AssertionError("expected klt execution")), submitter=klt,
        )
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual([request["batch"]["capacity_wait_s"] for request in klt.calls], [2700] * 4)
        self.assertEqual(klt.capacity_waits, [2700] * 4)
        self.assertIn("capacity wait 2700 s", self._record_text(report))
        with self.assertRaises(bench_mod.BenchError) as refused:
            self._run(backend=klt_request.BATCH, tuples="nominal", capacity_wait_s=-1)
        self.assertIn("capacity_wait_s must be a non-negative number of seconds", str(refused.exception))
        # A local run has no pool to limit.
        report = self._run(backend=klt_request.LOCAL, tuples="nominal", max_workers=2)
        self.assertEqual(report["exit"], bench_mod.EXIT_USAGE)
        self.assertIn("--max-workers stages a worker limit on a klt request", report["reason"])
        report = self._run(backend=klt_request.BATCH, tuples="nominal", max_workers=0)
        self.assertEqual(report["exit"], bench_mod.EXIT_USAGE)
        self.assertIn("a positive integer", report["reason"])

    def test_local_parallel_results_match_a_local_run(self):
        local = self._run(tuples="nominal", no_write=True)
        parallel = self._run(
            backend=klt_request.LOCAL_PARALLEL,
            tuples="nominal",
            max_workers=6,
            no_write=True,
            run_point=mock.Mock(side_effect=AssertionError("expected klt execution")),
            submitter=FakeFleet(),
        )
        self.assertEqual(local["status"], "pass", local.get("reason"))
        self.assertEqual(parallel["status"], "pass", parallel.get("reason"))
        self.assertEqual(parallel["tuples"], local["tuples"])
        self.assertEqual(parallel["checks"], local["checks"])

    def test_a_sampler_that_never_captures_fails_the_record(self):
        def never_captures(tb, pdk, point, workdir, **kwargs):
            result = fake_run_point()(tb, pdk, point, workdir, **kwargs)
            if kind_of(tb) == "sweep" and tb.params["old"] == 0:
                path = Path(workdir) / "wave.txt"
                rows = [line.split() for line in path.read_text().splitlines()]
                for row in rows:
                    row[7] = "0.000000000e+00"  # the slave node stays at the old bit
                path.write_text("\n".join(" ".join(r) for r in rows) + "\n")
            return result

        report = self._run(run_point=never_captures)
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["exit"], bench_mod.EXIT_FAIL)
        failed = [c["name"] for c in report["checks"] if not c["pass"]]
        self.assertEqual(failed, ["window_bracketed_up"] * 3)
        text = self._record_text(report)
        self.assertIn("**FAIL** `window_bracketed_up`", text)
        self.assertIn(
            "- **Window `up`**: not resolved inside its sweep's limits (-60 ps to 60 ps, clear of "
            "the ring's other edges): no capture of the new value",
            text,
        )
        self.assertNotIn("`T_0` / (2 `A_s`) = ", text)  # no union window, so no sizing comparison
        bundle = self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"]
        # No fine pass runs for a tuple whose window is not bracketed.
        self.assertEqual(len(list((bundle / "units").glob("tt-f-*.spice"))), 0)

    def test_a_stuck_output_fails_even_when_the_slave_node_captures(self):
        def output_stuck_low(tb, pdk, point, workdir, **kwargs):
            result = fake_run_point()(tb, pdk, point, workdir, **kwargs)
            if kind_of(tb) == "sweep":
                path = Path(workdir) / bench_mod.WAVE_FILE
                rows = [line.split() for line in path.read_text().splitlines()]
                for row in rows:
                    row[9] = "0.000000000e+00"  # loaded Q
                path.write_text("\n".join(" ".join(row) for row in rows) + "\n")
            return result

        report = self._run(tuples="nominal", no_write=True, run_point=output_stuck_low)
        self.assertEqual(report["exit"], bench_mod.EXIT_FAIL)
        up = report["tuples"][0]["directions"]["up"]
        self.assertIn("no capture of the new value verified at Q", up["error"])
        self.assertTrue(any(p["captured_bit"] == 1 and not p["q_valid"] for p in up["points"]))

    def test_worker_drift_in_an_earlier_phase_is_refused_or_recorded(self):
        for allow in (False, True):
            with self.subTest(allow=allow):
                fleet = FakeFleet(pdk_versions=("0.2.0", "0.3.0", "0.3.0"))
                report = self._run(
                    tuples="nominal", backend=None, submitter=fleet, allow_toolchain_drift=allow
                )
                if allow:
                    self.assertEqual(report["status"], "characterized", report.get("reason"))
                    self.assertFalse(report["toolchain"]["conforms"])
                    self.assertIn("Fleet worker (ring) pdk: pinned 0.3.0, found 0.2.0",
                                  self._record_text(report))
                else:
                    self.assertEqual(report["exit"], bench_mod.EXIT_DRIFT)
                    self.assertIn("fleet worker toolchain drift: ring:", report["reason"])
                    self.assertIn("0.2.0", report["reason"])
                    self.assertTrue(
                        (self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"]
                         / "INCOMPLETE").is_file()
                    )

    def test_local_parallel_engine_drift_in_an_earlier_phase_is_refused_or_recorded(self):
        for allow in (False, True):
            with self.subTest(allow=allow):
                report = self._run(
                    backend=klt_request.LOCAL_PARALLEL,
                    tuples="nominal",
                    submitter=FakeFleet(engine_versions=("45", "47", "47")),
                    allow_toolchain_drift=allow,
                )
                experiment = self.sim / bench_mod.EXPERIMENT
                bundle = experiment / "corners" / report["record_id"]
                if allow:
                    self.assertEqual(report["status"], "characterized", report.get("reason"))
                    self.assertEqual(report["exit"], bench_mod.EXIT_OK)
                    self.assertFalse(report["toolchain"]["conforms"])
                    drift, = report["toolchain"]["worker"]["drift"]
                    self.assertEqual(
                        (drift["phase"], drift["tool"], drift["found"]), ("ring", "ngspice", "45")
                    )
                    text = self._record_text(report)
                    self.assertIn("Toolchain pins: **DRIFTED**", text)
                    self.assertIn("klt local-parallel (ring) ngspice: pinned >= 46, found 45", text)
                    evidence = json.loads(
                        (bundle / "evidence" / f"{bench_mod.EXPERIMENT}.json").read_text()
                    )
                    self.assertEqual(evidence["toolchain"], report["toolchain"])
                else:
                    self.assertEqual(report["exit"], bench_mod.EXIT_DRIFT)
                    self.assertIn("klt local-parallel toolchain drift: ring: ngspice", report["reason"])
                    self.assertIn("found 45", report["reason"])
                    self.assertIn(report["reason"], (bundle / "INCOMPLETE").read_text())
                    self.assertFalse(
                        (experiment / "records" / f"{report['record_id']}.md").exists()
                    )

    def test_a_dropped_waveform_fails_the_bench_without_a_record(self):
        fleet = FakeFleet(drop=("wave.txt",))
        report = self._run(backend=None, run_point=fake_run_point(), submitter=fleet)
        self.assertEqual(report["status"], "fail")
        self.assertIn("is not ok", report["reason"])
        self.assertIn("missing output(s): wave.txt", report["reason"])
        self.assertFalse((self.sim / bench_mod.EXPERIMENT / "records").exists())
        bundle = self.sim / bench_mod.EXPERIMENT / "corners"
        self.assertTrue(any((b / "INCOMPLETE").is_file() for b in bundle.iterdir()))

    def test_an_absent_waveform_or_unit_fails_the_bench_without_a_record(self):
        for lost, fleet, reason in (
            (
                "listed as delivered but absent on disk",
                FakeFleet(vanish=(bench_mod.WAVE_FILE,)),
                "is not ok: missing output(s): wave.txt",
            ),
            (
                "unit absent from the report",
                FakeFleet(omit=("tt-bare_25c_1.20v",)),
                "tt-bare_25c_1.20v is not ok: klt sim report has no unit for "
                "tt-bare_25c_1.20v; missing output(s): wave.txt",
            ),
        ):
            with self.subTest(lost):
                report = self._run(
                    backend=None, tuples="nominal", run_point=fake_run_point(), submitter=fleet
                )
                self.assertEqual(report["status"], "fail")
                self.assertIn(reason, report["reason"])
                self.assertFalse((self.sim / bench_mod.EXPERIMENT / "records").exists())
                bundle = self.sim / bench_mod.EXPERIMENT / "corners"
                self.assertTrue(any((b / "INCOMPLETE").is_file() for b in bundle.iterdir()))

    def test_missing_pdk_skips_a_disposable_run_and_fails_a_recorded_one(self):
        skipped = self._run(which=lambda name: None, no_write=True)
        self.assertIn("not found on PATH", skipped["skipped"])
        self.assertEqual(skipped["exit"], bench_mod.EXIT_OK)
        recorded = self._run(which=lambda name: None)
        self.assertEqual(recorded["exit"], bench_mod.EXIT_FAIL)
        self.assertIn("not found on PATH", recorded["skipped"])

    def test_unknown_tuple_is_a_usage_error(self):
        with self.assertRaises(bench_mod.BenchError):
            self._run(no_write=True, tuples="nowhere")

    def test_one_tuple_at_a_time(self):
        report = self._run(no_write=True, tuples="slow_hot_low")
        self.assertEqual(report["status"], "pass", report.get("reason"))
        self.assertEqual([r["tuple"] for r in report["tuples"]], ["slow_hot_low"])

    def test_multi_deck_phases_go_to_the_fleet_as_one_request_each(self):
        fleet = FakeFleet()
        report = self._run(
            backend=None,
            run_point=AssertionError("a multi-deck phase must not run locally"),
            submitter=fleet,
        )
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        # One request for the ring decks, one for the probe decks, then per tuple one for
        # the coarse pass (load deck included) and one for the fine pass.
        self.assertEqual([len(c["decks"]) for c in fleet.calls], [15, 6, 29, 36, 29, 36, 29, 36])
        ids = [d["id"] for c in fleet.calls for d in c["decks"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(
            [d["id"] for d in fleet.calls[0]["decks"]][:5],
            [
                "tt-bare_25c_1.20v",
                "tt-ref-up_25c_1.20v",
                "tt-ref-down_25c_1.20v",
                "tt-static0_25c_1.20v",
                "tt-static1_25c_1.20v",
            ],
        )
        self.assertTrue(all(d["outputs"] == ["wave.txt"] for c in fleet.calls for d in c["decks"]))
        self.assertTrue(
            all(
                c["options"] == {"timeout_s": bench_mod.DEFAULT_TIMEOUT_S,
                                 "ngspice_init": ["set num_threads=1"]}
                for c in fleet.calls
            )
        )
        self.assertTrue(
            all(
                c["batch"] == {"capacity_wait_s": klt_request.DEFAULT_CAPACITY_WAIT_S}
                for c in fleet.calls
            )
        )
        self.assertTrue(all("pdk" in c["models"] for c in fleet.calls))
        text = self._record_text(report)
        self.assertIn("batch job job-abc", text)
        bundle = self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"]
        self.assertTrue((bundle / "units" / "coarse-nominal-klt-request.json").is_file())
        self.assertTrue((bundle / "units" / "fine-nominal-klt-report.json").is_file())
        self.assertIn("klt sim job job-abc", text)
        units = bundle / "units"
        self.assertEqual(len(list(units.glob("*-klt-request.json"))), 8)
        for request in units.glob("*-klt-request.json"):
            for deck in json.loads(request.read_text())["decks"]:
                source = (units / deck["deck"]).read_text()
                includes = [line.split('"')[1] for line in source.splitlines()
                            if line.startswith('.include "frozen/')]
                self.assertEqual(len(includes), 1)
                fragment = units / includes[0]
                self.assertEqual(
                    fragment.read_bytes(),
                    (self.sim / bench_mod.EXPERIMENT / "testbench" / fragment.name).read_bytes(),
                )


# ---------------------------------------------------------------------------
# the command line
# ---------------------------------------------------------------------------


class CliTests(unittest.TestCase):
    def test_local_parallel_arguments_reach_the_bench(self):
        with (
            mock.patch.object(bench_mod, "run_bench", return_value={"exit": 0}) as run,
            mock.patch("builtins.print"),
        ):
            self.assertEqual(
                bench_mod.main(["--backend", "local-parallel", "--max-workers", "6", "--json"]), 0
            )
        self.assertEqual(run.call_args.kwargs["backend"], klt_request.LOCAL_PARALLEL)
        self.assertEqual(run.call_args.kwargs["max_workers"], 6)

    def test_the_ring_argument_reaches_the_bench(self):
        with (
            mock.patch.object(bench_mod, "run_bench", return_value={"exit": 0}) as run,
            mock.patch("builtins.print"),
        ):
            code = bench_mod.main(["--ring", "../design/starved-ring/candidates/l050-3s.sp", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(
            run.call_args.kwargs["ring"], "../design/starved-ring/candidates/l050-3s.sp"
        )

    def test_usage_errors_and_json(self):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as tmp:
            nowhere = str(Path(tmp) / "nowhere")
            buffer, errors = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(errors):
                code = bench_mod.main(["--sim-dir", nowhere])
            self.assertEqual(code, bench_mod.EXIT_USAGE)
            self.assertIn("error:", errors.getvalue())
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = bench_mod.main(["--sim-dir", nowhere, "--json"])
            self.assertEqual(code, bench_mod.EXIT_USAGE)
            self.assertIn("No such file", json.loads(buffer.getvalue())["reason"])


if __name__ == "__main__":
    unittest.main()

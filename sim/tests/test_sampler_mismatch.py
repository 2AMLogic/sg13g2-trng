#!/usr/bin/env python3
"""Hermetic tests for the sampler-aperture bench's mismatch mode (issue #68).

``harness.sampler_mismatch`` (the bracketing search, the draw-set digests,
the campaign and its record) is exercised on synthetic waveforms with a
window that moves with the seed, a fake PDK, an injected simulator that
answers seeded decks with a seed acknowledgement and an expanded listing,
and an injected fleet: no ngspice, no ``klt``, no PDK install, no network.

The synthetic sampler, its waveforms and the fake fleet are the fixtures
``_sampler_fixtures.py`` shares with the nominal suite.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SIM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SIM_DIR))
sys.path.append(str(Path(__file__).resolve().parent))

import _fake_pdk  # noqa: E402
import _sampler_fixtures as fx  # noqa: E402

import harness.runner as runner  # noqa: E402
import harness.sampler_aperture as bench_mod  # noqa: E402
from harness.jitter_energy import BenchError  # noqa: E402
import harness.sampler_mismatch as mm  # noqa: E402
from harness import klt_request, report as report_mod  # noqa: E402

PS = fx.PS
BENCH_PATH = SIM_DIR / bench_mod.EXPERIMENT / "testbench" / bench_mod.BENCH_FILENAME
#: The synthetic control record: the synthetic sampler's true windows as the
#: nominal bench measures them (test_sampler_aperture).
CONTROL_WINDOWS = {"up": (-41 * PS, -15 * PS), "down": (40 * PS, 56 * PS)}
#: The synthetic sampler's true bounds (half a picosecond off the grid).
TRUE_BOUNDS = {"up": (fx.B_UP, fx.H_UP), "down": (fx.B_DOWN, fx.H_DOWN)}
BASE_SEED = 68000


def sampler_devices():
    """The sampler's device instances and flavours, in netlist order."""
    out = []
    for line in (SIM_DIR.parent / "design" / "sampler" / "sampler.sp").read_text().splitlines():
        if line.startswith("X"):
            words = line.split()
            model = next(w for w in words if w.startswith("sg13_lv_"))
            out.append((words[0].lower(), model.split("_")[2]))
    return out


def ring_devices():
    out = []
    for cell in range(1, 6):
        for name, flavour in (("xmn", "nmos"), ("xmsn", "nmos"), ("xmp", "pmos"), ("xmsp", "pmos")):
            out.append((f"x{cell}", name, flavour))
    return out


def shift(seed: int) -> tuple[float, float]:
    """How a seed moves the synthetic sampler's true window: the setup
    bound by the first value, the hold bound by the second."""
    return ((seed % 5) - 2) * 6 * PS, ((seed * 3) % 4 - 1) * 5 * PS


def true_bounds(seed, s_mm: int, direction: str):
    b, h = TRUE_BOUNDS[direction]
    if seed is None or s_mm == 0:
        return (b, h)
    s1, s2 = shift(seed)
    return (b + s1, h + s2)


def true_window(seed, s_mm: int, direction: str):
    """The ``(last clean capture, first clean hold)`` a 1 ps grid gives."""
    b, h = true_bounds(seed, s_mm, direction)
    return (b - 0.5 * PS, h + 0.5 * PS)


def _draw(rng, w, l, sigma_w, sigma_l, dv, fu, on):
    if not on:
        return w, l, 0.0, 1.0
    return (
        w + rng.gauss(0, sigma_w),
        l + rng.gauss(0, sigma_l),
        rng.gauss(0, dv),
        1.0 + rng.gauss(0, fu),
    )


def expanded_listing(seed, s_mm: int, ring_mm: int) -> list[str]:
    """What ``listing e`` prints for a seeded deck: a per-instance ``.model``
    card before every device, the ring's and the sampler's device cards with
    the draws the seed and the two ``mm_ok`` values allow, then ``.end``."""
    rng = random.Random(seed)
    cards = []
    for cell, name, flavour in ring_devices():
        w = {"xmn": 0.15e-6, "xmsn": 0.15e-6, "xmp": 0.30e-6, "xmsp": 0.15e-6}[name]
        l = 0.50e-6 if name in ("xmsn", "xmsp") else 0.15e-6
        w, l, dv, fu = _draw(rng, w, l, 4e-9, 2e-9, 0.0039, 0.005, bool(ring_mm))
        cards.append(
            f"n.xr.{cell}.{name}.nsg13_lv_{flavour} xr.n1 xr.n2 xr.sn 0 "
            f"xr.{cell}.{name}:sg13g2_lv_{flavour}_psp w={w:.15e} l={l:.15e} "
            "nf=1.000000000000000e+00 mult=1.000000000000000e+00 "
            "ngcon=2 delvto="
            f"{dv:.15e} factuo={fu:.15e}   "
        )
    for name, flavour in sampler_devices():
        w, l = (0.15e-6, 0.15e-6) if flavour == "nmos" else (0.30e-6, 0.15e-6)
        w, l, dv, fu = _draw(rng, w, l, 4e-9, 2e-9, 0.0039, 0.0033, bool(s_mm))
        cards.append(
            f"n.xs.{name}.nsg13_lv_{flavour} xs.a xs.b 0 qvdd "
            f"xs.{name}:sg13g2_lv_{flavour}_psp w={w:.15e} l={l:.15e} "
            "nf=1.000000000000000e+00 mult=1.000000000000000e+00 "
            "ngcon=2 delvto="
            f"{dv:.15e} factuo={fu:.15e}   "
        )
    lines = [f"   {i} : .model xr.x{i % 5 + 1}.xmn:sg13g2_lv_nmos_psp psp103va type=+1 level=103.60"
             for i in range(1, 400)]
    number = 700
    for card in cards:
        lines.append(f"   {number + 3} : .model xs.x:sg13g2_lv_nmos_psp psp103va")
        lines.append(f"   {number + 4} : {card}")
        number += 7
    lines.append(f"   {number} : .end")
    return lines


def seeded_log(seed, s_mm, ring_mm, measures, values) -> str:
    text = "synthetic log\n"
    if seed is not None:
        text += f"Seed value for random number generator is set to {seed}\n"
        text += "\n".join(expanded_listing(seed, s_mm, ring_mm)) + "\n"
    return text + fx.measure_lines(measures, values)


def fake_run_point(lost_seed=None, wander=None):
    """A ``run_point`` whose sampler moves its window with the seed.

    ``lost_seed`` names a seed whose probe decks at nominal offset 0 report
    another draw (a digest that differs from the reference's); ``wander``
    maps a seed to an extra shift of its window (to push it off the grid).
    """

    def run_point(
        tb, pdk, point, workdir, timeout_s=None, num_threads=None, extra_subckts=None, seed=None,
        *, freeze_fragment=False,
    ):
        workdir = Path(workdir)
        staged = runner.stage_point(
            tb, pdk, point, workdir, num_threads=num_threads, extra_subckts=extra_subckts,
            seed=seed, freeze_fragment=freeze_fragment,
        )
        kind = fx.kind_of(tb)
        direction = "up" if tb.params.get("old") == 0 else ("down" if "old" in tb.params else "")
        t_data = fx.data_edge(direction) if direction else None
        s_mm, ring_mm = tb.params.get("s_mm", 1), tb.params.get("ring_mm", 1)
        bounds = None
        if kind == "sweep":
            b, h = true_bounds(seed, s_mm, direction)
            extra = wander(seed) if wander and s_mm else 0.0
            bounds = (b + extra, h + extra)
        t, vectors, values = fx.synthetic(
            kind, tb.params, tb.analyses[0], point.vdd, direction, t_data, bounds
        )
        (workdir / "wave.txt").write_text(fx.wave_text(t, vectors))
        report_seed = seed
        if (
            lost_seed is not None
            and seed == lost_seed
            and s_mm
            and kind == "sweep"
            and abs(tb.params["t_clk"] - t_data) < 1e-15
        ):
            report_seed = seed + 1
        staged.log_path.write_text(seeded_log(report_seed, s_mm, ring_mm, tb.measure, values))
        return runner.PointResult(
            point=point,
            status="ok",
            measurements={n: values[n] for n in tb.measure},
            **staged.refs,
            seconds=0.5,
            seed=seed,
            draw_set=tuple(mm_run_set(report_seed, s_mm, ring_mm)) if seed is not None else (),
        )

    return run_point


def mm_run_set(seed, s_mm, ring_mm):
    return tuple(
        card for line in expanded_listing(seed, s_mm, ring_mm)
        if (card := line.split(" : ", 1)[1]).startswith("n.")
    )


class SeededFleet(fx.FakeFleet):
    """Answers like ``klt sim`` for seeded decks: each unit's stdout carries
    the seed acknowledgement and the expanded listing, and each sweep deck's
    window moves with its seed."""

    def __init__(self):
        super().__init__()
        self.seeds = {}

    def __call__(self, request_path, *, backend, outdir, capacity_wait_s, pdk_root=None):
        request_path, outdir = Path(request_path), Path(outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        request = json.loads(request_path.read_text())
        self.calls.append(request)
        self.backends.append(backend)
        self.pdk_roots.append(pdk_root)
        self.outdirs.append(outdir)
        self.capacity_waits.append(capacity_wait_s)
        units = []
        for deck in request["decks"]:
            unit_id = deck["id"]
            unit_dir = outdir / unit_id
            unit_dir.mkdir()
            text = (request_path.parent / deck["deck"]).read_text()
            seed = next((int(m) for m in re.findall(r"^\.options seed=(\d+)", text, re.M)), None)
            kind, params, tran, measures, direction = fx.parse_deck(text)
            t_data = fx.data_edge(direction) if direction else None
            bounds = true_bounds(seed, params["s_mm"], direction) if kind == "sweep" else None
            t, vectors, values = fx.synthetic(
                kind, params, tran, params["vdd_val"], direction, t_data, bounds
            )
            (unit_dir / "stdout.bin").write_text(
                seeded_log(seed, params["s_mm"], params["ring_mm"], measures, values)
            )
            (unit_dir / "stderr.bin").write_text("")
            for name in deck.get("outputs", []):
                (unit_dir / name).write_text(fx.wave_text(t, vectors))
            units.append(
                {
                    "id": unit_id,
                    "deck": deck["deck"],
                    "duration_s": 1.0,
                    "status": "pass",
                    "exit_code": 0,
                    "timed_out": False,
                    "deck_sha256": hashlib.sha256(text.encode()).hexdigest(),
                    "stdout": f"{unit_id}/stdout.bin",
                    "stderr": f"{unit_id}/stderr.bin",
                    "outputs": list(deck.get("outputs", [])),
                    "missing_outputs": [],
                    "diagnostics": [],
                    **fx.file_digests(request_path.parent, unit_dir, deck.get("outputs", [])),
                }
            )
        report = {
            "status": "pass",
            "backend": backend,
            "units": units,
            "environment": {
                "engine_version": "47",
                "klt_version": "0.10.11.dev",
                "remote": {
                    "job_id": "job-mm",
                    "capacity_wait": {"requested_s": capacity_wait_s},
                    "worker_environment": {
                        "pdk": {"variant": "ihp-sg13g2", "install": {"version": "0.3.0"}}
                    },
                },
            },
        }
        (outdir / klt_request.REPORT_FILENAME).write_text(json.dumps(report))
        return report


class SplitFleet(SeededFleet):
    """Answers like ``klt sim`` for a deck list capped by
    ``batch.max_units_per_job``: the decks are cut into balanced slices and
    the report is the merged one, with every shard's job and worker under
    ``environment.remote.shards``.  ``shard_pdks`` gives each shard its own
    worker PDK (default: the pinned release)."""

    def __init__(self, shard_pdks=None):
        super().__init__()
        self.shard_pdks = shard_pdks or {}

    def __call__(self, request_path, *, backend, outdir, capacity_wait_s, pdk_root=None):
        report = super().__call__(
            request_path, backend=backend, outdir=outdir, capacity_wait_s=capacity_wait_s
        )
        request = json.loads(Path(request_path).read_text())
        cap = request["batch"].get("max_units_per_job")
        ids = [d["id"] for d in request["decks"]]
        if cap is None or len(ids) <= cap:
            return report
        count = -(-len(ids) // cap)
        shards = []
        for index in range(count):
            chunk = ids[index * len(ids) // count : (index + 1) * len(ids) // count]
            pdk = self.shard_pdks.get(
                index, {"variant": "ihp-sg13g2", "install": {"version": "0.3.0"}}
            )
            job = f"job-mm-{index}"
            shards.append(
                {
                    "index": index,
                    "job_id": job,
                    "state": "collected",
                    "unit_ids": chunk,
                    "worker_pdk": pdk,
                    "capacity_wait": {"requested_s": capacity_wait_s, "source": "flag"},
                    "remote": {
                        "job_id": job,
                        "instance_type": "m6i.4xlarge",
                        "worker_environment": {"pdk": pdk},
                    },
                }
            )
        report["environment"]["remote"] = {
            "provider": "aws-batch-fleet",
            "split": True,
            "shard_count": count,
            "shards": shards,
        }
        (Path(outdir) / klt_request.REPORT_FILENAME).write_text(json.dumps(report))
        return report


class RefusingFleet(SeededFleet):
    """Answers like ``klt sim`` on a fleet that refuses a launch: every
    request before the ``refuse_at``-th (1-based) is answered, with its job
    named ``job-old-<n>``; that one gets the exit-1 error envelope a full
    fleet leaves after its capacity wait, and no report is written."""

    def __init__(self, refuse_at: int):
        super().__init__()
        self.refuse_at = refuse_at

    def __call__(self, request_path, *, backend, outdir, capacity_wait_s, pdk_root=None):
        if len(self.calls) + 1 == self.refuse_at:
            self.calls.append(json.loads(Path(request_path).read_text()))
            raise klt_request.KltSimError(
                "klt sim exited 1: batch_no_capacity: batch backend failed: shared vCPU "
                "budget exceeded (capacity wait budget of 600s exhausted)",
                code=1,
                stderr='{"error": {"code": "batch_no_capacity"}}',
                envelope={"code": "batch_no_capacity"},
            )
        report = super().__call__(
            request_path, backend=backend, outdir=outdir, capacity_wait_s=capacity_wait_s,
            pdk_root=pdk_root,
        )
        report["environment"]["remote"]["job_id"] = f"job-old-{len(self.calls) - 1}"
        (Path(outdir) / klt_request.REPORT_FILENAME).write_text(json.dumps(report))
        return report


def make_sim(root: Path, *, draws=3, control_draws=2) -> Path:
    """A temporary copy of the experiment configured for the synthetic
    sampler's control windows."""
    sim = root / "sim"
    (sim / bench_mod.EXPERIMENT).mkdir(parents=True)
    shutil.copytree(SIM_DIR / bench_mod.EXPERIMENT / "testbench", sim / bench_mod.EXPERIMENT / "testbench")
    shutil.copytree(SIM_DIR.parent / "design", root / "design")
    bench_path = sim / bench_mod.EXPERIMENT / "testbench" / bench_mod.BENCH_FILENAME
    raw = json.loads(bench_path.read_text())
    raw["sweep"].update(lo_s=-6.0e-11, hi_s=6.0e-11)
    raw["mismatch"].update(
        control_record="synthetic-control",
        control_windows_s={
            name: {d: list(w) for d, w in CONTROL_WINDOWS.items()}
            for name in ("nominal", "slow_hot_low", "fast_cold_high")
        },
        draws=draws,
        control_draws=control_draws,
        base_seed=BASE_SEED,
    )
    bench_path.write_text(json.dumps(raw))
    shutil.copy(SIM_DIR / "pdk.json", sim / "pdk.json")
    shutil.copy(SIM_DIR / "toolchain.json", sim / "toolchain.json")
    return sim


INJECTIONS = dict(
    which=lambda name: f"/fake/bin/{name}",
    osdi_support=lambda: (True, "fake osdi"),
    ngspice_version=lambda: "ngspice-47",
)


# ---------------------------------------------------------------------------
# the search on its own
# ---------------------------------------------------------------------------


def probe(nominal, cls, new_bit, offset=None):
    """A probe of a given class at a nominal offset."""
    off = nominal if offset is None else offset
    if cls == "new":
        return bench_mod.Point(off, new_bit, 300e-12, nominal_offset_s=nominal, q_valid=True)
    if cls == "old":
        return bench_mod.Point(off, 1 - new_bit, 300e-12, nominal_offset_s=nominal, q_valid=True)
    if cls == "slow":
        return bench_mod.Point(off, new_bit, 900e-12, nominal_offset_s=nominal, q_valid=True)
    return bench_mod.Point(off, None, None, nominal_offset_s=nominal)


def true_class(offset, lo, hi, new_bit):
    return "new" if offset < lo else ("old" if offset >= hi else "slow")


class SearchTests(unittest.TestCase):
    def search(self, lo=24.5 * PS, hi=25 * PS):
        return mm.WindowSearch(
            new_bit=1,
            control_lo_s=24.035 * PS,
            control_hi_s=25.04 * PS,
            prior_s=40 * PS,
            coarse_step_s=10 * PS,
            search_step_s=1 * PS,
        ), lo, hi

    def answer(self, search, lo, hi):
        """Probe every offset the search asks for against a monotone truth."""
        rounds = 0
        while True:
            offsets = search.next_offsets()
            if not offsets:
                return rounds
            rounds += 1
            for off in offsets:
                search.add(probe(off, true_class(off, lo, hi, 1), 1))
            self.assertLessEqual(rounds, mm.search_round_cap(10 * PS, 1 * PS))

    def test_a_window_at_the_control_position_converges_in_four_rounds(self):
        search, lo, hi = self.search()
        self.assertAlmostEqual(search.coarse[0], -16 * PS)
        self.assertEqual(len(search.coarse), 10)
        self.assertEqual(self.answer(search, lo, hi), 4)
        r = search.result()
        self.assertTrue(r["resolved"], r["failure"])
        self.assertAlmostEqual(r["last_clean_capture_nominal_s"], 24 * PS)
        self.assertAlmostEqual(r["first_clean_hold_nominal_s"], 25 * PS)
        self.assertAlmostEqual(r["aperture_s"], 1 * PS)
        self.assertEqual(r["n_probes"], 10 + 3)
        self.assertEqual(r["nominal_clk_to_q_s"], 300 * PS)
        self.assertEqual(r["clk_to_q_limit_s"], 600 * PS)
        self.assertEqual([p["clean"] for p in r["probes"] if p["nominal_offset_s"] >= 20 * PS],
                         ["new"] + ["old"] * 8)

    def test_a_moved_and_widened_window_is_found_on_the_grid(self):
        for lo, hi in ((-9.5 * PS, 31.5 * PS), (12.3 * PS, 13.4 * PS), (61.2 * PS, 66.9 * PS)):
            with self.subTest(lo=lo, hi=hi):
                search, _, _ = self.search()
                self.answer(search, lo, hi)
                r = search.result()
                self.assertTrue(r["resolved"], r["failure"])
                self.assertAlmostEqual(r["last_clean_capture_nominal_s"], (math.ceil(lo / PS) - 1) * PS)
                self.assertAlmostEqual(r["first_clean_hold_nominal_s"], math.ceil(hi / PS) * PS)
                self.assertAlmostEqual(r["aperture_s"], (math.ceil(hi / PS) - math.ceil(lo / PS) + 1) * PS)
                self.assertAlmostEqual(r["centre_s"], (math.ceil(lo / PS) - 1 + math.ceil(hi / PS)) / 2 * PS)

    def test_the_nominal_clock_to_q_is_the_fastest_coarse_capture(self):
        search, _, _ = self.search()
        for off in search.coarse:
            cls = true_class(off, 24 * PS, 25 * PS, 1)
            p = probe(off, cls, 1)
            if off == -16 * PS:
                p.clk_to_q_s = 310 * PS  # a slow first probe does not set the limit
            search.add(p)
        self.assertEqual(search.nominal_clk_to_q_s, 300 * PS)

    def test_no_capture_no_hold_and_non_monotone_grids_are_refused(self):
        cases = {
            "no clean capture": lambda i: "old",
            "no clean hold": lambda i: "new",
            "non-monotone: old": lambda i: "new" if i < 3 else ("old" if i == 3 else ("new" if i == 4 else "old")),
            "non-monotone: inside": lambda i: ("new", "slow", "new", "slow", "old")[min(i, 4)],
            "followed by inside": lambda i: "new" if i < 2 else ("slow" if i in (2, 3, 5) else "old"),
            "never settles": lambda i: "unresolved",
            "no clean hold of the old value within the resolution limit": lambda i: "slow",
        }
        for reason, classes in cases.items():
            with self.subTest(reason=reason):
                search, _, _ = self.search()
                for i, off in enumerate(search.coarse):
                    search.add(probe(off, classes(i), 1))
                self.assertTrue(search.done)
                r = search.result()
                self.assertFalse(r["resolved"])
                self.assertIn(reason, r["failure"])
                self.assertEqual(search.next_offsets(), [])
                if reason == "never settles":
                    self.assertEqual(len(r["unresolved_offsets_s"]), 10)

    def test_an_unresolved_probe_inside_the_window_is_counted_not_dropped(self):
        search, _, _ = self.search()
        rounds = 0
        while not search.done:
            offsets = search.next_offsets()
            for off in offsets:
                cls = true_class(off, 24 * PS, 25 * PS, 1)
                search.add(probe(off, "unresolved" if off == 24.4 * PS else cls, 1))
            rounds += 1
        # a 1 ps grid never probes 24.4 ps, so this search resolves cleanly
        self.assertTrue(search.resolved)

    def test_a_failed_deck_ends_the_search_with_the_reason(self):
        search, _, _ = self.search()
        search.fail("a probe deck failed: x is not ok")
        self.assertTrue(search.done)
        self.assertIn("probe deck failed", search.result()["failure"])

    def test_the_coarse_round_judges_once_every_probe_is_in(self):
        search, _, _ = self.search()
        search.add(probe(search.coarse[0], "new", 1))
        self.assertEqual(search.status, "coarse")
        self.assertEqual(search.limit_s, None)

    def followed(self, lo, hi, limit_ps, wander=None):
        """A search with limits ``+/- limit`` answered against a monotone
        truth at ``[lo, hi)`` (optionally overridden per offset by
        ``wander``); every round asserted within the round cap."""
        search = mm.WindowSearch(
            new_bit=1, control_lo_s=24.035 * PS, control_hi_s=25.04 * PS, prior_s=40 * PS,
            coarse_step_s=10 * PS, search_step_s=1 * PS,
            limit_lo_s=-limit_ps * PS, limit_hi_s=limit_ps * PS,
        )
        rounds = 0
        while True:
            offsets = search.next_offsets()
            if not offsets:
                return search, rounds
            rounds += 1
            for off in offsets:
                cls = true_class(off, lo, hi, 1) if wander is None else wander(off)
                search.add(probe(off, cls, 1))
            self.assertLessEqual(rounds, mm.search_round_cap(10 * PS, 1 * PS, search.max_widen_rounds()))
            self.assertTrue(min(search.probes) >= -limit_ps * PS - 1e-15, sorted(search.probes)[:1])
            self.assertTrue(max(search.probes) <= limit_ps * PS + 1e-15, sorted(search.probes)[-1:])

    def test_a_window_below_the_grid_is_followed_downward(self):
        search, rounds = self.followed(-44.5 * PS, -42.5 * PS, 250)
        r = search.result()
        self.assertTrue(r["resolved"], r["failure"])
        self.assertEqual((r["widening_rounds"], r["at_limit"]), (1, False))
        self.assertEqual(r["widened_s"], [[-56 * PS, -46 * PS, -36 * PS, -26 * PS]])
        self.assertAlmostEqual(r["last_clean_capture_nominal_s"], -45 * PS)
        self.assertAlmostEqual(r["first_clean_hold_nominal_s"], -42 * PS)
        self.assertAlmostEqual(r["aperture_s"], 3 * PS)
        self.assertEqual(r["grid_lo_s"], -56 * PS)
        self.assertEqual((r["limit_lo_s"], r["limit_hi_s"]), (-250 * PS, 250 * PS))
        self.assertEqual(rounds, 6)

    def test_a_window_above_the_grid_is_followed_upward_in_two_rounds(self):
        search, rounds = self.followed(108.4 * PS, 123.6 * PS, 250)
        r = search.result()
        self.assertTrue(r["resolved"], r["failure"])
        self.assertEqual(r["widening_rounds"], 2)
        self.assertEqual(r["widened_s"][0], [84 * PS, 94 * PS, 104 * PS, 114 * PS])
        self.assertEqual(len(r["widened_s"][1]), 8)
        self.assertAlmostEqual(r["last_clean_capture_nominal_s"], 108 * PS)
        self.assertAlmostEqual(r["first_clean_hold_nominal_s"], 124 * PS)
        self.assertEqual(r["grid_hi_s"], 194 * PS)

    def test_a_window_beyond_the_limit_ends_at_the_limit_counted(self):
        for lo, hi, edge, sign in (
            (-400 * PS, -390 * PS, "setup", -1),
            (300 * PS, 310 * PS, "hold", 1),
        ):
            with self.subTest(edge=edge):
                search, rounds = self.followed(lo, hi, 250)
                r = search.result()
                self.assertFalse(r["resolved"])
                self.assertTrue(r["at_limit"])
                self.assertEqual(r["status"], "at_limit")
                self.assertEqual(r["unbracketed_edge"], edge)
                self.assertIn(f"{edge} unbracketed at the last admissible probe", r["failure"])
                self.assertEqual(search.next_offsets(), [])
                self.assertEqual(r["grid_lo_s"] if sign < 0 else r["grid_hi_s"], sign * 250 * PS)
                self.assertEqual(r["widening_rounds"], 3)
                self.assertEqual(rounds, 4)

    def test_limits_clip_the_initial_round_and_include_the_fine_grid_endpoints(self):
        beyond, _ = self.followed(62 * PS, 66 * PS, 50)
        self.assertTrue(beyond.at_limit)
        self.assertEqual(max(beyond.coarse), 50 * PS)
        for lo, hi, expected in ((246.5, 248.5, (246, 249)), (-248.5, -246.5, (-249, -246))):
            with self.subTest(lo=lo):
                search, _ = self.followed(lo * PS, hi * PS, 250.3)
                self.assertTrue(search.resolved, search.failure)
                result = search.result()
                self.assertEqual(result["last_clean_capture_nominal_s"], expected[0] * PS)
                self.assertEqual(result["first_clean_hold_nominal_s"], expected[1] * PS)

    def test_nonmonotone_probes_fail_with_a_plateau_missing(self):
        for plateau, holes in (("new", {94, 104}), ("old", {-36, -46})):
            with self.subTest(plateau=plateau):
                search, _ = self.followed(
                    0, 0, 250, wander=lambda off: "unresolved" if round(off / PS) in holes else plateau
                )
                self.assertIn("non-monotone", search.failure)
                self.assertFalse(search.at_limit)

    def test_slow_holds_are_classified_once_a_new_capture_sets_the_time_limit(self):
        search = mm.WindowSearch(
            new_bit=1, control_lo_s=24 * PS, control_hi_s=25 * PS, prior_s=40 * PS,
            coarse_step_s=10 * PS, search_step_s=PS, limit_lo_s=-250 * PS, limit_hi_s=250 * PS,
        )
        # On the initial grid, slow holds alternate with unsettled probes
        # inside the window. The clean new plateau is farther to the left.
        while not search.done:
            for off in search.next_offsets():
                if off < -40.5 * PS:
                    point = probe(off, "new", 1)
                elif off >= 25.5 * PS:
                    point = probe(off, "old", 1)
                elif round(off / PS) % 3:
                    point = probe(off, "old", 1)
                    point.clk_to_q_s = 900 * PS
                else:
                    point = probe(off, "unresolved", 1)
                search.add(point)
        self.assertTrue(search.resolved, search.failure)
        result = search.result()
        self.assertEqual(result["last_clean_capture_nominal_s"], -41 * PS)
        self.assertEqual(result["first_clean_hold_nominal_s"], 26 * PS)

    def test_window_straddling_a_limit_has_no_measured_centre(self):
        search, _ = self.followed(230.5 * PS, 255.5 * PS, 250)
        self.assertTrue(search.at_limit)
        result = search.result()
        self.assertEqual(result["unbracketed_edge"], "hold")
        self.assertEqual(result["probes"][-1]["clean"], "inside")
        self.assertNotIn("centre_measured_s", result)

    def test_the_reach_doubles_each_round_and_stops_on_the_limit_lattice(self):
        search, _ = self.followed(-1000 * PS, -999 * PS, 213)
        r = search.result()
        self.assertTrue(r["at_limit"])
        # 4, 8 then 16 coarse steps a round: -16 -> -56 -> -136 -> -296, the
        # last clipped to the fine-grid endpoint -213
        self.assertEqual([len(x) for x in r["widened_s"]], [4, 8, 8])
        self.assertEqual(r["widened_s"][-1][0], -213 * PS)
        self.assertEqual(r["grid_lo_s"], -213 * PS)

    def test_without_limits_the_grid_never_widens(self):
        search, _, _ = self.search()
        self.answer(search, -44.5 * PS, -42.5 * PS)
        self.assertFalse(search.resolved)
        self.assertEqual(search.status, "not bracketed")
        self.assertIn("the setup edge lies below the grid", search.result()["failure"])
        self.assertEqual(search.result()["widening_rounds"], 0)
        self.assertEqual(search.max_widen_rounds(), 0)

    def test_the_limit_never_lets_the_search_near_the_neighbouring_edge(self):
        """A spurious plateau near the neighbouring ring edge (beyond the
        limit) is never probed, so it cannot pass for the window."""
        def truth(off):
            if off <= -245 * PS:
                return "old"  # the next falling edge, 250 ps below the data edge
            return true_class(off, 24.5 * PS, 25 * PS, 1)

        search, _ = self.followed(24.5 * PS, 25 * PS, 250, wander=truth)
        r = search.result()
        self.assertTrue(r["resolved"], r["failure"])
        self.assertEqual(r["widening_rounds"], 0)
        self.assertAlmostEqual(r["aperture_s"], 1 * PS)

    def test_reference_reach_respects_both_opposite_crossings_and_the_export(self):
        data = 4000 * PS
        for left, right in ((951.37, 1044.66), (1044.66, 951.37)):
            neighbours = [data - left * PS, data + right * PS]
            # Shorter than the 998 ps average half-period of the slow-hot control.
            reach = mm.search_limit_s(data, neighbours, 287.84 * PS, 700 * PS)
            self.assertAlmostEqual(reach / PS, 663.53)
            self.assertEqual(mm.search_limit_s(data, neighbours, 100 * PS, 683 * PS), 683 * PS)
        with self.assertRaisesRegex(bench_mod.ApertureError, "each side"):
            mm.search_limit_s(data, [data - 950 * PS], 100 * PS, 683 * PS)
        with self.assertRaisesRegex(bench_mod.ApertureError, "clearance"):
            mm.search_limit_s(data, neighbours, 1200 * PS, 683 * PS)

    def test_the_limits_come_together(self):
        with self.assertRaises(ValueError):
            mm.WindowSearch(
                new_bit=1, control_lo_s=24.035 * PS, control_hi_s=25.04 * PS, prior_s=40 * PS,
                coarse_step_s=10 * PS, search_step_s=1 * PS, limit_lo_s=-250 * PS,
            )

    def test_the_round_cap_accounts_for_the_widening_rounds(self):
        self.assertEqual(mm.search_round_cap(10 * PS, 1 * PS), 6)
        self.assertEqual(mm.search_round_cap(10 * PS, 1 * PS, 3), 9)
        self.assertEqual(mm.search_round_cap(10 * PS, 1 * PS, -2), 6)


class FitTests(unittest.TestCase):
    def test_the_quantiles_match_the_tables(self):
        for df, ref in ((1, 12.706), (2, 4.303), (5, 2.571), (10, 2.228), (19, 2.093), (199, 1.972)):
            self.assertAlmostEqual(mm.t_quantile(0.975, df), ref, places=2, msg=df)
        for df, p, ref in ((1, 0.975, 5.024), (10, 0.975, 20.483), (19, 0.975, 32.852), (100, 0.975, 129.561),
                           (1, 0.025, 0.000982), (10, 0.025, 3.247), (19, 0.025, 8.907), (100, 0.025, 74.222),
                           (199, 0.5, 198.334)):
            self.assertAlmostEqual(mm.chi2_quantile(p, df), ref, places=3, msg=(df, p))
        with self.assertRaises(ValueError):
            mm.t_quantile(0.4, 3)
        with self.assertRaises(ValueError):
            mm.chi2_quantile(1.0, 3)

    def test_a_normal_sample_is_fitted_with_intervals_that_cover_the_truth(self):
        rng = random.Random(104)
        covered = {"mean": 0, "sigma": 0, "flagged": 0}
        for _ in range(40):
            f = mm.normal_fit([rng.gauss(24.0, 12.0) for _ in range(200)])
            self.assertEqual(f["n"], 200)
            covered["flagged"] += f["normality_rejected_at_5pct"]
            covered["mean"] += f["mean_ci"][0] <= 24.0 <= f["mean_ci"][1]
            covered["sigma"] += f["sigma_ci"][0] <= 12.0 <= f["sigma_ci"][1]
            self.assertLess(f["sigma_ci"][0], f["sigma"])
            self.assertGreater(f["sigma_ci"][1], f["sigma"])
            self.assertLess(abs(f["mean_ci"][1] - f["mean_ci"][0]), 4.0)  # 2 t s / sqrt(n) ~ 3.4 ps
        self.assertGreaterEqual(covered["mean"], 36)
        self.assertGreaterEqual(covered["sigma"], 36)
        self.assertLessEqual(covered["flagged"], 3)  # a 5 % test on 40 normal samples
        rng = random.Random(7)
        f = mm.normal_fit([rng.gauss(0, 1) for _ in range(20)])
        self.assertGreater(f["sigma"], 0.0)  # not the degenerate branch
        self.assertAlmostEqual(f["mean_ci"][1] - f["mean"], mm.t_quantile(0.975, 19) * f["sigma"] / math.sqrt(20))

    def test_normality_rejection_does_not_determine_tail_direction(self):
        rng = random.Random(11)
        heavy = mm.normal_fit([rng.gauss(0, 1) for _ in range(199)] + [25.0])
        light = mm.normal_fit([-1.0, 1.0] * 100)
        self.assertGreaterEqual(heavy["beyond"][3], 1)
        self.assertGreater(heavy["kurtosis"], 10)
        self.assertEqual(light["beyond"][2], 0)
        self.assertLess(light["kurtosis"], -2)
        for f in (heavy, light):
            self.assertTrue(f["normality_rejected_at_5pct"])
            self.assertIn("rejects normality", mm._tail_line(f))
            self.assertNotIn("heavier", mm._tail_line(f))

    def test_fitted_extreme_uses_an_explicit_known_parameter_reference(self):
        f = mm.normal_fit([95 * PS, 105 * PS])
        self.assertAlmostEqual(f["largest_z"], 1 / math.sqrt(2))
        self.assertAlmostEqual(f["p_largest_known_parameters"], 1 - math.erf(0.5)**2)
        self.assertIsNone(f["normality_rejected_at_5pct"])
        self.assertIn("independent standard normals with known parameters", mm._tail_line(f))
        self.assertTrue(mm.normal_fit([5 * PS] * 4)["degenerate"])
        self.assertEqual(mm.normal_fit([5 * PS]), {"n": 1})

    def test_tuple_limit_range_rendering(self):
        self.assertEqual(mm._limit_range({"min": 150 * PS, "max": 150.2 * PS}), "150 ps")
        self.assertEqual(mm._limit_range({"min": 140 * PS, "max": 160 * PS}), "140 ps to 160 ps (over draws)")


class DrawSetTests(unittest.TestCase):
    def test_the_digest_covers_the_sampler_cards_only(self):
        cards = mm_run_set(7, 1, 0)
        self.assertEqual(len(cards), 48)
        self.assertEqual(len(mm.sampler_cards(cards)), 28)
        self.assertEqual(len(mm.ring_cards(cards)), 20)
        self.assertEqual(mm.draw_digest(cards), runner.draw_set_sha256(mm.sampler_cards(cards)))
        self.assertNotEqual(mm.draw_digest(mm_run_set(7, 1, 0)), mm.draw_digest(mm_run_set(8, 1, 0)))
        self.assertEqual(mm.draw_digest(mm_run_set(7, 0, 0)), mm.draw_digest(mm_run_set(9, 0, 0)))

    def test_the_ring_is_checked_for_nominal_cards(self):
        self.assertTrue(mm.ring_at_nominal(mm_run_set(7, 1, 0)))
        self.assertFalse(mm.ring_at_nominal(mm_run_set(7, 1, 1)))
        self.assertIsNone(mm.ring_at_nominal(mm.sampler_cards(mm_run_set(7, 1, 0))))

    def test_the_retained_log_drops_only_the_model_cards(self):
        text = seeded_log(68001, 1, 0, {"t_end_s"}, {"t_end_s": 1e-8})
        trimmed = mm.trim_seed_log(text)
        self.assertIn("Seed value for random number generator is set to 68001", trimmed)
        self.assertEqual(len(runner.expanded_devices(trimmed)), 48)
        self.assertNotIn(" : .model ", trimmed)
        self.assertIn("m_t_end_s = 1.0000000000e-08", trimmed)
        self.assertIn(".model cards of the expanded listing dropped", trimmed)
        self.assertEqual(mm.trim_seed_log("a\nb\n"), "a\nb\n")

    def test_spread_and_cap(self):
        self.assertEqual(mm.spread([]), {"n": 0})
        self.assertEqual(mm.spread([1.0, 3.0]), {"n": 2, "min": 1.0, "median": 2.0, "mean": 2.0, "max": 3.0, "span": 2.0})
        self.assertEqual(mm.search_round_cap(10 * PS, 1 * PS), 6)
        self.assertEqual(mm.search_round_cap(8 * PS, 1 * PS), 5)
        self.assertEqual(mm.within_step(1.0 * PS, 1.9 * PS, 1 * PS), True)
        self.assertEqual(mm.within_step(1.0 * PS, 2.1 * PS, 1 * PS), False)

    def test_coarse_grid_reaches_the_prior_beyond_both_control_boundaries(self):
        grid = bench_mod.coarse_search_offsets(24.035 * PS, 25.04 * PS, 40 * PS, 10 * PS, 1 * PS)
        self.assertEqual(grid[0], -16 * PS)
        self.assertEqual(grid[-1], 74 * PS)
        self.assertTrue(all(abs(b - a - 10 * PS) < 1e-20 for a, b in zip(grid, grid[1:])))
        self.assertEqual(grid[4], 24 * PS)
        grid = bench_mod.coarse_search_offsets(3.025 * PS, 5.026 * PS, 40 * PS, 10 * PS, 1 * PS)
        self.assertEqual(grid[0], -37 * PS)
        self.assertEqual(grid[-1], 53 * PS)
        grid = bench_mod.coarse_search_offsets(24 * PS, 36 * PS, 40 * PS, 5 * PS, 1 * PS)
        self.assertEqual((grid[0], grid[-1], len(grid)), (-16 * PS, 79 * PS, 20))


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------


class ConfigTests(unittest.TestCase):
    def test_the_committed_bench_carries_the_mismatch_section(self):
        cfg = bench_mod.load_bench(BENCH_PATH).mismatch
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg.control_record, "20261220-030837-0cbe769")
        self.assertEqual(cfg.draws, 200)
        self.assertEqual(cfg.control_draws, 8)
        self.assertEqual(cfg.repeat_draws, 2)
        self.assertEqual(cfg.base_seed, 68000)
        self.assertEqual(cfg.search_step_s, 1 * PS)
        self.assertEqual(cfg.coarse_step_s, 10 * PS)
        self.assertEqual(cfg.prior_s, 40 * PS)
        for (name, d), (lo, hi) in cfg.control_windows_s.items():
            self.assertLess(lo, hi)
            self.assertLess(hi - lo, 3 * PS, (name, d))  # the record's 1-2 ps windows
        self.assertAlmostEqual(cfg.control_windows_s[("nominal", "up")][0] / PS, 24.035, places=2)

    def copy(self, mutate):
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

    def test_bad_sections_are_refused(self):
        m = lambda r: r["mismatch"]  # noqa: E731
        cases = {
            "unknown key": lambda r: m(r).update(extra=1),
            "missing key": lambda r: m(r).pop("prior_s"),
            "more control draws than draws": lambda r: m(r).update(control_draws=300),
            "more repeats than draws": lambda r: m(r).update(repeat_draws=300),
            "negative repeats": lambda r: m(r).update(repeat_draws=-1),
            "no draws": lambda r: m(r).update(draws=0),
            "blank record": lambda r: m(r).update(control_record=" "),
            "window missing": lambda r: m(r)["control_windows_s"].pop("nominal"),
            "direction missing": lambda r: m(r)["control_windows_s"]["nominal"].pop("down"),
            "window not a pair": lambda r: m(r)["control_windows_s"]["nominal"].update(up=[1e-11]),
            "window reversed": lambda r: m(r)["control_windows_s"]["nominal"].update(up=[2.5e-11, 2.4e-11]),
            "step below a picosecond": lambda r: m(r).update(search_step_s=0.5e-12),
            "coarse step off the grid": lambda r: m(r).update(coarse_step_s=3e-12),
            "prior off the coarse grid": lambda r: m(r).update(prior_s=15e-12),
            "prior shorter than a step": lambda r: m(r).update(prior_s=5e-12, coarse_step_s=10e-12),
            "seed out of range": lambda r: m(r).update(base_seed=2**31 - 1),
            "fractional seed": lambda r: m(r).update(base_seed=1.5),
        }
        for label, mutate in cases.items():
            with self.subTest(label):
                with self.assertRaises(bench_mod.BenchError):
                    bench_mod.load_bench(self.copy(mutate))

    def test_a_bench_without_the_section_still_loads(self):
        path = self.copy(lambda r: r.pop("mismatch"))
        self.assertIsNone(bench_mod.load_bench(path).mismatch)


# ---------------------------------------------------------------------------
# the whole campaign on synthetic waveforms
# ---------------------------------------------------------------------------


class CampaignTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sim = make_sim(self.root, draws=3, control_draws=2)
        self.variant = _fake_pdk.write_fake_pdk(self.root)
        self.env = _fake_pdk.env(self.variant)
        self.env.__enter__()
        self.seeds = [BASE_SEED + k for k in (1, 2, 3)]

    def tearDown(self):
        self.env.__exit__()
        self.tmp.cleanup()

    def _run(self, backend="local", **kwargs):
        injections = dict(INJECTIONS, run_point=fake_run_point())
        injections.update(kwargs)
        return bench_mod.run_bench(
            self.sim, self.root / "scratch", backend=backend, mismatch=True, **injections
        )

    def _text(self, report):
        path = self.sim / bench_mod.EXPERIMENT / "records" / f"{report['record_id']}.md"
        self.assertTrue(path.is_file())
        return path.read_text()

    def test_each_draws_window_is_found_and_the_controls_hold(self):
        report = self._run(no_write=True, tuples="nominal")
        self.assertEqual(report["status"], "pass", report.get("reason"))
        self.assertEqual(report["mode"], "mismatch")
        self.assertEqual(report["campaign"]["draws_per_tuple"], 3)
        self.assertEqual(report["campaign"]["seeds"], self.seeds)
        self.assertEqual(report["campaign"]["control_seeds"], self.seeds[:2])
        self.assertEqual([c["name"] for c in report["checks"] if not c["pass"]], [])
        self.assertEqual(len(report["tuples"]), 1)
        for r in report["tuples"]:
            with self.subTest(r["tuple"]):
                self.assertEqual(r["mismatch_section"], f"mos_{r['corner']}_mismatch")
                for d in ("up", "down"):
                    ctl = r["control"]["windows"][d]
                    self.assertTrue(ctl["resolved"], ctl["failure"])
                    self.assertAlmostEqual(ctl["last_clean_capture_nominal_s"], CONTROL_WINDOWS[d][0])
                    self.assertAlmostEqual(ctl["first_clean_hold_nominal_s"], CONTROL_WINDOWS[d][1])
                    self.assertAlmostEqual(
                        (ctl["last_clean_capture_offset_s"] + ctl["first_clean_hold_offset_s"]) / 2,
                        sum(CONTROL_WINDOWS[d]) / 2, delta=1e-15,
                    )
                for d in ("up", "down"):
                    s = r["summary"]["per_direction"][d]
                    self.assertEqual((s["n_resolved"], s["n_unresolved"]), (3, 0))
                    widths = {draw["seed"]: draw[d]["aperture_s"] for draw in r["draws"]}
                    self.assertEqual(min(widths.values()), s["width"]["min"])
                    self.assertEqual(max(widths.values()), s["width"]["max"])
                    self.assertEqual(s["worst"]["seed"], max(widths, key=widths.get))
                for draw in r["draws"]:
                    for d in ("up", "down"):
                        w = draw[d]
                        self.assertTrue(w["resolved"], w["failure"])
                        self.assertAlmostEqual(w["last_clean_capture_nominal_s"], true_window(draw["seed"], 1, d)[0])
                        self.assertAlmostEqual(w["first_clean_hold_nominal_s"], true_window(draw["seed"], 1, d)[1])
                    self.assertEqual(draw["digest"], mm.draw_digest(mm_run_set(draw["seed"], 1, 0)))
                    self.assertAlmostEqual(draw["t0_loaded_s"], fx.T_LOADED, places=18)
                # the negative control: the same seeds, no draw, no spread
                neg = r["negative_control"]
                self.assertEqual(neg["seeds"], self.seeds[:2])
                self.assertEqual(len(neg["digests"]), 1)
                self.assertEqual(neg["digests"][0], mm.draw_digest(mm_run_set(self.seeds[0], 0, 0)))
                for w in neg["windows"]:
                    self.assertAlmostEqual(w["last_clean_capture_nominal_s"], true_window(w["seed"], 0, w["direction"])[0])
                    self.assertAlmostEqual(w["first_clean_hold_nominal_s"], true_window(w["seed"], 0, w["direction"])[1])
                # the recorded repeat: the first two seeds drawn twice give the
                # same draw set and the same windows as their draws
                reps = r["repeats"]
                self.assertEqual([x["seed"] for x in reps], self.seeds[:2])
                for x in reps:
                    self.assertTrue(x["reproduced"], x)
                    self.assertTrue(x["same_digest"])
                    draw = next(d for d in r["draws"] if d["seed"] == x["seed"])
                    self.assertEqual(x["digest"], draw["digest"])
                    self.assertEqual(x["t_data_s"]["repeat"], x["t_data_s"]["draw"])
                    for d in ("up", "down"):
                        self.assertTrue(x["directions"][d]["same_window"], (x["seed"], d))
                        self.assertEqual(x["directions"][d]["draw"], draw[d])
                        self.assertAlmostEqual(
                            x["directions"][d]["repeat"]["last_clean_capture_nominal_s"],
                            true_window(x["seed"], 1, d)[0],
                        )
                        self.assertAlmostEqual(
                            x["directions"][d]["repeat"]["first_clean_hold_nominal_s"],
                            true_window(x["seed"], 1, d)[1],
                        )
        per_tuple = [
            "references_ok", "draw_set_consistent", "ring_without_mismatch",
            "control_matches_record", "negative_control_no_spread", "repeat_reproduces_window",
            "searches_resolved", "worst_window_within_sizing_law",
        ]
        self.assertEqual([c["name"] for c in report["checks"]], [f"{n}_nominal" for n in per_tuple])
        self.assertEqual(report["campaign"]["draws_per_tuple"], 3)
        self.assertEqual(report["campaign"]["repeat_seeds"], self.seeds[:2])

    def test_check_names_are_per_tuple(self):
        report = self._run(no_write=True, tuples="nominal")
        self.assertEqual([c["name"] for c in report["checks"]], [
            "references_ok_nominal",
            "draw_set_consistent_nominal",
            "ring_without_mismatch_nominal",
            "control_matches_record_nominal",
            "negative_control_no_spread_nominal",
            "repeat_reproduces_window_nominal",
            "searches_resolved_nominal",
            "worst_window_within_sizing_law_nominal",
        ])

    def test_the_record_states_what_the_issue_requires(self):
        report = self._run(tuples="nominal")
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        text = self._text(report)
        for needle in (
            "CHARACTERIZATION, not acceptance",
            "does not replace the 1000-draw Monte Carlo",
            "Devices that carry mismatch",
            "the sampler's 28 `sg13_lv` devices",
            "the ring's 20 devices sit in every deck with `mm_ok = 0`",
            "Draws**: 3 per tuple, seed = 68000 + k",
            "Statistical convention",
            ".options seed=<N> seedinfo",
            "draw-set digest is the sha256 of the sampler's 28 device cards",
            "Search**: a bracketing search per draw and data direction on a 1 ps grid",
            "one round at 10 ps from 40 ps below",
            "Resolution rule",
            "2 x that",
            "placed by that draw's own reference deck's data edge",
            "Retention",
            "A search that does not bracket follows the window (issue #104)",
            "Fit and tail check**",
            "Not resolved** (counted, not dropped): none",
            "At the search limit** (counted, not dropped; no window): none",
            "Search limit**: per-draw clearance to the nearer opposite crossing and the export boundary",
            "Followed past the coarse grid**: 0 search(es)",
            "the smallest margin is seed",
            "do not cover them",
            "- **Fit `up`**: position mean",
            "- **Tail `up`** (position): largest |z|",
            "Negative control** (`mm_ok = 0`, seeds 68001, 68002): 1 draw-set digest",
            "Recorded repeat**: the first 2 seeds are drawn a second time, each from a second "
            "reference deck of the same seed and section",
            "Recorded repeat** (the same seed drawn twice): seed 68001 `"
            + mm.draw_digest(mm_run_set(68001, 1, 0))[:16]
            + "`: up [",
            "then [",
            "; seed 68002 `" + mm.draw_digest(mm_run_set(68002, 1, 0))[:16] + "`: up [",
            "`references_ok_nominal`: 8 reference decks read (one control, one per negative-control "
            "seed, one per draw, one per repeat of the first 2 seeds)",
            "PASS `repeat_reproduces_window_nominal`: 2 seed(s) drawn twice give the same window "
            "within 1.0 ps and one draw-set digest",
            "Spread `up`** over 3 resolved draws",
            "the widest union window is seed",
            "at its own loaded `T_0`",
            "mos_tt_mismatch",
            "design/sampler/sampler.sp",
            "design/starved-ring/sro_ring.sp",
            "tt_mismatch (statistical)",
            "Fleet jobs**: no job cap: each round is one `klt sim` job, so no round may "
            "outlive the fleet's whole-job ceiling",
            "reference: local `ngspice -b` on the submitting host; search1: local",
        ):
            self.assertIn(needle, text)
        for seed in self.seeds:
            self.assertIn(f"| {seed} | `{mm.draw_digest(mm_run_set(seed, 1, 0))[:16]}` |", text)
        self.assertNotIn("**FAIL**", text)
        self.assertIn("seed 68001, draw set sha256", text)
        bundle = self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"]
        self.assertFalse((bundle / "INCOMPLETE").exists())
        units = bundle / "units"
        decks = sorted(p.name for p in units.glob("*.spice"))
        # one control, two negative-control, three draw and two repeat
        # references; no probe deck
        self.assertEqual(len(decks), 8)
        self.assertIn("tt-ctl_25c_1.20v.spice", decks)
        self.assertIn("tt_mismatch-d003_25c_1.20v_seed68003.spice", decks)
        self.assertNotIn("tt_mismatch-d004_25c_1.20v_seed68004.spice", decks)
        self.assertIn("tt_mismatch-mm0-n002_25c_1.20v_seed68002.spice", decks)
        self.assertIn("tt_mismatch-r-d001_25c_1.20v_seed68001.spice", decks)
        self.assertNotIn("tt_mismatch-r-d003_25c_1.20v_seed68003.spice", decks)
        self.assertFalse(any("-s" in d and "-s1-" in d for d in decks))
        repeat_deck = (units / "tt_mismatch-r-d001_25c_1.20v_seed68001.spice").read_text()
        draw_deck = (units / "tt_mismatch-d001_25c_1.20v_seed68001.spice").read_text()
        # the repeat runs the draw's deck: same section, same seed; only the two
        # header lines (which carry the deck and corner ids) differ
        self.assertIn(".options seed=68001 seedinfo", repeat_deck)
        self.assertIn("mos_tt_mismatch", repeat_deck)
        self.assertEqual(repeat_deck.splitlines()[2:], draw_deck.splitlines()[2:])
        rp, dp = repeat_deck.splitlines()[:2], draw_deck.splitlines()[:2]
        self.assertEqual([line.replace("mismatch-r-", "mismatch-") for line in rp], dp)
        log = (units / "tt_mismatch-d001_25c_1.20v_seed68001.log").read_text()
        self.assertIn("Seed value for random number generator is set to 68001", log)
        self.assertNotIn(" : .model ", log)
        self.assertEqual(len(runner.expanded_devices(log)), 48)
        self.assertLess((units / "tt_mismatch-d001_25c_1.20v_seed68001.log").stat().st_size, 40_000)
        evidence = json.loads((bundle / "evidence" / mm.EVIDENCE_NAME).read_text())
        self.assertEqual(evidence["mode"], "mismatch")
        self.assertEqual(evidence["campaign"]["probe_decks"], len(evidence["probe_decks"]))
        self.assertTrue(all(p["digest_ok"] for p in evidence["probe_decks"] if p["kind"] != "control"))
        self.assertTrue(all(p["digest_ok"] is None for p in evidence["probe_decks"] if p["kind"] == "control"))
        seeded = [p for p in evidence["probe_decks"] if p["kind"] == "draw"]
        by_seed = {}
        for p in seeded:
            by_seed.setdefault(p["seed"], set()).add(p["digest"])
        self.assertEqual({k: len(v) for k, v in by_seed.items()}, {s: 1 for s in self.seeds})
        # one account of the timing rule: the per-draw one, never the sweep's
        # settled-data control, which this campaign does not run
        self.assertEqual(evidence["resolution_rule"], mm.RESOLUTION_RULE)
        self.assertIn(evidence["resolution_rule"], text)
        self.assertNotIn("criterion", evidence)
        for account in (text, json.dumps(evidence)):
            self.assertNotIn("settled-data", account)
        self.assertEqual(evidence["retention"], mm.retention_note(f"corners/{report['record_id']}/evidence"))
        self.assertIn(f"`corners/{report['record_id']}/evidence/{mm.EVIDENCE_NAME}`", text)
        self.assertEqual(
            [d["phase"] for d in evidence["dispatches"]][:2], ["reference", "search1"]
        )
        self.assertTrue(all(d["phase"].startswith("search") for d in evidence["dispatches"][1:]))

    def test_the_same_seeds_give_the_same_windows(self):
        first = self._run(no_write=True, tuples="nominal")
        second = self._run(no_write=True, tuples="nominal")
        self.assertEqual(first["status"], "pass", first.get("reason"))
        self.assertEqual(first["tuples"], second["tuples"])

    def test_a_draw_outside_the_grid_is_followed_and_one_past_the_limit_is_counted(self):
        """A further 150 ps shift moves seed 68002's rising window to
        [109.5, 139.5] ps, inside its rising-edge search limit. Its falling
        window moves to [190.5, 210.5] ps, past its 151.5 ps limit."""
        far = self.seeds[1]
        report = self._run(
            no_write=True, tuples="nominal",
            run_point=fake_run_point(wander=lambda s: 150 * PS if s == far else 0.0),
        )
        self.assertEqual(report["status"], "pass", report.get("reason"))
        self.assertEqual([c["name"] for c in report["checks"] if not c["pass"]], [])
        r = report["tuples"][0]
        gone = next(d for d in r["draws"] if d["seed"] == far)
        up, down = gone["up"], gone["down"]
        self.assertTrue(up["resolved"], up["failure"])
        self.assertEqual(up["widening_rounds"], 2)
        self.assertEqual(up["last_clean_capture_nominal_s"], 109 * PS)
        self.assertEqual(up["first_clean_hold_nominal_s"], 140 * PS)
        self.assertEqual(up["grid_hi_s"], 149 * PS)
        self.assertEqual([len(x) for x in up["widened_s"]], [4, 8])
        self.assertFalse(down["resolved"])
        self.assertTrue(down["at_limit"])
        self.assertEqual(down["status"], "at_limit")
        self.assertEqual(down["unbracketed_edge"], "hold")
        self.assertAlmostEqual(down["limit_hi_s"], fx.T_LOADED / 2 - fx.RISE, delta=1e-15)
        self.assertAlmostEqual(up["limit_hi_s"], fx.T_LOADED / 2 - fx.FALL, delta=1e-15)
        self.assertEqual(down["grid_hi_s"], 151 * PS)  # last 1 ps step before 151.5 ps
        self.assertIsNone(gone["union"])
        s = r["summary"]
        self.assertEqual((s["per_direction"]["up"]["n_resolved"], s["per_direction"]["up"]["n_at_limit"]), (3, 0))
        self.assertEqual((s["per_direction"]["down"]["n_resolved"], s["per_direction"]["down"]["n_at_limit"]), (2, 1))
        self.assertEqual(s["n_without_window"], 1)
        self.assertEqual([x["seed"] for x in s["without_window"]], [far])
        self.assertEqual(s["smallest_margin"]["seed"], s["worst_union"]["seed"])
        # The unbracketed search contributes neither a position nor a width.
        resolved = [d["down"] for d in r["draws"] if d["down"]["resolved"]]
        self.assertEqual(s["per_direction"]["down"]["position_fit"],
                         mm.normal_fit([w["centre_measured_s"] for w in resolved]))
        self.assertEqual(s["per_direction"]["down"]["width_fit"],
                         mm.normal_fit([w["aperture_s"] for w in resolved]))
        # The synthetic waveform has 50 % duty cycle.
        for d in r["draws"]:
            self.assertAlmostEqual(d["search_limit_s"]["down"], fx.T_LOADED / 2 - fx.RISE, delta=1e-15)
            self.assertAlmostEqual(d["search_limit_s"]["up"], fx.T_LOADED / 2 - fx.FALL, delta=1e-15)
        for d, slew in (("up", fx.FALL), ("down", fx.RISE)):
            for end in ("min", "max"):
                self.assertAlmostEqual(s["per_direction"][d]["search_limit_s"][end], fx.T_LOADED / 2 - slew, delta=1e-15)
        # the repeat of the same seed follows the window to the same ends
        repeat = next(c for c in r["checks"] if c["name"] == "repeat_reproduces_window_nominal")
        self.assertTrue(repeat["pass"], repeat["detail"])
        detail = next(c["detail"] for c in r["checks"] if c["name"] == "searches_resolved_nominal")
        self.assertEqual(detail, "5 of 6 draw searches resolved, 1 reached the stated limit")
        self.assertGreaterEqual(report["campaign"]["round_cap"], mm.search_round_cap(10 * PS, 1 * PS, 4))
        # the record says all of it
        report = self._run(tuples="nominal", run_point=fake_run_point(wander=lambda s: 150 * PS if s == far else 0.0))
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        text = self._text(report)
        pd = report["tuples"][0]["summary"]["per_direction"]
        self.assertIn(
            f"`up` window positions searched within {pd['up']['search_limit_s']['max'] * 1e12:.0f} ps of the data edge, "
            f"`down` window positions searched within {pd['down']['search_limit_s']['max'] * 1e12:.0f} ps", text)
        self.assertIn("**At the search limit** (counted, not dropped; no window): seed 68002 down: no clean hold "
                      "of the old value within the resolution limit at any probed offset: hold unbracketed "
                      "at the last admissible probe (151.0 ps)", text)
        self.assertIn("**Followed past the coarse grid**: 2 search(es): seed 68002 up by 120 ps; seed 68002 down by 51 ps", text)
        self.assertIn("1 draw(s) have no window (68002): the widest window and the smallest margin do not cover them", text)
        self.assertIn("fit describes the resolved subset only", text)
        self.assertNotIn("sigma is at least", text)
        self.assertIn("| 68002 |", text)
        self.assertIn("at limit (hold unbracketed) |", text)
        self.assertIn("**Not resolved** (counted, not dropped): none", text)
        self.assertNotIn("**FAIL**", text)

    def test_a_failed_draw_probe_still_fails_the_record(self):
        real = fake_run_point()

        def bad_draw_probe(tb, pdk, point, workdir, **kwargs):
            result = real(tb, pdk, point, workdir, **kwargs)
            if fx.kind_of(tb) == "sweep" and "mismatch-d" not in point.corner_id and "mismatch-s" in point.corner_id \
                    and "seed68003" in point.corner_id and "up" in point.corner_id:
                result.status = "failed"
                result.message = "injected timeout"
            return result

        report = self._run(tuples="nominal", run_point=bad_draw_probe)
        self.assertEqual(report["status"], "fail", report.get("reason"))
        checks = {c["name"]: c for c in report["checks"]}
        self.assertFalse(checks["searches_resolved_nominal"]["pass"])
        self.assertIn("seed 68003 up not resolved: a probe deck failed", checks["searches_resolved_nominal"]["detail"])
        self.assertIn("injected timeout", checks["searches_resolved_nominal"]["detail"])
        gone = next(d for d in report["tuples"][0]["draws"] if d["seed"] == self.seeds[2])
        self.assertFalse(gone["up"]["at_limit"])
        self.assertEqual(report["tuples"][0]["summary"]["per_direction"]["up"]["n_unresolved"], 1)
        text = self._text(report)
        self.assertIn("**FAIL** `searches_resolved_nominal`", text)
        self.assertIn("**Not resolved** (counted, not dropped): seed 68003 up: a probe deck failed", text)

    def test_a_nonmonotone_draw_fails_the_campaign_even_without_a_hold(self):
        read_sweep = mm.read_sweep
        initial = bench_mod.coarse_search_offsets(*CONTROL_WINDOWS["up"], 40 * PS, 10 * PS, PS)
        holes = {round(initial[-1] / PS) + k for k in (10, 20)}

        def missing_hold(outcome, *args, **kwargs):
            point, energy = read_sweep(outcome, *args, **kwargs)
            if outcome.job.seed == self.seeds[2] and outcome.job.direction == "up":
                cls = "unresolved" if round(point.nominal_offset_s / PS) in holes else "new"
                point = probe(point.nominal_offset_s, cls, 1)
            return point, energy

        with mock.patch.object(mm, "read_sweep", side_effect=missing_hold):
            report = self._run(tuples="nominal")
        self.assertEqual(report["status"], "fail")
        check = next(c for c in report["checks"] if c["name"] == "searches_resolved_nominal")
        self.assertFalse(check["pass"])
        self.assertIn("seed 68003 up not resolved: non-monotone", check["detail"])
        summary = report["tuples"][0]["summary"]["per_direction"]["up"]
        self.assertEqual((summary["n_unresolved"], summary["n_at_limit"]), (1, 0))

    def test_a_single_draw_writes_a_record_without_a_fit_or_tail_test(self):
        report = self._run(tuples="nominal", draws=1)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        text = self._text(report)
        for direction in ("up", "down"):
            fit = report["tuples"][0]["summary"]["per_direction"][direction]
            self.assertEqual(fit["position_fit"], {"n": 1})
            self.assertEqual(fit["width_fit"], {"n": 1})
            self.assertIn(f"**Tail `{direction}`** (position): n/a (fewer than two resolved draws)", text)
        self.assertIn("width: n/a (fewer than two resolved draws)", text)
        self.assertIn("position sigma n/a (fewer than two resolved draws)", bench_mod.format_report(report))

    def test_sizing_check_uses_each_draws_own_period(self):
        read_reference = mm.read_draw_reference

        def variable_period(outcome, bench, tup):
            ref = read_reference(outcome, bench, tup)
            if outcome.job.group.startswith("d"):
                ref["t0_loaded_s"] = (300 if outcome.job.seed == self.seeds[1] else 350) * PS
            return ref

        with mock.patch.object(mm, "read_draw_reference", side_effect=variable_period):
            report = self._run(tuples="nominal")
        self.assertEqual(report["status"], "fail")
        r = report["tuples"][0]
        s = r["summary"]
        self.assertTrue(s["worst_union"]["holds"])
        self.assertFalse(s["smallest_margin"]["holds"])
        self.assertEqual(s["smallest_margin"]["seed"], self.seeds[1])
        self.assertEqual(s["n_below_margin"], 1)
        failures = [c for c in r["checks"] if not c["pass"]]
        self.assertEqual([c["name"] for c in failures], ["worst_window_within_sizing_law_nominal"])
        self.assertIn("1.471 at seed 68002", failures[0]["detail"])
        self.assertIn("1 of 3 draws with a window fall below the margin", self._text(report))

    def test_first_time_searches_are_counted_separately_from_recoveries(self):
        baseline = self._run(tuples="nominal", draws=2)
        report = self._run(tuples="nominal", compare_record=baseline["record_id"])
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        comparison = report["tuples"][0]["comparison"]
        self.assertEqual(comparison["n_same"], 4)
        self.assertEqual(comparison["n_first_time"], 2)
        self.assertEqual(comparison["now_resolved"], [])
        self.assertIn("2 first-time searches absent from the baseline", self._text(report))

    def test_an_earlier_record_is_compared_search_by_search(self):
        first = self._run(tuples="nominal")
        self.assertEqual(first["status"], "characterized", first.get("reason"))
        again = self._run(tuples="nominal", compare_record=first["record_id"])
        self.assertEqual(again["status"], "characterized", again.get("reason"))
        r = again["tuples"][0]
        cmp = r["comparison"]
        self.assertEqual((cmp["n_earlier_resolved"], cmp["n_same"]), (6, 6))
        self.assertEqual((cmp["differing"], cmp["digests_differ"], cmp["now_unresolved"], cmp["now_resolved"]), ([], [], [], []))
        check = next(c for c in r["checks"] if c["name"] == f"reproduces_{first['record_id']}_nominal")
        self.assertTrue(check["pass"], check["detail"])
        self.assertEqual(check["detail"], "6 searches resolved in `" + first["record_id"] + "`: 6 give the same window within 1.0 ps and the same draw-set digest")
        self.assertEqual(again["campaign"]["compared_with"], first["record_id"])
        text = self._text(again)
        self.assertIn(f"- **Compared with**: `{first['record_id']}` for `nominal`.", text)
        self.assertIn("- **Against the earlier record**: 6 searches resolved in the earlier record: "
                      "6 give the same window within 1.0 ps and the same draw-set digest", text)
        # an earlier record with one window moved and one digest changed: both listed, the check fails
        path = self.sim / bench_mod.EXPERIMENT / "corners" / first["record_id"] / "evidence" / mm.EVIDENCE_NAME
        evidence = json.loads(path.read_text())
        draw = evidence["tuples"][0]["draws"][0]
        draw["up"]["last_clean_capture_offset_s"] += 3 * PS
        evidence["tuples"][0]["draws"][1]["digest"] = "0" * 64
        evidence["tuples"][0]["draws"][2]["down"]["resolved"] = False
        path.write_text(json.dumps(evidence))
        third = self._run(no_write=True, tuples="nominal", compare_record=first["record_id"])
        self.assertEqual(third["status"], "fail")
        cmp = third["tuples"][0]["comparison"]
        self.assertEqual(cmp["n_earlier_resolved"], 5)
        self.assertEqual(cmp["n_same"], 2)
        self.assertEqual([x["seed"] for x in cmp["differing"]], [self.seeds[0]])
        self.assertEqual(cmp["digests_differ"], [(self.seeds[1], "up"), (self.seeds[1], "down")])
        self.assertEqual(cmp["now_resolved"], [(self.seeds[2], "down")])
        check = next(c for c in third["tuples"][0]["checks"] if c["name"] == f"reproduces_{first['record_id']}_nominal")
        self.assertFalse(check["pass"])
        for needle in ("1 differ: seed 68001 up", "digests differ: seed 68002 up; seed 68002 down",
                       "1 recovered from the baseline: seed 68003 down"):
            self.assertIn(needle, check["detail"])

    def test_unusable_comparison_stops_before_simulation_or_record_reservation(self):
        experiment = self.sim / bench_mod.EXPERIMENT
        record_id = "20261224-195437-57690b9"
        bundle = experiment / "corners" / record_id
        path = bundle / "evidence" / mm.EVIDENCE_NAME
        path.parent.mkdir(parents=True)
        nominal = {"tuple": "nominal", "draws": []}
        evidence = {"record_id": record_id, "mode": mm.MODE, "tuples": [nominal]}
        up = {"resolved": True, "last_clean_capture_offset_s": 0.0, "first_clean_hold_offset_s": PS}
        draw = {"seed": self.seeds[0], "up": up, "down": None}

        def with_draws(draws):
            return dict(evidence, tuples=[dict(nominal, draws=draws)])

        cases = [
            (None, "not found"),
            ("{", "invalid JSON"),
            (dict(evidence, mode="nominal"), "not a mismatch record"),
            (dict(evidence, tuples=None), "tuples"),
            (dict(evidence, record_id="another-record"), "different record id"),
            (dict(evidence, tuples=[nominal, nominal]), "duplicate tuple"),
            (with_draws(None), "array of draws"),
            (with_draws([draw]), "draw-set digest"),
            (with_draws([dict(draw, up={"resolved": True})]), "window bounds"),
            (evidence, "slow_hot_low"),
        ]
        for contents, reason in cases:
            with self.subTest(reason=reason):
                if contents is not None:
                    path.write_text(contents if isinstance(contents, str) else json.dumps(contents))
                with mock.patch.object(mm.BenchRun, "phase") as phase:
                    with self.assertRaises(BenchError) as raised:
                        self._run(tuples="nominal,slow_hot_low", compare_record=record_id)
                    phase.assert_not_called()
                self.assertIn(record_id, str(raised.exception))
                self.assertIn(reason, str(raised.exception))
                self.assertEqual(list(bundle.parent.iterdir()), [bundle])
                self.assertFalse((experiment / "records").exists())

    def test_no_earlier_resolved_search_fails_reproduction(self):
        record_id = "20261224-195437-57690b9"
        experiment = self.sim / bench_mod.EXPERIMENT
        path = experiment / "corners" / record_id / "evidence" / mm.EVIDENCE_NAME
        path.parent.mkdir(parents=True)
        draws = [
            {"seed": seed, "up": {"resolved": False}, "down": {"resolved": False}, "digest": None}
            for seed in self.seeds
        ]
        path.write_text(json.dumps({
            "record_id": record_id, "mode": mm.MODE, "tuples": [{"tuple": "nominal", "draws": draws}]
        }))
        report = self._run(tuples="nominal", compare_record=record_id)
        self.assertEqual(report["status"], "fail")
        check = next(c for c in report["checks"] if c["name"] == f"reproduces_{record_id}_nominal")
        self.assertFalse(check["pass"])
        self.assertIn("no resolved search", check["detail"])
        text = self._text(report)
        self.assertIn(f"**FAIL** `reproduces_{record_id}_nominal`", text)
        self.assertIn("**Against the earlier record**: no resolved search in the earlier record", text)

    def test_a_probe_with_another_draw_set_fails_the_consistency_check(self):
        report = self._run(no_write=True, tuples="nominal", run_point=fake_run_point(lost_seed=self.seeds[0]))
        failed = [c["name"] for c in report["checks"] if not c["pass"]]
        self.assertEqual(failed, ["draw_set_consistent_nominal"])
        detail = next(c["detail"] for c in report["tuples"][0]["checks"] if c["name"] == "draw_set_consistent_nominal")
        self.assertIn("tt_mismatch-s", detail)

    def test_a_ring_left_to_draw_fails_its_check(self):
        real = fake_run_point()
        orig = mm.DRAW_MM
        try:
            mm.DRAW_MM = {"ring_mm": 1, "s_mm": 1}
            report = self._run(no_write=True, tuples="nominal", run_point=real)
        finally:
            mm.DRAW_MM = orig
        failed = [c["name"] for c in report["checks"] if not c["pass"]]
        self.assertEqual(failed, ["ring_without_mismatch_nominal"])

    def test_a_failed_reference_leaves_its_searches_unplaced(self):
        real = fake_run_point()
        broken = self.seeds[1]

        def one_bad_reference(tb, pdk, point, workdir, **kwargs):
            result = real(tb, pdk, point, workdir, **kwargs)
            if fx.kind_of(tb) == "ref" and f"seed{broken}" in point.corner_id and "mm0" not in point.corner_id:
                # the deck's own mean supply current no longer agrees with its waveform
                result.measurements["i_tracking_a"] = -1.0e-3
            return result

        report = self._run(no_write=True, tuples="nominal", run_point=one_bad_reference)
        failed = [c["name"] for c in report["checks"] if not c["pass"]]
        self.assertIn("references_ok_nominal", failed)
        self.assertIn("searches_resolved_nominal", failed)
        gone = next(d for d in report["tuples"][0]["draws"] if d["seed"] == broken)
        self.assertIn("reference deck could not be read", gone["up"]["failure"])

    def _assert_control_lost(self, report, reason):
        """An unresolved control fails its checks and is stated in the record;
        the draws, which do not depend on it, are all kept."""
        self.assertEqual(report["status"], "fail", report.get("reason"))
        checks = {c["name"]: c for c in report["checks"]}
        for name in ("control_matches_record_nominal", "negative_control_no_spread_nominal"):
            self.assertFalse(checks[name]["pass"], name)
            self.assertIn(reason, checks[name]["detail"])
        self.assertIn("control did not resolve", checks["negative_control_no_spread_nominal"]["detail"])
        self.assertTrue(checks["searches_resolved_nominal"]["pass"])
        self.assertIn(reason, self._text(report))

    def test_an_unreadable_control_reference_fails_the_checks_not_the_run(self):
        real = fake_run_point()

        def bad_control_reference(tb, pdk, point, workdir, **kwargs):
            result = real(tb, pdk, point, workdir, **kwargs)
            if fx.kind_of(tb) == "ref" and "seed" not in point.corner_id:
                result.measurements["i_tracking_a"] = -1.0e-3
            return result

        report = self._run(tuples="nominal", run_point=bad_control_reference)
        self._assert_control_lost(report, "reference deck could not be read")
        self.assertIn("**Control reference** (mismatch off): not read", self._text(report))

    def test_a_failed_control_probe_fails_the_checks_not_the_run(self):
        real = fake_run_point()

        def bad_control_probe(tb, pdk, point, workdir, **kwargs):
            result = real(tb, pdk, point, workdir, **kwargs)
            if fx.kind_of(tb) == "sweep" and "seed" not in point.corner_id:
                result.status = "failed"
                result.message = "injected timeout"
            return result

        report = self._run(tuples="nominal", run_point=bad_control_probe)
        self._assert_control_lost(report, "injected timeout")

    def test_a_repeat_that_does_not_reproduce_its_draw_fails_its_check(self):
        real = fake_run_point()

        def bad_repeat_probe(tb, pdk, point, workdir, **kwargs):
            result = real(tb, pdk, point, workdir, **kwargs)
            if fx.kind_of(tb) == "sweep" and "mismatch-r-s" in point.corner_id and "seed68002" in point.corner_id:
                result.status = "failed"
                result.message = "injected timeout"
            return result

        report = self._run(tuples="nominal", run_point=bad_repeat_probe)
        self.assertEqual(report["status"], "fail", report.get("reason"))
        checks = {c["name"]: c for c in report["checks"]}
        self.assertFalse(checks["repeat_reproduces_window_nominal"]["pass"])
        self.assertIn("a repeat differs from its draw", checks["repeat_reproduces_window_nominal"]["detail"])
        self.assertIn("seed 68002", checks["repeat_reproduces_window_nominal"]["detail"])
        self.assertNotIn("seed 68001", checks["repeat_reproduces_window_nominal"]["detail"])
        # the draw itself is untouched, the draw-set check still holds, and the
        # failed repeat probe is listed, not dropped
        self.assertTrue(checks["searches_resolved_nominal"]["pass"])
        self.assertTrue(checks["draw_set_consistent_nominal"]["pass"])
        text = self._text(report)
        self.assertIn("**FAIL** `repeat_reproduces_window_nominal`", text)
        self.assertIn("then not resolved: a probe deck failed", text)
        self.assertIn("(differs)", text)

    def test_decks_carry_the_seed_the_section_and_the_mm_switches(self):
        report = self._run(no_write=True, tuples="nominal")
        self.assertEqual(report["status"], "pass", report.get("reason"))
        hook = bench_mod.design_hook([p.read_text() for p in bench_mod.load_bench(BENCH_PATH).design_netlists])
        pdk = bench_mod.sg13g2.find_sg13g2_pdk(self.sim)
        bench = bench_mod.load_bench(self.sim / bench_mod.EXPERIMENT / "testbench" / bench_mod.BENCH_FILENAME)
        tup = bench.tuples[0]
        jobs = mm.reference_jobs(bench, tup, self.seeds + [68004], self.seeds[:2])
        self.assertEqual([j.group for j in jobs][:4], ["control", "n68001", "n68002", "d68001"])
        self.assertEqual([j.retain for j in jobs], [True] * 7)
        draw = jobs[3]
        self.assertEqual((draw.group, draw.seed), ("d68001", 68001))
        deck = runner.compose_deck(draw.tb, pdk, draw.point, extra_subckts=hook, seed=draw.seed)
        self.assertIn("mos_tt_mismatch", deck)
        self.assertIn(".options seed=68001 seedinfo", deck)
        self.assertIn("listing e", deck)
        self.assertIn(".param ring_mm=0", deck)
        self.assertIn(".param s_mm=1", deck)
        fragment = bench.fragments["ring"].read_text()
        self.assertIn("Xr out vdd sro_ring mm_ok={ring_mm}", fragment)
        self.assertIn("Xs out clk q qvdd sampler mm_ok={s_mm}", fragment)
        self.assertIn("mm_ok={mm_ok}", deck)
        self.assertIn("XCN3 c1 c0 0 0 sg13_lv_nmos w=0.30u l=0.15u ng=1 m=1 mm_ok={mm_ok}", deck)
        control = runner.compose_deck(jobs[0].tb, pdk, jobs[0].point, extra_subckts=hook)
        self.assertIn("mos_tt\n", control)
        self.assertNotIn("seed=", control)
        self.assertIn(".param ring_mm=1", control)
        negative = runner.compose_deck(jobs[1].tb, pdk, jobs[1].point, extra_subckts=hook, seed=68001)
        self.assertIn(".param s_mm=0", negative)
        seeds = self.seeds + [68004]
        streams = mm.streams_for(bench.mismatch, tup, {g: {} for g in ("control", "n68001")}, seeds, self.seeds[:2])
        probe_jobs = bench_mod.sweep_jobs(bench, tup, "up", 4.67e-9, [24 * PS], "s1", corner=streams[0].corner, seed=None, mm=bench_mod.NOMINAL_MM, retain=False)
        draw_jobs = bench_mod.sweep_jobs(bench, tup, "up", 4.67e-9, [24 * PS], "s1", corner=streams[-1].corner, seed=68004, mm=mm.DRAW_MM, retain=False)
        self.assertEqual(probe_jobs[0].point.corner_id, "tt-s1-up-p0024_25c_1.20v")
        self.assertEqual(draw_jobs[0].point.corner_id, "tt_mismatch-s1-up-p0024_25c_1.20v_seed68004")
        self.assertEqual((draw_jobs[0].retain, draw_jobs[0].seed), (False, 68004))

    def test_rounds_go_to_the_fleet_as_one_request_each(self):
        report = self._run(
            backend=None, tuples="nominal", run_point=mock.Mock(side_effect=AssertionError("fleet")),
            submitter=SeededFleet(),
        )
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual(
            [d["phase"] for d in report["_dispatches"]][:2], ["reference", "search1"]
        )
        requests = sorted(
            (self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"] / "units").glob("*-klt-request.json")
        )
        counts = {p.name: len(json.loads(p.read_text())["decks"]) for p in requests}
        self.assertEqual(counts["reference-klt-request.json"], 8)
        # every stream (2 control, 4 negative-control, 6 draw, 4 repeat) probes
        # its whole coarse grid in round 1 (12 offsets for `up`, 11 for `down`),
        # then at most two midpoints per stream per halving round.
        self.assertEqual(counts["search1-klt-request.json"], 8 * (12 + 11))
        streams = 16
        self.assertTrue(all(0 < counts[f"search{k}-klt-request.json"] <= 2 * streams
                            for k in range(2, len(counts))))
        self.assertLessEqual(len(counts), 1 + mm.search_round_cap(10 * PS, 1 * PS))
        ids = [d["id"] for name in counts for d in json.loads((requests[[p.name for p in requests].index(name)]).read_text())["decks"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all("_seed6800" in i for i in ids if "mismatch-s" in i and "-mm0-" not in i))

    def test_a_job_cap_splits_each_fleet_round_and_the_record_names_every_shard(self):
        fleet = SplitFleet()
        report = self._run(
            backend=None,
            tuples="nominal",
            run_point=mock.Mock(side_effect=AssertionError("fleet")),
            submitter=fleet,
            max_units_per_job=4,
            max_concurrent_jobs=3,
        )
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        units = self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"] / "units"
        requests = {p.name: json.loads(p.read_text()) for p in units.glob("*-klt-request.json")}
        self.assertTrue(
            all(
                r["batch"] == {"capacity_wait_s": 600, "max_units_per_job": 4, "max_concurrent_jobs": 3}
                for r in requests.values()
            )
        )
        # every round is split (the reference round's 8 decks into 2 shards,
        # the coarse round's 184 into 46) and no single job is claimed
        dispatches = {d["phase"]: d for d in report["_dispatches"]}
        self.assertEqual(dispatches["reference"]["shard_count"], 2)
        self.assertEqual(dispatches["reference"]["job_ids"], ["job-mm-0", "job-mm-1"])
        self.assertIsNone(dispatches["reference"]["job_id"])
        self.assertEqual(
            len(requests["search1-klt-request.json"]["decks"]),
            8 * (12 + 11),
        )
        self.assertEqual(dispatches["search1"]["shard_count"], 46)
        self.assertEqual(report["campaign"]["max_units_per_job"], 4)
        self.assertEqual(report["campaign"]["max_concurrent_jobs"], 3)
        text = self._text(report)
        self.assertIn(
            "each round's deck list is split by `klt sim` into balanced batch jobs of at "
            "most 4 decks (a round that fits is one job), so no job needs to outlive the "
            "fleet's whole-job ceiling; at most 3 shards in flight at once",
            text,
        )
        self.assertIn(
            "reference: batch jobs job-mm-0, job-mm-1 (2 shards); search1: batch jobs "
            + ", ".join(f"job-mm-{i}" for i in range(46))
            + " (46 shards)",
            text,
        )
        # the header's environment names every shard's job and worker, and
        # every shard's PDK is held to the pin
        self.assertIn("Backend: batch (klt sim jobs job-mm-0, job-mm-1 (2 shards)", text)
        self.assertIn("- Fleet worker PDK (shard 1): ihp-sg13g2 (release 0.3.0; stamp not reported)", text)
        self.assertIn("- Fleet worker PDK (shard 2): ihp-sg13g2 (release 0.3.0; stamp not reported)", text)
        self.assertNotIn("- Fleet worker PDK: ", text)
        self.assertIn("Toolchain pins on submitting host: **satisfied**", text)
        self.assertNotIn("**FAIL**", text)

    def test_a_shard_on_another_pdk_is_a_drift_of_its_phase(self):
        fleet = SplitFleet(shard_pdks={1: {"variant": "ihp-sg13g2", "install": {"version": "0.2.0"}}})
        common = dict(
            backend=None,
            tuples="nominal",
            run_point=mock.Mock(side_effect=AssertionError("fleet")),
            submitter=fleet,
            max_units_per_job=4,
        )
        report = self._run(**common)
        self.assertEqual(report["exit"], bench_mod.EXIT_DRIFT, report.get("reason"))
        self.assertIn(
            "fleet worker toolchain drift: reference: pdk: different PDK revision",
            report["reason"],
        )
        self.assertIn("(pinned 0.3.0, found 0.2.0)", report["reason"])
        bundle = self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"]
        self.assertIn(report["reason"], (bundle / "INCOMPLETE").read_text())
        self.assertFalse((self.sim / bench_mod.EXPERIMENT / "records").exists())
        allowed = self._run(allow_toolchain_drift=True, **common)
        self.assertEqual(allowed["status"], "characterized", allowed.get("reason"))
        text = self._text(allowed)
        self.assertIn("**DRIFTED** (submitting host and fleet worker)", text)
        # every split phase names the drifted shard's PDK once; the round
        # small enough to stay one job, the pinned shard and the engine are
        # not reported as drifts
        split = [d["phase"] for d in allowed["_dispatches"] if d.get("shard_count")]
        self.assertTrue(split)
        for phase in split:
            self.assertIn(f"Fleet worker ({phase}) pdk: pinned 0.3.0, found 0.2.0", text)
        self.assertEqual(text.count("Fleet worker ("), len(split))
        self.assertNotIn("ngspice: pinned", text.split("## Environment")[1])

    def test_a_concurrency_cap_needs_a_job_cap_and_both_must_be_positive(self):
        report = self._run(no_write=True, tuples="nominal", max_concurrent_jobs=2)
        self.assertEqual(report["exit"], bench_mod.EXIT_USAGE)
        self.assertIn("--max-concurrent-jobs needs --max-units-per-job", report["reason"])
        for name, key in (
            ("max-units-per-job", "max_units_per_job"),
            ("max-concurrent-jobs", "max_concurrent_jobs"),
        ):
            for bad in (0, -1, True, 2.5):
                with self.subTest(key=key, bad=bad):
                    kwargs = {"max_units_per_job": 4, key: bad}
                    report = self._run(no_write=True, tuples="nominal", **kwargs)
                    self.assertEqual(report["exit"], bench_mod.EXIT_USAGE)
                    self.assertIn(f"--{name} must be a positive integer", report["reason"])
        self.assertFalse((self.sim / bench_mod.EXPERIMENT / "corners").exists())


class ResumeTests(unittest.TestCase):
    """``--resume``: a campaign the fleet refused part-way is finished from
    the reports its finished rounds left in the scratch workspace."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sim = make_sim(self.root, draws=3, control_draws=2)
        self.variant = _fake_pdk.write_fake_pdk(self.root)
        self.env = _fake_pdk.env(self.variant)
        self.env.__enter__()

    def tearDown(self):
        self.env.__exit__()
        self.tmp.cleanup()

    def _fleet_run(self, fleet, **kwargs):
        # the fake toolchain: the submitting host needs no ngspice (CI has none)
        return bench_mod.run_bench(
            self.sim, self.root / "scratch", backend=None, mismatch=True,
            **dict(INJECTIONS, run_point=mock.Mock(side_effect=AssertionError("fleet")),
                   submitter=fleet, **kwargs),
        )

    def test_a_fleet_campaign_carries_the_worker_limit_and_capacity_wait(self):
        fleet = SeededFleet()
        report = self._fleet_run(fleet, tuples="nominal", max_workers=2, capacity_wait_s=2700)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertGreater(len(fleet.calls), 1)
        for request in fleet.calls:
            self.assertEqual(request["options"]["max_workers"], 2)
            self.assertEqual(request["batch"]["capacity_wait_s"], 2700)
        self.assertEqual(fleet.capacity_waits, [2700] * len(fleet.calls))

    @staticmethod
    def _deck_counts(fleet):
        return [len(c["decks"]) for c in fleet.calls]

    def _text(self, report):
        path = self.sim / bench_mod.EXPERIMENT / "records" / f"{report['record_id']}.md"
        self.assertTrue(path.is_file())
        return path.read_text()

    def _refused(self, refuse_at=3):
        first = self._fleet_run(RefusingFleet(refuse_at=refuse_at), tuples="nominal")
        self.assertIn("batch_no_capacity", first["reason"])
        return first

    def test_a_refused_round_is_resumed_from_the_finished_rounds_reports(self):
        settings = {"tuples": "nominal", "max_workers": 2, "capacity_wait_s": 2700}
        refused = RefusingFleet(refuse_at=3)
        first = self._fleet_run(refused, **settings)
        self.assertIn("batch_no_capacity", first["reason"])
        experiment = self.sim / bench_mod.EXPERIMENT
        self.assertFalse((experiment / "records").exists())
        marker = (experiment / "corners" / first["record_id"] / "INCOMPLETE").read_text()
        self.assertIn("batch_no_capacity", marker)
        workspace = Path(first["scratch_workspace"])
        # the two finished rounds left their reports; the refused one, only
        # the request that was submitted
        self.assertEqual(
            sorted(p.parent.parent.parent.name for p in workspace.glob("*/klt/klt/klt-report.json")),
            ["reference", "search1"],
        )
        self.assertTrue((workspace / "search2" / "klt" / klt_request.REQUEST_FILENAME).is_file())
        self.assertFalse((workspace / "search2" / "klt" / klt_request.ARTIFACTS_DIRNAME / klt_request.REPORT_FILENAME).exists())

        plain = SeededFleet()
        expected = self._fleet_run(plain, **settings)
        self.assertEqual(expected["status"], "characterized", expected.get("reason"))
        fleet = SeededFleet()
        report = self._fleet_run(fleet, resume=workspace, **settings)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual(report["scratch_workspace"], str(workspace))
        self.assertEqual(report["resumed_from"], str(workspace))
        self.assertEqual(report["campaign"]["resumed_from"], str(workspace))
        self.assertEqual(report["campaign"]["replayed_phases"], ["reference", "search1"])
        # the same campaign as an uninterrupted run, deck for deck
        self.assertEqual(report["tuples"], expected["tuples"])
        self.assertEqual(report["checks"], expected["checks"])
        self.assertEqual(report["campaign"]["probe_decks"], expected["campaign"]["probe_decks"])
        # only the refused round and the ones after it were submitted again
        self.assertEqual(self._deck_counts(fleet), self._deck_counts(plain)[2:])
        self.assertEqual(fleet.calls[0], refused.calls[2])
        self.assertEqual(fleet.capacity_waits, [2700] * len(fleet.calls))
        self.assertEqual({d["capacity_wait_s"] for d in report["_dispatches"]}, {2700})
        dispatches = {d["phase"]: d for d in report["_dispatches"]}
        self.assertEqual([d["phase"] for d in report["_dispatches"]], [d["phase"] for d in expected["_dispatches"]])
        self.assertTrue(dispatches["reference"]["replayed"])
        self.assertEqual(dispatches["reference"]["job_id"], "job-old-0")
        self.assertTrue(dispatches["search1"]["replayed"])
        self.assertEqual(dispatches["search1"]["job_id"], "job-old-1")
        self.assertNotIn("replayed", dispatches["search2"])
        self.assertEqual(dispatches["search2"]["job_id"], "job-mm")
        self.assertTrue(all("replayed" not in d for d in report["_dispatches"][2:]))

        text = self._text(report)
        self.assertIn(
            f"Resumed from the scratch workspace `{workspace}` of an earlier run of this "
            "campaign: its phases reference, search1 were replayed from the `klt` reports "
            "they left there (each deck's sha256 checked against the report; no deck of "
            "them ran again), and every later phase ran in this run.",
            text,
        )
        self.assertIn(
            "reference: batch job job-old-0 (replayed from the earlier run's report); "
            "search1: batch job job-old-1 (replayed from the earlier run's report); "
            "search2: batch job job-mm",
            text,
        )
        self.assertNotIn("**FAIL**", text)
        self.assertNotIn("Resumed", self._text(expected))
        # the finished bundle holds every replayed round's request and report,
        # and the reference decks with their trimmed seed logs
        bundle = experiment / "corners" / report["record_id"]
        self.assertFalse((bundle / "INCOMPLETE").exists())
        self.assertEqual(
            sorted(p.name for p in (bundle / "units").glob("*-klt-report.json")),
            sorted(p.name for p in (experiment / "corners" / expected["record_id"] / "units").glob("*-klt-report.json")),
        )
        retained = json.loads((bundle / "units" / "reference-klt-report.json").read_text())
        self.assertEqual(retained["environment"]["remote"]["job_id"], "job-old-0")
        log = (bundle / "units" / "tt_mismatch-d001_25c_1.20v_seed68001.log").read_text()
        self.assertIn("Seed value for random number generator is set to 68001", log)
        self.assertNotIn(" : .model ", log)
        self.assertEqual(len(runner.expanded_devices(log)), 48)
        evidence = json.loads((bundle / "evidence" / mm.EVIDENCE_NAME).read_text())
        self.assertEqual(evidence["campaign"]["replayed_phases"], ["reference", "search1"])
        self.assertEqual(evidence["campaign"]["resumed_from"], str(workspace))
        self.assertEqual(
            [d["phase"] for d in evidence["dispatches"] if d.get("replayed")],
            ["reference", "search1"],
        )
        self.assertIn(
            f"resumed from: {workspace} (replayed: reference, search1)",
            mm.format_campaign(report).splitlines(),
        )
        self.assertFalse(
            any(line.startswith("resumed from:") for line in mm.format_campaign(expected).splitlines())
        )

    def test_a_campaign_is_resumed_with_a_longer_capacity_wait(self):
        first = self._refused(refuse_at=3)
        fleet = SeededFleet()
        report = self._fleet_run(
            fleet, tuples="nominal", capacity_wait_s=2700,
            resume=Path(first["scratch_workspace"]),
        )
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual(report["campaign"]["replayed_phases"], ["reference", "search1"])
        self.assertEqual(fleet.capacity_waits, [2700] * len(fleet.calls))
        # a replayed round keeps the wait its own submission had
        waits = [d["capacity_wait_s"] for d in report["_dispatches"]]
        self.assertEqual(waits, [600, 600] + [2700] * len(fleet.calls))

    def test_a_refused_reference_round_leaves_nothing_to_replay(self):
        first = self._refused(refuse_at=1)
        workspace = Path(first["scratch_workspace"])
        self.assertEqual(list(workspace.glob("*/klt/*/*report*")), [])
        fleet = SeededFleet()
        report = self._fleet_run(fleet, tuples="nominal", resume=workspace)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual(report["campaign"]["replayed_phases"], [])
        self.assertEqual([d["phase"] for d in report["_dispatches"]][0], "reference")
        self.assertEqual(report["_dispatches"][0]["job_id"], "job-mm")
        self.assertIn("no phase of it was replayed, so every phase ran in this run", self._text(report))

    def test_a_report_that_lacks_a_deck_is_not_replayed(self):
        first = self._refused(refuse_at=3)
        workspace = Path(first["scratch_workspace"])
        path = workspace / "search1" / "klt" / klt_request.ARTIFACTS_DIRNAME / klt_request.REPORT_FILENAME
        report = json.loads(path.read_text())
        report["units"] = report["units"][1:]
        path.write_text(json.dumps(report))
        stale = path.parent / "tt-s1-up-m0081_25c_1.20v" / "stdout.bin"
        stale.parent.mkdir(exist_ok=True)
        stale.write_text("stale")
        fleet = SeededFleet()
        resumed = self._fleet_run(fleet, tuples="nominal", resume=workspace)
        self.assertEqual(resumed["status"], "characterized", resumed.get("reason"))
        self.assertEqual(resumed["campaign"]["replayed_phases"], ["reference"])
        # the refused submission's output tree is not read as this run's
        self.assertNotEqual(stale.read_text(), "stale")
        self.assertEqual(Path(fleet.outdirs[0]).parent.parent.name, "search1")
        self.assertEqual(len(fleet.calls[0]["decks"]), 8 * (12 + 11))

    def test_another_campaigns_workspace_is_refused_not_mixed_in(self):
        first = self._refused()
        fleet = SeededFleet()
        report = self._fleet_run(
            fleet, tuples="nominal", draws=2, resume=Path(first["scratch_workspace"])
        )
        self.assertEqual(fleet.calls, [])
        self.assertIn("KltReplayError", report["reason"])
        self.assertIn("the retained request is not this phase's", report["reason"])
        self.assertIn("resuming would mix another campaign's round into this one", report["reason"])
        self.assertFalse((self.sim / bench_mod.EXPERIMENT / "records").exists())

    def test_a_workspace_of_an_empty_directory_runs_every_round(self):
        empty = self.root / "empty-workspace"
        empty.mkdir()
        plain = SeededFleet()
        self._fleet_run(plain, tuples="nominal")
        fleet = SeededFleet()
        report = self._fleet_run(fleet, tuples="nominal", resume=empty)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual(report["campaign"]["replayed_phases"], [])
        self.assertEqual(self._deck_counts(fleet), self._deck_counts(plain))
        self.assertTrue(all(not d.get("replayed") for d in report["_dispatches"]))
        self.assertIn("no phase of it was replayed", self._text(report))

    def test_resume_needs_the_mismatch_mode_and_an_existing_workspace(self):
        with self.assertRaises(BenchError) as raised:
            bench_mod.run_bench(self.sim, self.root / "scratch", resume=self.root)
        self.assertIn("--resume requires --mismatch", str(raised.exception))
        # refused before a record id is reserved: no bundle is left behind
        with self.assertRaises(BenchError) as raised:
            self._fleet_run(SeededFleet(), tuples="nominal", resume=self.root / "nowhere")
        self.assertIn("--resume:", str(raised.exception))
        self.assertIn("is not a scratch workspace", str(raised.exception))
        self.assertFalse((self.sim / bench_mod.EXPERIMENT / "corners").exists())


class RetainedReportTests(unittest.TestCase):
    """``klt_request.retained_report``: only a report with an entry for
    every deck of the phase is replayed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.request = self.root / "klt" / klt_request.REQUEST_FILENAME
        self.request.parent.mkdir()
        self.report = self.root / "klt" / klt_request.ARTIFACTS_DIRNAME / klt_request.REPORT_FILENAME
        self.report.parent.mkdir()
        self.request.write_text("{}")
        self.report.write_text(json.dumps({"status": "pass", "units": [{"id": "a"}, {"id": "b"}]}))

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_complete_report_is_returned(self):
        self.assertEqual(klt_request.retained_report(self.request, ["b", "a"])["status"], "pass")

    def test_a_report_lacking_a_deck_a_request_or_parse_is_none(self):
        self.assertIsNone(klt_request.retained_report(self.request, ["a", "c"]))
        self.report.write_text("{not json")
        self.assertIsNone(klt_request.retained_report(self.request, ["a"]))
        self.report.unlink()
        self.assertIsNone(klt_request.retained_report(self.request, ["a"]))
        self.request.unlink()
        self.report.write_text(json.dumps({"units": [{"id": "a"}]}))
        self.assertIsNone(klt_request.retained_report(self.request, ["a"]))
        self.report.write_text(json.dumps({"status": "pass"}))
        self.request.write_text("{}")
        self.assertIsNone(klt_request.retained_report(self.request, ["a"]))


class CliTests(unittest.TestCase):
    def test_mismatch_arguments_reach_the_bench(self):
        with (
            mock.patch.object(bench_mod, "run_bench", return_value={"exit": 0}) as run,
            mock.patch("builtins.print"),
        ):
            self.assertEqual(bench_mod.main(["--mismatch", "--draws", "4", "--json"]), 0)
        self.assertTrue(run.call_args.kwargs["mismatch"])
        self.assertEqual(run.call_args.kwargs["draws"], 4)
        self.assertIsNone(run.call_args.kwargs["max_units_per_job"])
        self.assertIsNone(run.call_args.kwargs["max_concurrent_jobs"])

    def test_the_job_caps_reach_the_bench(self):
        with (
            mock.patch.object(bench_mod, "run_bench", return_value={"exit": 0}) as run,
            mock.patch("builtins.print"),
        ):
            code = bench_mod.main(
                [
                    "--mismatch", "--draws", "20", "--backend", "batch",
                    "--max-units-per-job", "300", "--max-concurrent-jobs", "4", "--json",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.kwargs["max_units_per_job"], 300)
        self.assertEqual(run.call_args.kwargs["max_concurrent_jobs"], 4)
        self.assertIsNone(run.call_args.kwargs["resume"])

    def test_resume_reaches_the_bench_as_a_path(self):
        with (
            mock.patch.object(bench_mod, "run_bench", return_value={"exit": 0}) as run,
            mock.patch("builtins.print"),
        ):
            code = bench_mod.main(
                ["--mismatch", "--draws", "20", "--resume", "/scratch/bench-x", "--json"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.kwargs["resume"], Path("/scratch/bench-x"))

    def test_the_comparison_record_reaches_the_bench(self):
        with (
            mock.patch.object(bench_mod, "run_bench", return_value={"exit": 0}) as run,
            mock.patch("builtins.print"),
        ):
            code = bench_mod.main(["--mismatch", "--compare-record", "20261224-195437-57690b9", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.kwargs["compare_record"], "20261224-195437-57690b9")
        with self.assertRaises(BenchError):
            bench_mod.run_bench(sim_dir=None, workdir=None, compare_record="x")

    def test_the_mismatch_report_is_formatted_for_the_mode(self):
        report = {"experiment": "sampler-aperture", "mode": "mismatch", "status": "pass", "exit": 0,
                  "pdk": {"variant": "ihp-sg13g2", "version": "0.3.0"}, "ngspice": "ngspice-47",
                  "campaign": {"draws_per_tuple": 2, "base_seed": 1, "probe_decks": 9}, "tuples": [], "checks": []}
        self.assertIn("mismatch mode", bench_mod.format_report(report))
        with mock.patch.object(bench_mod, "run_bench", return_value=report):
            with mock.patch("builtins.print") as out:
                self.assertEqual(bench_mod.main(["--mismatch"]), 0)
        self.assertIn("draws per tuple 2", out.call_args.args[0])


if __name__ == "__main__":
    unittest.main()

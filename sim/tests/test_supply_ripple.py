#!/usr/bin/env python3
"""Hermetic tests for the supply-ripple bench (issue #105).

``harness.supply_ripple`` is exercised on synthetic ring waveforms with a
known lock truth, a fake PDK, an injected simulator and an injected fleet:
no ngspice, no ``klt``, no PDK install and no network.  The lock criterion,
the AR(1) fit, the stream model and the health tests are pure and are
checked against closed-form answers first.
"""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_right
from fractions import Fraction
import math
import random
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SIM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SIM_DIR))
sys.path.append(str(Path(__file__).resolve().parent))

import _fake_pdk  # noqa: E402

import harness.supply_ripple as bench_mod  # noqa: E402
import harness.runner as runner  # noqa: E402
from harness import klt_request  # noqa: E402

BENCH_PATH = SIM_DIR / bench_mod.EXPERIMENT / "testbench" / bench_mod.BENCH_FILENAME
T_SYN = 1.011e-9  # the synthetic ring's free period
SIGMA_1 = 1.0e-12  # its white period jitter with the noise on
RAMP = 1.0e-10  # the synthetic output's edge ramp: five 20 ps samples a side
PS = 1e-12


# ---------------------------------------------------------------------------
# the criterion (closed form)
# ---------------------------------------------------------------------------


def _walk(count, sigma, seed):
    rng = random.Random(seed)
    edges, t = [0.08e-9], 0.08e-9
    for _ in range(count - 1):
        t += T_SYN + rng.gauss(0.0, sigma)
        edges.append(t)
    return edges


class CriterionTests(unittest.TestCase):
    def test_locked_and_detuned_sequences(self):
        f = 1.0 / T_SYN
        locked = [0.08e-9 + k * T_SYN for k in range(250)]
        d = bench_mod.phase_deviation(locked, f, 1, 1)
        self.assertLess(d["peak_deviation_deg"], 1e-6)
        self.assertAlmostEqual(d["frequency_error_rel"], 0.0, places=12)
        # 100 ppm detuning: the phase drifts 2 pi x 1e-4 x 249 over the window
        detuned = [0.08e-9 + k * T_SYN * (1 + 1e-4) for k in range(250)]
        d = bench_mod.phase_deviation(detuned, f, 1, 1)
        self.assertAlmostEqual(d["frequency_error_rel"], 1e-4, places=10)
        self.assertAlmostEqual(
            d["peak_deviation_deg"], math.degrees(2 * math.pi * 1e-4 * 249) / 2, delta=2.0
        )
        v = bench_mod.lock_verdict(detuned, f, 1, 1, bound_deg=0.5)
        self.assertEqual(v["verdict"], "free")
        v = bench_mod.lock_verdict(locked, f, 1, 1, bound_deg=0.5)
        self.assertEqual(v["verdict"], "locked")

    def test_sub_harmonic_tone_and_the_intra_beat_pattern(self):
        # A 1:5 tone: five ring periods per tone cycle, each edge of the beat
        # at its own tone phase (a 4 degree pattern the class means remove).
        n, m, fi = 1, 5, (1.0 / T_SYN) / 5
        pattern = [math.radians(4.0) * math.cos(2 * math.pi * j / m) for j in range(m)]
        edges = [
            0.08e-9 + k * T_SYN + pattern[k % m] * T_SYN / (2 * math.pi * n) for k in range(250)
        ]
        d = bench_mod.phase_deviation(edges, fi, n, m)
        self.assertLess(d["peak_deviation_deg"], 1e-6)
        # the class means are relative to the first edge: 4 x (1 - cos(4 pi/5)) deg at most
        self.assertAlmostEqual(max(abs(c) for c in d["class_means_deg"]), 4.0 * (1 - math.cos(4 * math.pi / 5)), places=6)
        # the same edges read as a 1:1 tone wander through the whole circle
        d11 = bench_mod.phase_deviation(edges, fi, 1, 1)
        self.assertGreater(d11["peak_deviation_deg"], 60.0)

    def test_a_random_walk_is_free_and_the_bound_follows_the_jitter(self):
        f = 1.0 / T_SYN
        free = _walk(250, SIGMA_1, 3)
        bound = bench_mod.walk_bound_deg(SIGMA_1, T_SYN, 250, 0.4)
        self.assertAlmostEqual(bound, math.degrees(0.4 * 2 * math.pi * SIGMA_1 * math.sqrt(250) / T_SYN))
        v = bench_mod.lock_verdict(free, f, 1, 1, bound_deg=bound)
        self.assertEqual(v["verdict"], "free")
        # a walk's level is almost a unit root: the fit is made on locked decks only
        self.assertGreater(bench_mod.ar1_fit(v["_residuals_rad"])["a"], 0.9)
        rng, psi, levels = random.Random(5), 0.0, []
        for _ in range(250):
            psi = 0.9 * psi + rng.gauss(0.0, math.radians(0.02))
            levels.append(psi)
        self.assertAlmostEqual(bench_mod.ar1_fit(levels)["a"], 0.9, delta=0.05)

    def test_ratios_band_and_lock_range(self):
        self.assertEqual(bench_mod.parse_ratio("2:1"), (2, 1))
        for bad in ("1:2:3", "0:1", "2:4", "1", "a:b"):
            with self.assertRaises(bench_mod.BenchError, msg=bad):
                bench_mod.parse_ratio(bad)
        self.assertAlmostEqual(bench_mod.tone_frequency(1e9, 1, 5, 0.01), 2.02e8)
        self.assertTrue(bench_mod.in_band(2e8, (1e4, 2e8)))
        grid = [-0.08, -0.03, -0.01, 0.0, 0.01, 0.03, 0.08]
        r = bench_mod.lock_range([-0.01, 0.0, 0.01], grid)
        self.assertEqual((r["lo"], r["hi"], r["open_lo"], r["open_hi"]), (-0.01, 0.01, False, False))
        self.assertEqual(bench_mod.range_text(r), "[-1.000%, +1.000%] of f_0")
        r = bench_mod.lock_range([0.03, 0.08], grid)
        self.assertEqual((r["lo"], r["hi"], r["open_hi"]), (0.03, 0.08, True))
        self.assertEqual(bench_mod.lock_range([], grid)["lo"], None)
        r = bench_mod.lock_range([-0.03, 0.03], grid)  # two runs: the first found, both single
        self.assertIn(r["lo"], (-0.03, 0.03))

    def test_ar1_fit_recovers_a_known_process(self):
        rng = random.Random(11)
        a, innovation = 0.8, 0.05
        x, values = 0.0, []
        for _ in range(4000):
            x = a * x + rng.gauss(0.0, innovation)
            values.append(x)
        fit = bench_mod.ar1_fit(values)
        self.assertAlmostEqual(fit["a"], a, delta=0.04)
        self.assertAlmostEqual(fit["innovation_rad"], innovation, delta=0.006)
        self.assertEqual(bench_mod.ar1_fit([0.0] * 10)["a"], 0.0)

    def test_window_and_errors(self):
        edges = [k * 1e-9 for k in range(100)]
        self.assertEqual(bench_mod.window_edges(edges, 10e-9, 5), [k * 1e-9 for k in range(10, 15)])
        with self.assertRaises(bench_mod.RippleError):
            bench_mod.window_edges(edges, 90e-9, 20)
        with self.assertRaises(bench_mod.RippleError):
            bench_mod.phase_deviation([1.0, 1.0], 1e9, 1, 1)


class StreamTests(unittest.TestCase):
    def test_free_and_locked_models_and_the_sampled_bits(self):
        free = bench_mod.free_edges(0.0, T_SYN, SIGMA_1, 500, 1)
        self.assertEqual(len(free), 500)
        self.assertEqual(free, bench_mod.free_edges(0.0, T_SYN, SIGMA_1, 500, 1))
        self.assertNotEqual(free, bench_mod.free_edges(0.0, T_SYN, SIGMA_1, 500, 2))
        periods = [b - a for a, b in zip(free, free[1:])]
        mean = sum(periods) / len(periods)
        self.assertAlmostEqual(mean, T_SYN, delta=SIGMA_1)
        self.assertAlmostEqual(
            math.sqrt(sum((p - mean) ** 2 for p in periods) / (len(periods) - 1)), SIGMA_1, delta=0.2e-12
        )
        # an ideal lock at f/f_s = 9/4: the sampler reads a 4-periodic pattern
        fs = (4.0 / 9.0) / T_SYN
        edges = [k * T_SYN for k in range(64)]
        bits = bench_mod.sampled_bits(edges, fs, 12)
        self.assertEqual(bits[:4], bits[4:8])
        self.assertEqual(bits, bench_mod.sampled_bits(edges, fs, 12))
        self.assertEqual(sum(bits), 6)  # high for half of each period

    def test_health_result_states_the_cutoffs_and_trips(self):
        hm = bench_mod.health_module()
        bits = hm.stuck_bits(1, 4096)
        r = bench_mod.health_result(bits, fs_hz=8e6, c_rct=87, c_apt=828, window=1024)
        self.assertEqual((r["samples"], r["rct_first_trip"], r["apt_first_trip"]), (4096, 87, 828))
        self.assertTrue(r["trips"])
        r = bench_mod.health_result(hm.uniform_bits(5, 4096), fs_hz=8e6, c_rct=87, c_apt=828,
                                    window=1024, f_lock_hz=989.12e6)
        self.assertEqual((r["rct_first_trip"], r["apt_first_trip"]), (None, None))
        self.assertAlmostEqual(r["beat_residual_rel"], 0.0, places=9)
        self.assertEqual(r["beat_denominator"], Fraction(123.64).limit_denominator(4096).denominator)


class ConfigTests(unittest.TestCase):
    def test_the_committed_bench_and_its_grid(self):
        bench = bench_mod.load_bench(BENCH_PATH)
        self.assertEqual(bench.spec_amplitude_v, 0.03)
        self.assertEqual(bench.halve_noise, ("on", "off"))
        tones = bench_mod.tone_groups(bench)
        tags = [t.tag for t in tones]
        self.assertEqual(len(tags), len(set(tags)))
        groups = {g: sum(1 for t in tones if t.group == g) for g in bench_mod.GROUPS}
        self.assertEqual(groups, {"verdict": 60, "control": 3, "range": 42, "halved": 60})
        self.assertEqual(bench_mod.tone_frequency(989e6, 1, 5, 0.0), 989e6 / 5)
        jobs = bench_mod.tone_jobs(bench, bench.tuples[0], 1 / T_SYN, T_SYN, tones)
        self.assertEqual(len({j.point.corner_id for j in jobs}), len(jobs))
        halved = [j for j in jobs if j.halved]
        self.assertEqual(len(halved), 60)
        for job in halved:
            twin = next(j for j in jobs if j.tag == job.tag.rstrip("h"))
            self.assertEqual(job.tb.params["nt"], twin.tb.params["nt"])
            self.assertEqual(job.tb.params["na"], twin.tb.params["na"])
            self.assertEqual(job.tb.analyses[0].split()[1], "1e-12")
            self.assertEqual(job.tb.analyses[0].split()[4], "5e-13")
            self.assertEqual(twin.tb.analyses[0].split()[1], "2e-12")
        self.assertEqual(
            bench_mod.deck_tstop_s(bench, T_SYN, T_SYN / 0.92), math.ceil((5e-8 + 250 * T_SYN / 0.92 * 1.03) / 1e-12) * 1e-12
        )
        self.assertEqual(bench_mod.select_candidate(bench, "l050-3s").design.name, "l050-3s.sp")
        with self.assertRaises(bench_mod.BenchError):
            bench_mod.select_candidate(bench, "nope")

    def test_malformed_bench_files_are_refused_naming_the_field(self):
        raw = json.loads(BENCH_PATH.read_text())
        cases = {
            "criterion": {"quiet_bound_deg": 0.0},
            "ripple": {"ratios": [{"n:m": "2:4", "offsets": "harmonic"}]},
            "ripple-halve": {"halve": {"noise": ["maybe"]}},
            "health": {"c_apt": 2000},
            "noise": {"amplitude_a": {"nominal": 1e-7}},
            "ripple-amplitudes": {"amplitudes_v": [0.015, 0.06]},
            "transient": {"periods": 12.5},
        }
        for name, change in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                section = name.split("-")[0]
                bad = json.loads(json.dumps(raw))
                bad[section].update(change)
                path = Path(tmp) / "bench.json"
                path.write_text(json.dumps(bad))
                with self.assertRaises(bench_mod.BenchError):
                    bench_mod.load_bench(path)


# ---------------------------------------------------------------------------
# the bench on synthetic waveforms
# ---------------------------------------------------------------------------

def truth(tag: str, min_amplitude_v: float = 0.0) -> tuple[bool, float, int, int, float]:
    """Whether the synthetic ring locks for the deck ``tag`` (its tone at
    the amplitude, ratio and offset the tag names): only a sub-harmonic tone
    locks (m > 1), inside a range of 1 % of f_0 at 30 mV that grows with the
    amplitude, and only above ``min_amplitude_v`` (the spec amplitude makes
    every 30 mV deck free while the large-tone control still locks; a volt
    makes nothing lock)."""
    amp = int(tag[1:4]) * 1e-3
    n, m = int(tag[5]), int(tag[7])
    offset = int(tag[10:13]) / 1000.0 * (1 if tag[9] == "p" else -1)
    locked = amp > min_amplitude_v and m > 1 and abs(offset) < 0.01 * amp / 0.03
    return locked, amp, n, m, offset


def synthetic_wave(tag: str, params: dict, tran: str, vdd: float, min_amplitude_v: float = 0.0):
    """The synthetic output waveform of one deck on its ``tran`` grid: a
    ring at the locked period with a 4 degree intra-beat pattern and a small
    AR(1) residual when it locks, else a random walk at the free period; a
    deterministic period with the noise off.  Returns the wave text and the
    deck's measurements."""
    _, tstep, tstop, tstart, _ = (float(x) if i else x for i, x in enumerate(tran.split()))
    locked, amp, n, m, offset = truth(tag, min_amplitude_v)
    noise = params["na"] > 0
    seed = int(hashlib.sha256(tag.encode()).hexdigest()[:8], 16)
    rng = random.Random(seed)
    count = int(tstop / T_SYN) + 4
    if amp == 0 or not locked:
        # a free ring under ripple: its period shifts with the amplitude's square
        period = T_SYN * (1.0 - 200e-6 * (amp / 0.03) ** 2)
        edges, t = [0.08e-9], 0.08e-9
        for _ in range(count - 1):
            t += period + (rng.gauss(0.0, SIGMA_1) if noise else 0.0)
            edges.append(t)
    else:
        period = T_SYN / (1 + offset)
        pattern = [math.radians(4.0) * math.cos(2 * math.pi * j / m) for j in range(m)]
        psi = 0.0
        edges = []
        for k in range(count):
            psi = 0.9 * psi + rng.gauss(0.0, math.radians(0.1) if noise else 0.0)
            edges.append(0.08e-9 + k * period + (pattern[k % m] + psi) * period / (2 * math.pi * n))
    n_grid = int(round((tstop - tstart) / tstep))
    out = []
    for j in range(1, n_grid + 1):
        t = tstart + j * tstep
        r = max(0, min(bisect_right(edges, t + RAMP) - 1, len(edges) - 1))
        if abs(t - edges[r]) < RAMP:
            v = vdd * (t - (edges[r] - RAMP)) / (2 * RAMP)
        else:
            k = max(0, min(bisect_right(edges, t) - 1, len(edges) - 2))
            fall = 0.5 * (edges[k] + edges[k + 1])
            if abs(t - fall) < RAMP:
                v = vdd * ((fall + RAMP) - t) / (2 * RAMP)
            else:
                v = vdd if edges[k] <= t < fall else 0.0
        out.append(f"{t:.9e} {v:.9e}\n")
    measures = {
        "i_supply_a": 9.3e-6,
        "vout_max_v": 1.07 * vdd,
        "vout_min_v": -0.05 * vdd,
    }
    return "".join(out), measures


_TAG_RE = __import__("re").compile(r"^[a-z]+-(a\d{3}-\d+-\d+-[pm]\d{3}-[nq]h?)_")


def deck_tag(text: str) -> str:
    """``a030-1-2-p000-nh`` from a composed deck's title line."""
    match = _TAG_RE.match(text.splitlines()[0].split(" @ ")[1].split()[0])
    if match is None:
        raise AssertionError(text.splitlines()[0])
    return match.group(1)


def fake_run_point(seconds=1.0, min_amplitude_v: float = 0.0):
    def run_point(tb, pdk, point, workdir, timeout_s=None, num_threads=None, extra_subckts=None,
                  seed=None, *, freeze_fragment=False):
        staged = runner.stage_point(
            tb, pdk, point, workdir, num_threads=num_threads, extra_subckts=extra_subckts,
            seed=seed, freeze_fragment=freeze_fragment,
        )
        text = staged.deck_path.read_text()
        wave, values = synthetic_wave(
            deck_tag(text), tb.params, tb.analyses[0], point.vdd, min_amplitude_v
        )
        (staged.workdir / "wave.txt").write_text(wave)
        output = "".join(f"m_{n} = {values[n]:.10e}\n" for n in tb.measure)
        return runner.result_from_output(staged, output, 0, seconds)

    return run_point


class FakeFleet:
    def __init__(self, min_amplitude_v: float = 0.0):
        self.calls, self.backends, self.outdirs = [], [], []
        self.min_amplitude_v = min_amplitude_v

    def __call__(self, request_path, *, backend, outdir, capacity_wait_s, pdk_root=None):
        request_path, outdir = Path(request_path), Path(outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        request = json.loads(request_path.read_text())
        self.calls.append(request)
        self.backends.append(backend)
        self.outdirs.append(outdir)
        units = []
        for deck in request["decks"]:
            unit_id = deck["id"]
            unit_dir = outdir / unit_id
            unit_dir.mkdir()
            text = (request_path.parent / deck["deck"]).read_text()
            params = {}
            for line in text.splitlines():
                if line.startswith(".param "):
                    key, _, value = line[7:].partition("=")
                    params[key] = float(value)
            tran = next(l.strip() for l in text.splitlines() if l.strip().startswith("tran "))
            wave, values = synthetic_wave(
                deck_tag(text), params, tran, params["vdd_val"], self.min_amplitude_v
            )
            (unit_dir / "stdout.bin").write_text(
                "".join(f"m_i_supply_a = {values['i_supply_a']:.10e}\n"
                        f"m_vout_max_v = {values['vout_max_v']:.10e}\n"
                        f"m_vout_min_v = {values['vout_min_v']:.10e}\n")
            )
            (unit_dir / "stderr.bin").write_text("")
            present = [n for n in deck.get("outputs", [])]
            for name in present:
                (unit_dir / name).write_text(wave)
            units.append({
                "id": unit_id, "deck": deck["deck"], "duration_s": 1.0, "status": "pass",
                "exit_code": 0, "timed_out": False,
                "deck_sha256": hashlib.sha256(text.encode()).hexdigest(),
                "stdout": f"{unit_id}/stdout.bin", "stderr": f"{unit_id}/stderr.bin",
                "outputs": present, "missing_outputs": [], "diagnostics": [],
            })
        report = {
            "status": "pass", "backend": backend, "units": units,
            "environment": {
                "engine_version": "47", "klt_version": "0.10.14.dev",
                "remote": {
                    "job_id": "job-abc", "capacity_wait": {"requested_s": capacity_wait_s},
                    "worker_environment": {
                        "pdk": {"variant": "ihp-sg13g2", "install": {"version": "0.3.0"}}
                    },
                },
            },
        }
        if backend == klt_request.LOCAL_PARALLEL:
            del report["environment"]["remote"]
            report["environment"]["max_workers"] = request["options"].get("max_workers")
        (outdir / klt_request.REPORT_FILENAME).write_text(json.dumps(report))
        return report


class BenchRunTests(unittest.TestCase):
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
        raw["transient"].update(tstep_s=2.0e-11, tmax_s=1.0e-11, periods=40)
        raw["health"]["samples"] = 2048
        raw["checks"]["min_edges"] = 40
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

    def _run(self, backend="local", **kwargs):
        injections = dict(
            which=lambda name: f"/fake/bin/{name}",
            osdi_support=lambda: (True, "fake osdi"),
            ngspice_version=lambda: "ngspice-47",
            run_point=fake_run_point(),
        )
        injections.update(kwargs)
        return bench_mod.run_bench(self.sim, self.root / "scratch", backend=backend, **injections)

    def test_verdicts_follow_the_truth_and_the_record_states_the_criterion(self):
        fleet = FakeFleet()
        report = self._run(backend="batch", tuples="nominal", submitter=fleet)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertEqual([len(r["decks"]) for r in fleet.calls], [2, 165])
        self.assertTrue(all(r["options"]["timeout_s"] == 900 for r in fleet.calls))
        self.assertTrue(all(r["batch"]["capacity_wait_s"] == 600 for r in fleet.calls))
        self.assertTrue(report["toolchain"]["conforms"])
        r = report["tuples"][0]
        self.assertAlmostEqual(r["reference"]["period_s"], T_SYN, delta=1e-15)
        # the fit over 40 edges is itself noisy: within 35 % of the synthetic jitter
        self.assertAlmostEqual(r["reference"]["sigma_1_s"], SIGMA_1, delta=0.35e-12)
        self.assertEqual(r["reference"]["noisy"]["verdict"], "free")
        self.assertLess(r["reference"]["quiet"]["peak_deviation_deg"], 1e-3)
        bound = r["criterion"]["walk_bound_deg"]
        self.assertAlmostEqual(
            bound, bench_mod.walk_bound_deg(r["reference"]["sigma_1_s"], T_SYN, 40, 0.4), places=9
        )
        points = [p for p in r["points"] if p["group"] == "verdict"]
        for p in points:
            expected = truth(p["tag"])[0]
            self.assertEqual(p["locked"], expected, p["tag"])
            self.assertEqual(p["bound_deg"], bound if p["noise"] else 0.5)
        self.assertTrue(all(p["same"] for p in r["halving"]))
        self.assertEqual(len(r["halving"]), 60)
        self.assertAlmostEqual(r["criterion"]["quiet_resolution_rel"], 0.5 / (360 * 40), places=12)
        for p in points:
            if not p["noise"] and p["locked"]:
                fit = p.get("ar1")
                self.assertIsNone(fit)  # the AR(1) is fitted on noise-on decks only
        self.assertTrue(all(c["pass"] for c in r["checks"]), r["checks"])
        ranges = {(x["amplitude_v"], x["ratio"], x["noise"]): x["text"] for x in r["lock_ranges"]}
        self.assertEqual(ranges[(0.015, "1:2", False)], "[+0.000%, +0.000%] of f_0")
        self.assertEqual(ranges[(0.06, "1:2", False)], "[-1.000%, +1.000%] of f_0")
        self.assertEqual(ranges[(0.12, "1:5", False)], "[-3.000%, +3.000%] of f_0")
        self.assertEqual(ranges[(0.03, "1:2", True)], "[-0.300%, +0.300%] of f_0")
        self.assertEqual(ranges[(0.03, "1:1", True)], "no locked offset on the grid")
        self.assertNotIn((0.12, "1:1", False), ranges)
        self.assertEqual(bench_mod._range_cell(r["lock_ranges"], 0.12, "1:1", False), "not swept")
        in_band = [p for p in points if p["in_band"] and p["noise"]]
        self.assertEqual({p["ratio"] for p in in_band}, {"1:5", "1:6", "1:7"})
        self.assertTrue(all(p["locked"] for p in in_band if abs(p["offset"]) < 0.01))
        control = [p for p in r["points"] if p["group"] == "control"]
        self.assertTrue(all(p["locked"] and p["amplitude_v"] == 0.12 for p in control))
        # health: the locked case is the in-band 1:5 point at offset 0, its quiet twin and the free control
        self.assertEqual([h["case"] for h in r["health"]], ["locked", "locked-quiet", "free"])
        locked, quiet, free = r["health"]
        self.assertEqual(locked["source"], next(p["id"] for p in in_band if p["ratio"] == "1:5" and p["offset"] == 0))
        self.assertEqual((locked["model"]["amplitude_v"], quiet["model"]["amplitude_v"]), (0.03, 0.03))
        self.assertEqual(r["health_note"], f"the locked case is the 30 mV noise-on verdict point 1:5 +0.00% (`{locked['source']}`), its noise-free twin the balanced periodic control")
        self.assertEqual(locked["beat_denominator"], Fraction(1 / T_SYN / 8e6).limit_denominator(2048).denominator)
        self.assertEqual((locked["samples"], locked["fs_hz"], locked["c_rct"], locked["c_apt"], locked["window"]),
                         (2048, 8e6, 87, 828, 1024))
        self.assertEqual((quiet["rct_first_trip"], quiet["apt_first_trip"]), (None, None))
        self.assertFalse(free["trips"])
        self.assertAlmostEqual(free["ones_fraction"], 0.5, delta=0.05)
        # the record
        path = self.sim / bench_mod.EXPERIMENT / "records" / f"{report['record_id']}.md"
        text = path.read_text()
        self.assertIn("CHARACTERIZATION, not acceptance", text)
        self.assertIn("Psi_k = 2 pi m f (t_k - t_0)", text)
        self.assertIn(f"noise-on bound is 0.4 x 360 sigma_1 sqrt(N) / T_0 = {bound:.3f} deg", text)
        self.assertIn("5400 decks at 8 noise-on runs", text)
        p12 = next(p for p in points if p["ratio"] == "1:2" and p["noise"] and p["offset"] == 0.003)
        self.assertIn(f"| 1:2 | {p12['freq_hz'] / 1e6:.3f} MHz | +0.30% | outside | **locked**", text)
        self.assertIn("[-0.300%, +0.300%] of f_0", text)
        self.assertIn("**Health tests**", text)
        self.assertIn("the locked case is the 30 mV noise-on verdict point 1:5 +0.00%", text)
        self.assertIn("locked grid at 30 mV, AR(1)", text)
        self.assertIn("= 675 points, 5400 decks at 8 noise-on runs each", text)
        self.assertIn("inside | **locked**", text)
        self.assertIn("PASS `halving_preserves_verdicts`: 60 of 60", text)
        self.assertIn("batch job job-abc", text)
        bundle = self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"]
        edges = sorted((bundle / "evidence" / "edges").glob("*.txt"))
        self.assertEqual(len(edges), 167)
        self.assertEqual(len(edges[0].read_text().splitlines()), 40)
        self.assertEqual(sorted(p.name for p in (bundle / "evidence" / "bits").glob("*.txt")),
                         ["free-nominal.txt", "locked-nominal.txt", "locked-quiet-nominal.txt"])
        payload = json.loads((bundle / "evidence" / "supply-ripple.json").read_text())
        self.assertEqual(payload["tuples"][0]["criterion"]["window_edges"], 40)
        self.assertEqual(len(list((bundle / "units").glob("*.spice"))), 167)
        self.assertIn("klt-report.json", " ".join(p.name for p in (bundle / "units").glob("tones-*")))

    def test_local_and_options(self):
        report = self._run(tuples="nominal", halve_noise="on")
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        r = report["tuples"][0]
        self.assertEqual(len(r["halving"]), 30)
        self.assertTrue(all(h["noise"] for h in r["halving"]))
        records = self.sim / bench_mod.EXPERIMENT / "records"
        before = sorted(p.name for p in records.glob("*.md"))
        report = self._run(tuples="nominal", no_write=True)
        self.assertEqual(report["status"], "pass")
        self.assertNotIn("record", report)
        self.assertEqual(sorted(p.name for p in records.glob("*.md")), before)

    def test_health_locked_case_falls_back_to_the_large_tone_control(self):
        """No 30 mV noise-on point locks: the record still carries a locked
        case beside the free one, the large-tone control's, labelled with
        its amplitude, and says so."""
        report = self._run(
            backend="batch", tuples="nominal", submitter=FakeFleet(min_amplitude_v=0.03),
            run_point=fake_run_point(min_amplitude_v=0.03),
        )
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        r = report["tuples"][0]
        self.assertFalse(any(p["locked"] for p in r["points"] if p["group"] == "verdict" and p["noise"]))
        self.assertEqual([h["case"] for h in r["health"]], ["locked-control", "free"])
        case, free = r["health"]
        control = next(p for p in r["points"] if p["group"] == "control" and p["offset"] == 0.0)
        self.assertTrue(control["locked"])
        self.assertEqual((case["source"], case["model"]["amplitude_v"]), (control["id"], 0.12))
        self.assertTrue(case["model"]["kind"].endswith("fitted to the simulated window"))
        self.assertEqual(
            r["health_note"],
            f"no 30 mV noise-on point locks, so the locked case is the large-tone control "
            f"`{control['id']}` at 120 mV 1:2 +0.0%: a lock at that amplitude, not at the spec's",
        )
        self.assertFalse(free["trips"])
        path = self.sim / bench_mod.EXPERIMENT / "records" / f"{report['record_id']}.md"
        text = path.read_text()
        self.assertIn("no 30 mV noise-on point locks, so the locked case is the large-tone control", text)
        self.assertIn("a lock at that amplitude, not at the spec's:", text)
        self.assertIn("locked grid at 120 mV, AR(1)", text)
        self.assertNotIn("| locked |", text)
        bundle = self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"]
        self.assertEqual(sorted(p.name for p in (bundle / "evidence" / "bits").glob("*.txt")),
                         ["free-nominal.txt", "locked-control-nominal.txt"])
        payload = json.loads((bundle / "evidence" / "supply-ripple.json").read_text())
        self.assertEqual([h["case"] for h in payload["tuples"][0]["health"]], ["locked-control", "free"])
        self.assertEqual(payload["tuples"][0]["health"][0]["model"]["amplitude_v"], 0.12)

    def test_health_with_no_locked_case_says_so(self):
        """Nothing locks: the large-tone check fails, the record is still
        written with a failing status, and it says no locked case was
        available instead of presenting the free case as both."""
        report = self._run(
            backend="batch", tuples="nominal", submitter=FakeFleet(min_amplitude_v=1.0),
            run_point=fake_run_point(min_amplitude_v=1.0),
        )
        self.assertEqual((report["status"], report["exit"]), ("fail", bench_mod.EXIT_FAIL))
        self.assertEqual([c["name"] for c in report["checks"] if not c["pass"]], ["large_tone_locks"])
        r = report["tuples"][0]
        # the noise-free decks are the criterion's: a free ring within the
        # quiet deck's resolution of the tone still reads locked there
        self.assertFalse(any(p["locked"] for p in r["points"] if p["noise"]))
        self.assertFalse(any(p["locked"] for p in r["points"] if p["group"] == "control"))
        self.assertEqual([h["case"] for h in r["health"]], ["free"])
        self.assertEqual(
            r["health_note"],
            "no 30 mV noise-on point and no large-tone control locks: no locked case was "
            "available, and the health tests carry the free case alone",
        )
        path = self.sim / bench_mod.EXPERIMENT / "records" / f"{report['record_id']}.md"
        self.assertTrue(path.is_file())
        text = path.read_text()
        self.assertIn("no locked case was available, and the health tests carry the free case alone", text)
        self.assertIn("**FAIL** `large_tone_locks`", text)
        self.assertNotIn("| locked", text)
        bundle = self.sim / bench_mod.EXPERIMENT / "corners" / report["record_id"]
        self.assertEqual([p.name for p in (bundle / "evidence" / "bits").glob("*.txt")], ["free-nominal.txt"])

    def test_another_ring_needs_its_own_noise_amplitude(self):
        refused = self._run(tuples="nominal", candidate="l050-3s")
        self.assertEqual(refused["exit"], bench_mod.EXIT_USAGE)
        self.assertIn("--na", refused["reason"])
        ring = self.root / "design" / "starved-ring" / "candidates" / "l050-3s.sp"
        report = self._run(tuples="nominal", ring=ring, na=3e-7)
        self.assertEqual(report["status"], "characterized", report.get("reason"))
        self.assertIn("command line, unverified", report["design"]["calibration"])
        self.assertEqual(report["tuples"][0]["na_a"], 3e-7)
        refused = self._run(tuples="nominal", candidate="committed", ring=ring)
        self.assertEqual((refused["exit"], refused["reason"]), (bench_mod.EXIT_USAGE, "--candidate and --ring name two rings; give one"))
        refused = self._run(tuples="nominal", max_concurrent_jobs=2)
        self.assertEqual(refused["exit"], bench_mod.EXIT_USAGE)
        self.assertIn("--max-concurrent-jobs needs", refused["reason"])

    def test_cli_refuses_a_bad_option_before_any_simulator(self):
        code = bench_mod.main(["--sim-dir", str(self.sim), "--workdir", str(self.root / "w"),
                               "--tuples", "nominal", "--halve-noise", "maybe"])
        self.assertEqual(code, bench_mod.EXIT_USAGE)
        self.assertFalse((self.root / "w").exists())
        code = bench_mod.main(["--sim-dir", str(self.root / "nowhere")])
        self.assertEqual(code, bench_mod.EXIT_USAGE)


if __name__ == "__main__":
    unittest.main()

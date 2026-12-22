#!/usr/bin/env python3
"""Hermetic unit tests for ``verification/throughput.py``, the RATE row's count.

No simulator is needed for most of this module.  The plan -- the healthy
stream, the model's transfers, the window that follows the first accepted
word -- is pinned against the normative model and against the conditioner's
own function; the rate reading against the row's floor and stretch, exactly
at their boundary; and every verdict path against an injected simulator
result: a clean run, a dropped, corrupted or delayed word, a short log, a
trip at the end, a withdrawn ``data_ready``, a bench built for another
period or stream, a failed or crashed case, and a control that is caught or
is not.  Each refusal and skip is pinned the same way.  The committed record
is checked to be a passed count of the committed netlist over 7813 blocks
that ``flow/README.md`` and ``verification/README.md`` cite, and to sit in a
subdirectory of ``records/``, where ``tests/test_gate_level.py`` does not
read it as a gate-level record.  The test that needs cocotb or the PDK
skips with a reason when either is absent.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

VERIFICATION_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = VERIFICATION_DIR.parent
sys.path.insert(0, str(VERIFICATION_DIR))

import conditioner_model as cm  # noqa: E402
import digital_model as dgm  # noqa: E402
import gate_level as gl  # noqa: E402
import smoke  # noqa: E402
import throughput as tp  # noqa: E402

FOUND = lambda name: f"/usr/bin/{name}"  # noqa: E731
BLOCK = cm.WORD_BITS * dgm.DEFAULTS["k"]
#: Blocks of the short plan the tests plan and replay; the record's is 7813.
SMALL = 64
CHECKS = ("netlist_bound_to_record", "pdk_pinned_release", "throughput_125ns", "throughput_25ns", "throughput_negative_control")
BOUND_TREE = (
    "flow/synthesize-request.json",
    "flow/synthesize-report.json",
    "flow/trng_digital_synth.v",
    "rtl/trng_digital.v",
    "rtl/trng_conditioner.v",
    "rtl/trng_health_test.v",
)
PASSING = {"result": "pass", "message": "", "sim_time_ns": 1.0, "wall_time_s": 0.1}


def copy_tree(tmp: Path) -> Path:
    """A copy of the files the netlist binding reads, under ``tmp``."""
    for rel in BOUND_TREE:
        (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / rel, tmp / rel)
    return tmp


def fake_run(argv, **kwargs) -> subprocess.CompletedProcess:
    kind = "runtime " if Path(argv[0]).name == "vvp" else ""
    line = f"Icarus Verilog {kind}version 13.0 (stable) (v13_0)\n" if argv[1] == "-V" else "klt 0.10.10\n"
    return subprocess.CompletedProcess(argv, 0, stdout=line, stderr="")


def fake_pdk(tmp: Path, release: str = "0.3.0") -> Path:
    """A PDK root holding an ``ihp-sg13g2`` variant with the release marker
    and the two cell-model files."""
    variant = tmp / "pdk" / gl.PDK_VARIANT
    models = variant / "libs.ref" / gl.CELL_LIBRARY / "verilog"
    models.mkdir(parents=True)
    for name in gl.CELL_MODELS:
        (models / name).write_text(f"// {name}\n")
    if release is not None:
        (variant / gl.RELEASE_MARKER).write_text(release + "\n")
    return tmp / "pdk"


def small_plan() -> tp.Plan:
    return tp.plan(SMALL)


def stalled(plan: tp.Plan, stall: tuple[int, int]) -> list[tuple[int, int]]:
    """Model a stall by delaying subsequent transfers, keeping only fed cycles."""
    return [transfer for transfer in plan.transfers if transfer[0] < stall[0]] + [
        (cycle + stall[1], word) for cycle, word in plan.transfers if stall[0] <= cycle < plan.samples - stall[1]
    ]


def clean_results(run: tp.ThroughputRun, plan: tp.Plan, *, transfers=None, final=None, low=None, settings=None, case=None) -> dict:
    """A result as ``_run_cocotb`` returns it for ``run`` on ``plan``: the
    bench passed, the transfers are the model's (or the stalled run's), the
    registers are the model's, the DUT saw ``data_ready`` low on exactly the
    stall's cycles, and the bench was built as asked."""
    low = run.stall[1] if low is None else low
    if transfers is None:
        transfers = plan.transfers if run.stall == (0, 0) else stalled(plan, run.stall)
    if final is None:
        final = {"fault": int(plan.model_final[0]), "fault_src": plan.model_final[1], "trip_count": plan.model_final[2]}
    return {
        "cases": {tp.BENCH_CASE: dict(PASSING) if case is None else case},
        "detections": [],
        "transfers": list(transfers),
        "observed": {
            "period_ns": run.period_ns,
            "period_measured_ns": run.period_ns,
            "final": final,
            "fed_cycles": plan.samples,
            "ready_cycles": plan.samples - low,
            "stall_cycles": low,
            "accepted_handshakes": len(transfers),
        },
        "settings": settings
        or {"half_period_ns": f"{run.period_ns / 2:g}", "sample_words": plan.samples, "stall_at": run.stall[0], "stall_len": run.stall[1]},
        "log": "/scratch/sim.log",
    }


class FakeSimulator:
    """Stands in for the simulator: records every run and answers with the
    clean result of the plan, or with the perturbation it was given for the
    clean runs and for the control -- a result dict, or a function of the
    clean result, the run and the plan returning one."""

    def __init__(self, clean=None, control=None) -> None:
        self.runs: list[tp.ThroughputRun] = []
        self.clean = clean
        self.control = control

    def __call__(self, run: tp.ThroughputRun, plan: tp.Plan) -> dict:
        self.runs.append(run)
        perturbation = self.control if run.control else self.clean
        if perturbation is None:
            return clean_results(run, plan)
        results = clean_results(run, plan)
        return perturbation(results, run, plan) if callable(perturbation) else perturbation


def check(report: dict, name: str) -> dict:
    return next(c for c in report["checks"] if c["name"] == name)


def latest_record() -> tuple[Path, dict]:
    records = sorted((VERIFICATION_DIR / "records" / "throughput").glob("*.json"))
    assert records, "verification/records/throughput holds no throughput record"
    path = records[-1]
    return path, json.loads(path.read_text(encoding="utf-8"))


class PlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.plan = small_plan()

    def test_the_window_is_the_smallest_whole_number_of_blocks_over_a_million(self):
        self.assertEqual((BLOCK, tp.WINDOW_BLOCKS), (128, 7813))
        self.assertEqual(tp.WINDOW_BLOCKS * BLOCK, 1_000_064)
        self.assertLess((tp.WINDOW_BLOCKS - 1) * BLOCK, tp.MIN_SAMPLE_PERIODS)
        self.assertGreaterEqual(tp.WINDOW_BLOCKS * BLOCK, tp.MIN_SAMPLE_PERIODS)
        self.assertEqual((tp.window_blocks(128), tp.window_blocks(1, 10), tp.window_blocks(1, 1), tp.window_blocks(64, 65)), (7813, 10, 1, 2))

    def test_the_plan_is_the_model_s_view_of_a_healthy_stream(self):
        plan = self.plan
        config = gl.netlist_config()
        length = dgm.qualification_length(config.w, config.c_rct, config.c_live)
        self.assertEqual((plan.block, plan.blocks, plan.samples), (BLOCK, SMALL, plan.first_cycle + 1 + SMALL * BLOCK))
        self.assertEqual(plan.first_cycle, length + BLOCK)
        self.assertEqual(len(plan.transfers), SMALL + 1)
        self.assertEqual({b[0] - a[0] for a, b in zip(plan.transfers, plan.transfers[1:])}, {BLOCK})
        self.assertEqual((plan.window_start, plan.window_end), (plan.first_cycle + 1, plan.samples - 1))
        self.assertEqual((plan.startup_periods, plan.window_periods), (length + BLOCK + 1, SMALL * BLOCK))
        self.assertEqual(plan.model_final, (False, 0, 0))
        self.assertEqual(plan.words, tuple(dgm.uniform_samples(tp.STREAM_SEED, plan.samples, config.n)))
        self.assertEqual(plan.vectors_sha256, hashlib.sha256(tp.vectors_text(plan.words).encode("ascii")).hexdigest())
        self.assertEqual(
            [cycle for cycle, _ in plan.transfers if plan.window_start <= cycle <= plan.window_end],
            [plan.first_cycle + BLOCK * k for k in range(1, SMALL + 1)],
        )

    def test_every_word_is_the_conditioner_s_word_of_its_own_block(self):
        """The ``k``-th word is ``crc_word`` of the raw bits of the 128 fed
        samples from ``L - 2 + 128k``: the normative function applied
        straight to the stream, independent of the model's bookkeeping.  The
        two-cycle offset is the synchronizer's: fed from a reset, the core
        counts the two idle samples the crossings hold before the first fed
        one, so admission begins at fed sample ``L - 2``."""
        plan = self.plan
        config = gl.netlist_config()
        first = dgm.qualification_length(config.w, config.c_rct, config.c_live) - dgm.SYNC_STAGES
        for k, (_, word) in enumerate(plan.transfers):
            block = plan.words[first + BLOCK * k : first + BLOCK * (k + 1)]
            self.assertEqual(word, cm.crc_word([sample & 1 for sample in block]), k)

    def test_a_short_window_stalls_for_a_quarter_and_a_too_short_one_is_refused(self):
        stall = tp.control_stall(self.plan)
        self.assertEqual(stall, (self.plan.window_start + self.plan.window_periods // 2, self.plan.window_periods // 4))
        self.assertGreater(stall[1], 3 * BLOCK)
        self.assertEqual(tp.control_stall(self.plan)[1], 2048)
        with self.assertRaisesRegex(tp.ThroughputError, "too short"):
            tp.control_stall(tp.plan(4))
        for bad in (0, -1, True, 2.0):
            with self.subTest(blocks=bad), self.assertRaises(ValueError):
                tp.plan(bad)

    def test_the_rate_is_read_beside_the_bounds_and_compared_exactly(self):
        at_floor = tp.rate(7813, 1_000_064, 125.0)
        self.assertEqual((at_floor["words_per_s"], at_floor["bits_per_s"], at_floor["mbit_s"]), (62500.0, 2_000_000.0, 2.0))
        self.assertEqual(
            (at_floor["floor_mbit_s"], at_floor["meets_floor"], at_floor["stretch_mbit_s"], at_floor["meets_stretch"]),
            (2.0, True, 10.0, False),
        )
        at_stretch = tp.rate(7813, 1_000_064, 25.0)
        self.assertEqual(
            (at_stretch["words_per_s"], at_stretch["mbit_s"], at_stretch["meets_floor"], at_stretch["meets_stretch"]),
            (312500.0, 10.0, True, True),
        )
        self.assertFalse(tp.rate(7812, 1_000_064, 125.0)["meets_floor"])
        self.assertFalse(tp.rate(7813, 1_000_064, 126.0)["meets_floor"])
        for accepted, periods, period in ((64, 8192, 125.0), (7813, 1_000_064, 125.0), (7813, 1_000_064, 25.0)):
            with self.subTest(accepted=accepted, periods=periods, period=period):
                reading = tp.rate(accepted, periods, period)
                self.assertEqual((reading["mbit_s"], reading["meets_floor"]), (2.0 if period == 125.0 else 10.0, True))

    def test_the_periods_are_the_row_s(self):
        self.assertEqual([(p.period_ns, p.mhz, p.key) for p in tp.PERIODS], [(125.0, 8.0, "125"), (25.0, 40.0, "25")])
        self.assertEqual(tp.CONTROL, tp.PERIODS[0])
        self.assertEqual((tp.FLOOR_MBIT_S, tp.STRETCH_MBIT_S, tp.STALL_CYCLES, tp.RECORD_DIR), (2.0, 10.0, 4000, "verification/records/throughput"))
        self.assertGreater(tp.STALL_CYCLES, 3 * BLOCK)


class VerdictTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {"PDK_ROOT": str(fake_pdk(self.root))}
        self.plan = small_plan()

    def run_throughput(self, sim: FakeSimulator | None = None, **overrides) -> dict:
        kwargs = dict(env=self.env, which=FOUND, cocotb=lambda: True, run=fake_run, run_bench=sim or FakeSimulator(), blocks=SMALL)
        kwargs.update(overrides)
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            return tp.run_throughput(self.root / "build", **kwargs)

    def test_a_clean_run_passes_with_every_check(self):
        sim = FakeSimulator()
        report = self.run_throughput(sim)
        self.assertEqual((report["status"], report["exit"]), ("pass", 0))
        self.assertEqual([c["name"] for c in report["checks"]], list(CHECKS))
        self.assertTrue(all(c["pass"] for c in report["checks"]))
        self.assertEqual(list(report["runs"]), ["125", "25"])
        for key, period in (("125", 8.0), ("25", 40.0)):
            entry = report["runs"][key]
            self.assertEqual(
                (entry["period_ns"], entry["clock_mhz"], entry["accepted"], entry["expected"], entry["transfers"]),
                (float(key), period, SMALL, SMALL, SMALL + 1),
            )
            self.assertEqual(entry["rate"], tp.rate(SMALL, SMALL * BLOCK, float(key)))
            self.assertEqual(entry["accepted_handshakes"], entry["transfers"])
            self.assertEqual(entry["final"], {"fault": 0, "fault_src": 0, "trip_count": 0})
            self.assertEqual((entry["fed_cycles"], entry["ready_cycles"], entry["data_ready_low_cycles"]), (self.plan.samples, self.plan.samples, 0))
            self.assertEqual(
                (entry["startup"]["sample_periods"], entry["startup"]["ns"]),
                (self.plan.startup_periods, self.plan.startup_periods * float(key)),
            )
        self.assertEqual(report["runs"]["125"]["rate"]["meets_floor"], True)
        self.assertEqual(report["runs"]["125"]["rate"]["meets_stretch"], False)
        self.assertEqual(report["runs"]["25"]["rate"]["meets_stretch"], True)
        control = report["negative_control"]
        self.assertTrue(control["caught"])
        self.assertEqual((control["stall_at"], control["stall_len"]), tp.control_stall(self.plan))
        self.assertGreaterEqual(control["missing"], 1)
        self.assertEqual(control["first_cycle"], next(cycle for cycle, _ in self.plan.transfers if cycle >= control["stall_at"]))
        self.assertEqual(control["accepted_handshakes"], control["transfers"])
        self.assertIn("stall of 2048 cycles from cycle", check(report, "throughput_negative_control")["detail"])
        self.assertEqual(report["netlist"]["sha256"], gl.sha256_file(REPO_ROOT / gl.NETLIST))
        self.assertEqual(report["parameters"]["C_LIVE"], [1076, 1076, 1076])
        self.assertEqual([m["path"].rsplit("/", 1)[-1] for m in report["cell_models"]], list(gl.CELL_MODELS))
        self.assertEqual(report["compiler"], {"ifnone_edge_sensitive_path": 0, "other": 0})
        self.assertEqual(report["stream"]["samples"], self.plan.samples)
        self.assertEqual(
            (report["window"]["blocks"], report["window"]["sample_periods"], report["window"]["first_cycle"]),
            (SMALL, SMALL * BLOCK, self.plan.first_cycle + 1),
        )
        self.assertEqual(report["model"]["accepted_in_window"], SMALL)

    def test_the_two_clean_runs_come_first_then_the_stalled_control(self):
        sim = FakeSimulator()
        self.run_throughput(sim)
        self.assertEqual([(run.period_ns, run.stall) for run in sim.runs], [(125.0, (0, 0)), (25.0, (0, 0)), (125.0, tp.control_stall(self.plan))])
        for run in sim.runs:
            self.assertEqual(run.netlist, REPO_ROOT / gl.NETLIST)
            self.assertEqual([path.name for path in run.cell_models], list(gl.CELL_MODELS))
        self.assertEqual(len({run.build for run in sim.runs}), 3)

    def test_the_text_report_reads_the_rate_against_the_bounds_and_keeps_scratch_out(self):
        report = self.run_throughput()
        logs = report.pop("logs")
        text = tp.format_report(report, logs)
        self.assertIn(
            "125 ns (8 MHz, the RATE row's baseline f_s): 64 accepted words, 62500.000 words/s, 2,000,000.0 bit/s = "
            "2.000000 Mbit/s; floor 2.0 Mbit/s met",
            text,
        )
        self.assertIn("25 ns (40 MHz, the RATE row's stretch f_s): 64 accepted words, 312500.000 words/s", text)
        self.assertIn("stretch 10.0 Mbit/s met", text)
        self.assertIn("start-up 1205 sample periods through the first accepted word on cycle 1204; window cycles 1205 to", text)
        self.assertIn("negative control: the consumer withdraws data_ready for 2048 fed cycles", text)
        self.assertIn("simulator log: /scratch/sim.log", text)
        for statement in tp.READING:
            self.assertIn(f"reading: {statement}", text)
        self.assertEqual(text.splitlines()[-1], "RESULT: PASS")
        self.assertNotIn("/scratch", json.dumps(report))

    def test_a_dropped_word_fails_the_run(self):
        plan = self.plan
        dropped = list(plan.transfers)[:20] + list(plan.transfers)[21:]
        report = self.run_throughput(FakeSimulator(clean=lambda r, run, p: {**r, "transfers": dropped}))
        self.assertEqual((report["status"], report["exit"]), ("fail", 1))
        for name in ("throughput_125ns", "throughput_25ns"):
            self.assertFalse(check(report, name)["pass"])
            self.assertIn(f"the transfer on cycle {plan.transfers[20][0]} differs from the model's", check(report, name)["detail"])
            self.assertIn("accepted words in the window", check(report, name)["detail"])
            self.assertIn("63, the model 64", check(report, name)["detail"])
        self.assertEqual(report["runs"]["125"]["accepted"], 63)

    def test_a_corrupted_or_delayed_word_fails_the_run(self):
        plan = self.plan
        head, tail, word = list(plan.transfers)[:10], list(plan.transfers)[11:], plan.transfers[10]
        for label, changed, cycle in (
            ("corrupted", (word[0], word[1] ^ 1), word[0]),
            ("delayed", (word[0] + 5, word[1]), word[0]),
            ("early", (word[0] - 1, word[1]), word[0] - 1),
        ):
            with self.subTest(label=label):
                report = self.run_throughput(FakeSimulator(clean=lambda r, run, p, t=head + [changed] + tail: {**r, "transfers": t}))
                self.assertEqual(report["exit"], 1)
                detail = check(report, "throughput_125ns")["detail"]
                self.assertIn(f"the transfer on cycle {cycle} differs from the model's, is extra or is missing", detail)

    def test_a_short_log_fails_the_run_naming_the_first_missing_word(self):
        plan = self.plan
        report = self.run_throughput(FakeSimulator(clean=lambda r, run, p: {**r, "transfers": plan.transfers[:-3]}))
        self.assertEqual(report["negative_control"]["caught"], True)
        self.assertEqual(report["exit"], 1)
        detail = check(report, "throughput_125ns")["detail"]
        self.assertIn(f"the transfer on cycle {plan.transfers[-3][0]} differs", detail)
        self.assertIn("transfer log has 62 entries, bench counted 65 accepted handshakes", detail)

    def test_the_handshake_count_rejects_a_truncated_control_log(self):
        stall_at, _ = tp.control_stall(self.plan)

        def truncate(results, run, plan):
            return {**results, "transfers": [entry for entry in results["transfers"] if entry[0] < stall_at]}

        report = self.run_throughput(FakeSimulator(control=truncate))
        self.assertEqual(report["exit"], 1)
        self.assertFalse(report["negative_control"]["caught"])
        self.assertIn("transfer log has 33 entries, bench counted 49 accepted handshakes", check(report, "throughput_negative_control")["detail"])

    def test_an_extra_word_fails_the_run(self):
        plan = self.plan
        extra = list(plan.transfers) + [(plan.samples - 1, 0xDEADBEEF)]
        report = self.run_throughput(FakeSimulator(clean=lambda r, run, p: {**r, "transfers": extra}))
        self.assertEqual(report["exit"], 1)
        self.assertIn(f"the transfer on cycle {plan.samples - 1} differs", check(report, "throughput_125ns")["detail"])

    def test_a_trip_or_a_latched_fault_at_the_end_fails_the_run(self):
        for final in ({"fault": 0, "fault_src": 0, "trip_count": 1}, {"fault": 1, "fault_src": 4, "trip_count": 0}, None):
            with self.subTest(final=final):
                report = self.run_throughput(FakeSimulator(clean=lambda r, run, p, f=final: {**r, "observed": {**r["observed"], "final": f}}))
                self.assertEqual(report["exit"], 1)
                detail = check(report, "throughput_125ns")["detail"]
                self.assertIn(f"final registers {final}, the model's", detail)
                if final and final["trip_count"]:
                    self.assertIn("did not end with fault low and trip_count 0", detail)

    def test_data_ready_withdrawn_in_a_clean_run_fails_it(self):
        report = self.run_throughput(
            FakeSimulator(clean=lambda r, run, p: {**r, "observed": {**r["observed"], "ready_cycles": p.samples - 7, "stall_cycles": 7}})
        )
        self.assertEqual(report["exit"], 1)
        self.assertIn("data_ready was not high on every fed cycle: fed 9397, ready 9390, low 7", check(report, "throughput_125ns")["detail"])
        report = self.run_throughput(
            FakeSimulator(clean=lambda r, run, p: {**r, "observed": {k: v for k, v in r["observed"].items() if k != "fed_cycles"}})
        )
        self.assertIn("fed None", check(report, "throughput_125ns")["detail"])

    def test_a_bench_built_for_another_period_or_stream_fails_the_run(self):
        plan = self.plan
        for settings, needle in (
            (
                {"half_period_ns": "6.25", "sample_words": plan.samples, "stall_at": 0, "stall_len": 0},
                "built for a half period of 6.25 ns, not 62.5 ns",
            ),
            (
                {"half_period_ns": "62.5", "sample_words": plan.samples - 1, "stall_at": 0, "stall_len": 0},
                f"built for {plan.samples - 1} sample words, the stream has {plan.samples}",
            ),
            (
                {"half_period_ns": "62.5", "sample_words": plan.samples, "stall_at": 10, "stall_len": 20},
                "built to stall at 10 for 20 cycles, not (0, 0)",
            ),
            (None, "the bench top printed no settings line"),
        ):
            with self.subTest(settings=settings):
                report = self.run_throughput(FakeSimulator(clean=lambda r, run, p, s=settings: {**r, "settings": s}))
                self.assertEqual(report["exit"], 1)
                self.assertIn(needle, check(report, "throughput_125ns")["detail"])

    def test_a_failed_missing_or_crashed_bench_case_fails_the_run(self):
        for perturbation, needle in (
            (lambda r, run, p: {**r, "cases": {tp.BENCH_CASE: {"result": "fail", "message": "x"}}}, f"{tp.BENCH_CASE} fail: x"),
            (lambda r, run, p: {**r, "cases": {}, "detail": "cocotb wrote no JUnit report"}, "cocotb wrote no JUnit report"),
            (lambda r, run, p: {k: v for k, v in r.items() if k != "transfers"}, "no transfer log"),
            (
                lambda r, run, p: {**r, "detections": [{"case": tp.BENCH_CASE, "check": "clock_period", "detail": ""}]},
                "assertions recorded: clock_period",
            ),
        ):
            with self.subTest(needle=needle):
                report = self.run_throughput(FakeSimulator(clean=perturbation))
                self.assertEqual(report["exit"], 1)
                detail = check(report, "throughput_125ns")["detail"]
                self.assertIn(needle, detail)

    def test_text_cli_reports_no_junit_and_unavailable_measurements(self):
        diagnostic = "cocotb wrote no JUnit report"
        report = self.run_throughput(FakeSimulator(clean={"cases": {}, "detail": diagnostic}))
        out = io.StringIO()
        with mock.patch.object(tp, "run_throughput", return_value=report), contextlib.redirect_stdout(out):
            self.assertEqual(tp.main([]), 1)
        output = out.getvalue()
        self.assertIn(diagnostic, output)
        self.assertIn("throughput unavailable; final registers unavailable; wall time unavailable", output)
        self.assertTrue(output.endswith("RESULT: FAIL\n"))

    def test_the_control_must_fail_the_comparison_the_way_it_intends(self):
        plan = self.plan
        stall = tp.control_stall(plan)
        clean = FakeSimulator()
        self.run_throughput(clean)
        control_run = clean.runs[2]
        stalled_results = clean_results(control_run, plan)
        first = next(cycle for cycle, _ in plan.transfers if cycle >= stall[0])
        self.assertIn(f"the transfer on cycle {first} differs", tp.words_check(stalled_results, plan, period_ns=125.0, stall=stall)["detail"])
        fourth = plan.transfers[3]
        before_stall = list(plan.transfers)[:3] + [(fourth[0] + 1, fourth[1])] + list(plan.transfers)[4:]
        missing_before_stall = [entry for entry in plan.transfers if entry[0] != stall[0] - 1]
        shifted = [(c + 1, w) if stall[0] <= c < stall[0] + 8 * BLOCK else (c, w) for c, w in plan.transfers]
        for label, results, needle in (
            ("unstalled", clean_results(control_run, plan, transfers=plan.transfers), "every transfer still equals the model's"),
            ("crashed", {"cases": {}, "detections": [], "detail": "cocotb wrote no JUnit report"}, "cocotb wrote no JUnit report"),
            ("differs before the stall", clean_results(control_run, plan, transfers=before_stall), "differ from the model before the stall"),
            (
                "missing transfer just before the stall",
                clean_results(control_run, plan, transfers=missing_before_stall),
                f"differ from the model before the stall (cycle {stall[0] - 1} < {stall[0]})",
            ),
            ("words shifted, none lost", clean_results(control_run, plan, transfers=shifted), "none missing"),
            ("stall not applied", clean_results(control_run, plan, low=0), "saw data_ready low on 0 fed cycles"),
            ("stall too short", clean_results(control_run, plan, low=100), "saw data_ready low on 100 fed cycles"),
            ("bench case failed", clean_results(control_run, plan, case={"result": "fail", "message": "x"}), f"{tp.BENCH_CASE} fail: x"),
            (
                "assertion recorded",
                lambda r, run, p: {**r, "detections": [{"case": tp.BENCH_CASE, "check": "clock_period", "detail": ""}]},
                "assertions recorded: clock_period",
            ),
            (
                "built for another period",
                clean_results(
                    control_run, plan, settings={"half_period_ns": "12.5", "sample_words": plan.samples, "stall_at": stall[0], "stall_len": stall[1]}
                ),
                "built for a half period of 12.5 ns",
            ),
            ("fault latched", clean_results(control_run, plan, final={"fault": 1, "fault_src": 1, "trip_count": 0}), "ended with registers"),
        ):
            with self.subTest(label=label):
                report = self.run_throughput(FakeSimulator(control=results))
                self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                control = check(report, "throughput_negative_control")
                self.assertFalse(control["pass"])
                self.assertIn(f"stall of {stall[1]} cycles from cycle {stall[0]}: NOT caught", control["detail"])
                self.assertIn(needle, control["detail"])
                self.assertFalse(report["negative_control"]["caught"])

    def test_a_control_whose_words_are_only_delayed_past_the_window_is_caught(self):
        """Delays can move some words out of the counting window."""
        plan = self.plan
        stall = tp.control_stall(plan)
        report = self.run_throughput(FakeSimulator())
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["negative_control"]["missing"], sum(c + stall[1] > plan.window_end for c, _ in plan.transfers if c >= stall[0]))

    def test_an_edited_netlist_refuses_the_run_before_any_simulator_starts(self):
        sim = FakeSimulator()
        with tempfile.TemporaryDirectory() as scratch:
            root = copy_tree(Path(scratch))
            path = root / gl.NETLIST
            path.write_text(path.read_text(encoding="utf-8") + "\n")
            report = tp.run_throughput(
                self.root / "build", root=root, env=self.env, which=FOUND, cocotb=lambda: True, run=fake_run, run_bench=sim, blocks=SMALL
            )
        self.assertEqual((report["status"], report["exit"]), ("refused", 3))
        self.assertEqual([c["name"] for c in report["checks"]], ["netlist_bound_to_record"])
        self.assertIn("is not the netlist_sha256", check(report, "netlist_bound_to_record")["detail"])
        self.assertEqual(sim.runs, [])
        self.assertNotIn("runs", report)

    def test_a_pdk_of_another_release_refuses_the_run(self):
        fake_pdk(self.root / "other", release="0.4.0")
        sim = FakeSimulator()
        report = self.run_throughput(sim, env={"PDK_ROOT": str(self.root / "other" / "pdk")})
        self.assertEqual((report["status"], report["exit"]), ("refused", 3))
        self.assertIn("is not the pinned", check(report, "pdk_pinned_release")["detail"])
        self.assertEqual(sim.runs, [])

    def test_a_missing_cell_model_refuses_the_run(self):
        (Path(self.env["PDK_ROOT"]) / gl.PDK_VARIANT / "libs.ref" / gl.CELL_LIBRARY / "verilog" / gl.CELL_MODELS[0]).unlink()
        sim = FakeSimulator()
        report = self.run_throughput(sim)
        self.assertEqual((report["status"], report["exit"]), ("refused", 3))
        self.assertIn("cell model not found", check(report, "cell_models_found")["detail"])
        self.assertEqual(sim.runs, [])

    def test_missing_tools_or_pdk_skip_the_run_without_touching_the_simulator(self):
        sim = FakeSimulator()
        report = self.run_throughput(sim, which=lambda name: None if name == "vvp" else FOUND(name))
        self.assertEqual((report["status"], report["exit"]), ("skipped", 0))
        self.assertIn("vvp not found on PATH", report["skip_reason"])
        report = self.run_throughput(sim, env={}, which=lambda name: None if name == "klt" else FOUND(name))
        self.assertEqual((report["status"], report["exit"]), ("skipped", 0))
        self.assertIn("IHP-Open-PDK not found", report["skip_reason"])
        report = self.run_throughput(sim, cocotb=lambda: False)
        self.assertIn("cocotb Python package is not importable", report["skip_reason"])
        self.assertEqual(sim.runs, [])
        self.assertEqual(tp.format_report(report).splitlines()[-1], "RESULT: SKIPPED")

    def test_require_tools_turns_a_skip_into_a_failure(self):
        skipped = {"status": "skipped", "exit": 0, "skip_reason": "IHP-Open-PDK not found", "checks": []}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(tp, "run_throughput", return_value=dict(skipped)):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(tp.main(["--require-tools", "--json"]), 1)
                self.assertEqual(tp.main(["--json"]), 0)
        self.assertIn("FAIL (--require-tools): IHP-Open-PDK not found", err.getvalue())
        self.assertIn('"status": "skipped"', out.getvalue())

    def test_the_transfer_log_and_the_settings_line_are_parsed(self):
        with tempfile.TemporaryDirectory() as scratch:
            log = Path(scratch) / "transfers.txt"
            log.write_text("1204 d19870f3\n1332 b691d3fa\n")
            self.assertEqual(tp.parse_transfers(log), [(1204, 0xD19870F3), (1332, 0xB691D3FA)])
            log.write_text("1204 d19870f3\n1332 b691d3g\n")
            with self.assertRaisesRegex(ValueError, r"transfers.txt:2: malformed transfer line '1332 b691d3g'"):
                tp.parse_transfers(log)
            log.write_text("1332 b691d3fa\n1204 d19870f3\n")
            with self.assertRaisesRegex(ValueError, r"transfers.txt:2: transfer cycles must strictly increase"):
                tp.parse_transfers(log)
            sim = Path(scratch) / "simulator.log"
            sim.write_text(
                "trng_throughput_bench: half_period_ns 12.5 sample_words 1001269 stall_at 501237 stall_len 4000\n"
                "0.00ns INFO cocotb Running\n"
            )
            self.assertEqual(tp.bench_settings(sim), {"half_period_ns": "12.5", "sample_words": 1001269, "stall_at": 501237, "stall_len": 4000})
            sim.write_text("0.00ns INFO cocotb Running\n")
            self.assertIsNone(tp.bench_settings(sim))
            self.assertIsNone(tp.bench_settings(Path(scratch) / "absent.log"))

    def test_main_records_only_a_run_that_ran_and_never_into_records_itself(self):
        report = {"status": "pass", "exit": 0, "checks": [], "netlist": {"sha256": "1" * 64}, "started_utc": "2026-12-22T00:00:00+00:00"}
        with tempfile.TemporaryDirectory() as scratch:
            out = io.StringIO()
            with mock.patch.object(tp, "run_throughput", return_value=dict(report)):
                with contextlib.redirect_stdout(out):
                    code = tp.main(["--record", scratch])
            self.assertEqual(code, 0)
            records = list(Path(scratch).glob("*.json"))
            self.assertEqual([record.name for record in records], ["20261222-000000-11111111.json"])
            self.assertIn("record: ", out.getvalue())
            with self.assertRaises(FileExistsError):
                tp.write_record(Path(scratch), report)
            with self.assertRaisesRegex(ValueError, "goes in a subdirectory"):
                tp.write_record(VERIFICATION_DIR / "records", report)
            for status, exit_code in (("skipped", 0), ("refused", 3)):
                patched = mock.patch.object(tp, "run_throughput", return_value={**report, "status": status, "exit": exit_code})
                with self.subTest(status=status), patched:
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(tp.main(["--record", scratch]), exit_code)
                    self.assertEqual(len(list(Path(scratch).glob("*.json"))), 1)


class RecordTests(unittest.TestCase):
    def test_the_committed_record_is_a_passed_count_of_the_committed_netlist(self):
        path, record = latest_record()
        self.assertEqual(tp.record_problems(record), [])
        self.assertEqual(record["netlist"]["sha256"], gl.sha256_file(REPO_ROOT / gl.NETLIST))
        self.assertIn(path.name, (REPO_ROOT / "flow" / "README.md").read_text(encoding="utf-8"))
        self.assertIn(path.name, (VERIFICATION_DIR / "README.md").read_text(encoding="utf-8"))
        self.assertEqual(path.name.split("-", 2)[2], record["netlist"]["sha256"][:8] + ".json")
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("_build", text)
        self.assertNotIn('"logs"', text)
        self.assertEqual((record["window"]["blocks"], record["window"]["sample_periods"]), (7813, 1_000_064))
        self.assertEqual(record["parameters"]["C_LIVE"], [1076, 1076, 1076])
        for key, mbit in (("125", 2.0), ("25", 10.0)):
            entry = record["runs"][key]
            self.assertEqual((entry["accepted"], entry["expected"], entry["rate"]["mbit_s"]), (7813, 7813, mbit))
            self.assertEqual(entry["rate"]["meets_floor"], True)
        self.assertEqual(record["runs"]["25"]["rate"]["meets_stretch"], True)
        self.assertTrue(record["negative_control"]["caught"])
        self.assertEqual(record["negative_control"]["first_cycle"], 501_300)
        self.assertEqual(record["pdk"]["release"], json.loads((REPO_ROOT / gl.SIM_TOOLCHAIN).read_text())["pdk_version"])
        for source in record["bench"]["sources"]:
            self.assertEqual(source["sha256"], gl.sha256_file(REPO_ROOT / source["path"]), source["path"])

    def test_the_record_and_the_flow_readme_say_what_the_count_is_not(self):
        _, record = latest_record()
        reading = " ".join(record["reading"])
        for needle in ("zero-delay functional count at N = 3", "nothing about timing at 40 MHz", "not met by this record", "f_s,max from RAW-TAP"):
            self.assertIn(needle, reading)
        flow = (REPO_ROOT / "flow" / "README.md").read_text(encoding="utf-8")
        for needle in ("zero-delay", "N = 3", "40 MHz", "f_s,max", "RAW-TAP", "not met"):
            self.assertIn(needle, flow)

    def test_a_record_with_a_gap_is_not_clean(self):
        _, record = latest_record()
        self.assertEqual(tp.record_problems(record), [])

        def flunk_check(r):
            r["checks"][0]["pass"] = False

        for mutate, needle in (
            (lambda r: r.update(status="fail", exit=1), "status/exit"),
            (lambda r: r["netlist"].update(sha256="0" * 64), "is not the committed"),
            (lambda r: r["netlist"].update(recorded_sha256="0" * 64), "differs from the simulated"),
            (lambda r: r["netlist"].update(flops_reset_by="clk"), "flops_reset_by"),
            (lambda r: r["cell_models"].pop(), "cell_models"),
            (lambda r: r["cell_models"][0].update(sha256="abc"), "sha256"),
            (lambda r: r["tools"].update(cocotb=None), "tools.cocotb"),
            (lambda r: r["bench"]["sources"][0].update(sha256="0" * 64), "bench.sources are"),
            (lambda r: r["bench"].update(simulation="SDF-annotated"), "SDF-annotated"),
            (lambda r: r["parameters"].update(C_LIVE=[1076, 639, 87]), "parameters"),
            (lambda r: r["pdk"].update(release="0.4.0"), "pdk release"),
            (lambda r: r["window"].update(blocks=64), "64 blocks"),
            (lambda r: r["window"].update(sample_periods=999_936), "sample_periods is"),
            (lambda r: r["window"].update(first_cycle=r["window"]["first_cycle"] + 1), "do not follow the first word"),
            (lambda r: r["startup"].update(first_word_cycle="1204"), "first_word_cycle"),
            (lambda r: r["window"].update(sample_periods=True), "sample_periods is"),
            (lambda r: r["negative_control"].update(stall_at="501237"), "before its stall"),
            (lambda r: r["stream"].update(samples=1), "stream is"),
            (lambda r: r["stream"].pop("vectors_sha256"), "stream is"),
            (lambda r: r["model"].update(accepted_in_window=7812), "model is"),
            (lambda r: r["runs"].pop("25"), "runs are"),
            (lambda r: r["runs"]["125"].update(accepted=7812), "accepted 7812"),
            (lambda r: r["runs"]["125"].update(transfers=7813), "7813 transfers"),
            (lambda r: r["runs"]["125"].update(accepted_handshakes=7813), "7813 accepted handshakes"),
            (lambda r: r["runs"]["25"].update(period_measured_ns=125), "measured period is 125 ns, expected 25 ns"),
            (lambda r: r["runs"]["125"]["rate"].update(meets_floor=False), "rate is"),
            (lambda r: r["runs"]["125"].update(final={"fault": 1, "fault_src": 1, "trip_count": 0}), "final registers"),
            (lambda r: r["runs"]["125"].update(ready_cycles=1_001_268, data_ready_low_cycles=1), "data_ready"),
            (lambda r: r["runs"]["125"]["startup"].update(sample_periods=1204), "startup is"),
            (lambda r: r["negative_control"].update(caught=False), "not caught"),
            (lambda r: r["negative_control"].update(stall_len=100), "negative control is"),
            (lambda r: r["negative_control"].pop("missing"), "missing words"),
            (lambda r: r["negative_control"].update(accepted_handshakes=0), "negative control transfer log length"),
            (lambda r: r["negative_control"].update(first_cycle=1), "before its stall"),
            (lambda r: r["reading"].pop(0), "reading does not say"),
            (flunk_check, "did not pass"),
            (lambda r: r.update(schema="other"), "schema"),
        ):
            with self.subTest(needle=needle):
                mutated = json.loads(json.dumps(record))
                mutate(mutated)
                problems = tp.record_problems(mutated)
                self.assertTrue(any(needle in problem for problem in problems), problems)

    def test_the_throughput_record_is_not_read_as_a_gate_level_record(self):
        records = sorted((VERIFICATION_DIR / "records").glob("*.json"))
        self.assertTrue(records)
        self.assertEqual(tp.SCHEMA, "sg13g2-trng.throughput/1")
        self.assertEqual(gl.record_problems(json.loads(records[-1].read_text(encoding="utf-8"))), [])


class RealThroughputTests(unittest.TestCase):
    def test_the_throughput_bench_passes_on_this_host(self):
        """The real bench over a short window: the same three runs the
        record makes, on this host's Icarus, cocotb and PDK."""
        if not (shutil.which("iverilog") and shutil.which("vvp") and smoke.cocotb_available()):
            self.skipTest("Icarus Verilog or cocotb not installed: the throughput bench was not run")
        try:
            gl.resolve_pdk()
        except gl.GateSkipped as exc:
            self.skipTest(f"IHP-Open-PDK not installed: {exc.reason}")
        with tempfile.TemporaryDirectory() as scratch:
            report = tp.run_throughput(Path(scratch) / "build", blocks=SMALL)
        self.assertEqual(report["exit"], 0, json.dumps(report["checks"], indent=1))
        for entry in report["runs"].values():
            self.assertEqual(entry["period_measured_ns"], entry["period_ns"])
            self.assertEqual(entry["accepted_handshakes"], entry["transfers"])
            edges = entry["fed_cycles"] + 1 + tp.PERIOD_EDGES + 1
            self.assertLess(abs(entry["sim_time_ns"] - (edges * entry["period_ns"] + 2)), 0.5)
        self.assertEqual(report["compiler"]["other"], 0)
        self.assertGreater(report["compiler"]["ifnone_edge_sensitive_path"], 0)
        self.assertTrue(report["negative_control"]["caught"])
        control = report["negative_control"]
        self.assertEqual(control["accepted_handshakes"], control["transfers"])


if __name__ == "__main__":
    unittest.main()

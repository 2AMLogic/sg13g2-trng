#!/usr/bin/env python3
"""The harness's seeding path: ``runner``'s ``seed`` argument, what a seeded
point leaves in an evidence record, and the ``run`` guard that refuses to
record a statistical corner without one.

Hermetic: the simulator is a stand-in script that answers ``--version`` and
prints whatever ``print m_*`` lines a composed deck asks for, so deck
composition, the acknowledgement check, the draw-set capture and the CLI's
refusal and record are all exercised without ngspice or a PDK.  Two
tool-gated classes run the real ``ro-smoke`` mismatch point under the
installed ngspice against the fake PDK (``_fake_pdk.py``), and skip -- never
silently pass -- without it.  They are the acceptance test: two runs of the
mismatch point with the same recorded seed measure the same period, and two
records written with it digest the same draw set.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SIM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SIM_DIR))
sys.path.append(str(Path(__file__).resolve().parent))

import _fake_pdk  # noqa: E402

import harness.cli as cli  # noqa: E402
import harness.corners as corners  # noqa: E402
import harness.pdk as pdk_mod  # noqa: E402
import harness.runner as runner  # noqa: E402
import harness.sg13g2 as sg13g2  # noqa: E402
import harness.testbench as testbench  # noqa: E402

#: A stand-in ngspice.  ``FAKE_NGSPICE_SEED_MODE`` selects how it treats a
#: deck's ``.options seed=N seedinfo``: ``ack`` prints the acknowledgement and
#: an expanded listing (what ngspice does), ``silent`` prints neither,
#: ``ack-no-listing`` acknowledges but lists nothing.  Every call appends the
#: seed it saw to ``FAKE_NGSPICE_CALLS``, so a test can prove nothing ran.
_FAKE_NGSPICE = """#!/usr/bin/env python3
import os
import re
import sys

if sys.argv[1:2] == ["--version"]:
    print("** ngspice-47 : Circuit level simulation program")
    sys.exit(0)
deck = open(sys.argv[2]).read()
mode = os.environ.get("FAKE_NGSPICE_SEED_MODE", "ack")
seeded = re.search(r"^\\.options seed=(\\d+) seedinfo\\s*$", deck, re.M | re.I)
if seeded:
    with open(os.environ["FAKE_NGSPICE_CALLS"], "a") as log:
        log.write("seed=" + seeded.group(1) + "\\n")
    if mode in ("ack", "ack-no-listing"):
        print("Seed value for random number generator is set to " + seeded.group(1))
    if mode == "ack":
        print()
        print("\\t* stand-in deck")
        print()
        print("     3 : m1 1 2 0 0 nmod w=    3.497192011023497e-07")
        print("     4 : .model nmod nmos level=1")
        print("     5 : .end")
        print()
values = {"swing_v": "1.39", "vout_max_v": "1.31", "i_supply_a": "7e-05"}
for name in re.findall(r"^\\s*print m_(\\w+)\\s*$", deck, re.M):
    print(f"m_{name} = " + values.get(name, "1.0"))
"""

#: The device cards of the stand-in's expanded listing, and their digest.
FAKE_DRAW_SET = ("m1 1 2 0 0 nmod w=    3.497192011023497e-07",)
FAKE_DRAW_SET_SHA256 = hashlib.sha256("\n".join(FAKE_DRAW_SET).encode()).hexdigest()


def _fake_pdk_object(root: Path) -> pdk_mod.Pdk:
    variant = _fake_pdk.write_fake_pdk(root)
    return pdk_mod.Pdk(
        name="sg13g2",
        path=variant,
        variant=_fake_pdk.VARIANT,
        source="test",
        model_lib_rel=f"{_fake_pdk.MODELS}/cornerMOSlv.lib",
    )


def _sim_tree(root: Path, *, binds_fake_install: bool = False) -> Path:
    """A sim/ tree holding the real ``ro-smoke`` deck and fixture.

    With ``binds_fake_install`` its ``pdk.json`` names the fake PDK tree
    (``_fake_pdk.py``); otherwise it names no model library, so no install
    can be located through it.
    """
    sim = root / "sim"
    experiment = sim / "ro-smoke"
    deck = experiment / "deck"
    deck.mkdir(parents=True)
    for name in ("tb.json", "ro_smoke.sp"):
        shutil.copy(SIM_DIR / "ro-smoke" / "deck" / name, deck / name)
    shutil.copy(SIM_DIR / "ro-smoke" / "fixture.json", experiment / "fixture.json")
    config = {"name": "sg13g2", "default_variant": "x"}
    if binds_fake_install:
        config.update(
            default_variant=_fake_pdk.VARIANT,
            model_lib=f"{_fake_pdk.MODELS}/cornerMOSlv.lib",
            osdi=[],  # level-1 stand-ins: nothing for a real ngspice to pre_osdi
        )
    (sim / "pdk.json").write_text(json.dumps(config))
    (sim / "toolchain.json").write_text(
        json.dumps({"ngspice_min_major": 46, "python_min": "3.9"})
    )
    return sim


def _mismatch_point() -> corners.PvtPoint:
    sg13g2.register_corners()
    return corners.PvtPoint(corners.CORNERS["tt_mismatch"], 27.0, 1.2)


class FakeSimulator:
    """Puts the stand-in ngspice first on PATH for the duration of a test."""

    def __init__(self, root: Path) -> None:
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir(parents=True)
        path = self.bin_dir / "ngspice"
        path.write_text(_FAKE_NGSPICE)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.calls = root / "calls.txt"
        self._stack = contextlib.ExitStack()

    def __enter__(self) -> FakeSimulator:
        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "PATH": str(self.bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                    "FAKE_NGSPICE_CALLS": str(self.calls),
                },
            )
        )
        return self

    def __exit__(self, *exc) -> None:
        self._stack.close()

    def set_mode(self, mode: str) -> None:
        """How the stand-in treats a deck's seed from here on (see _FAKE_NGSPICE)."""
        self._stack.enter_context(
            mock.patch.dict(os.environ, {"FAKE_NGSPICE_SEED_MODE": mode})
        )

    def seeds_seen(self) -> list[str]:
        return self.calls.read_text().split() if self.calls.exists() else []


def hand_built_testbench(tmp: Path) -> testbench.Testbench:
    """A minimal testbench: no PDK lines are needed, the stand-in ignores them."""
    netlist = tmp / "dut.sp"
    netlist.write_text("V1 1 0 1\nR1 1 0 1k\n")
    return testbench.Testbench(
        directory=tmp,
        name="draw-probe",
        netlist=netlist,
        analyses=("op",),
        measure={"v1": "v(1)"},
    )


class ValidateSeedTests(unittest.TestCase):
    def test_none_leaves_the_run_unseeded(self):
        self.assertIsNone(runner.validate_seed(None))

    def test_an_integer_in_ngspice_range_is_returned(self):
        for seed in (1, 42, 2**31 - 1):
            with self.subTest(seed=seed):
                self.assertEqual(runner.validate_seed(seed), seed)

    def test_everything_else_is_refused_by_value(self):
        for seed in (0, -1, 2**31, True, 3.0, "42"):
            with self.subTest(seed=seed):
                with self.assertRaisesRegex(ValueError, repr(seed)):
                    runner.validate_seed(seed)


class SeededDeckTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tb = hand_built_testbench(self.root)
        self.pdk = _fake_pdk_object(self.root / "pdk")
        self.point = _mismatch_point()

    def deck(self, **kwargs) -> str:
        return runner.compose_deck(self.tb, self.pdk, self.point, **kwargs)

    def test_an_unseeded_deck_carries_no_seed_and_no_listing(self):
        deck = self.deck()
        self.assertNotIn("seed", deck)
        self.assertNotIn("listing", deck)

    def test_a_seeded_deck_carries_the_option_once_and_lists_the_expanded_deck(self):
        deck = self.deck(seed=42)
        self.assertEqual(deck.count(".options seed=42 seedinfo"), 1)
        lines = deck.splitlines()
        self.assertLess(
            lines.index(".options seed=42 seedinfo"), lines.index(".control")
        )
        self.assertLess(
            lines.index("listing e"), lines.index(f"  {self.tb.analyses[0]}")
        )

    def test_an_invalid_seed_is_refused_before_anything_is_composed(self):
        with self.assertRaises(ValueError):
            self.deck(seed=0)

    def test_a_manifest_seed_option_competes_with_the_harness_seed(self):
        for option in ("seed=7", "seed=7 seedinfo", "SEED=7"):
            with self.subTest(option=option):
                self.tb.options = (option,)
                with self.assertRaisesRegex(ValueError, "seed"):
                    self.deck(seed=42)

    def test_a_manifest_option_that_only_mentions_seedinfo_is_not_a_competing_seed(
        self,
    ):
        self.tb.options = ("seedinfo",)
        self.assertIn(".options seed=42 seedinfo", self.deck(seed=42))

    def test_the_seed_convention_names_the_mechanism_and_the_seed(self):
        text = runner.seed_convention(42)
        self.assertIn(".options seed=42 seedinfo", text)
        self.assertIn("agauss", text)


class LogParsingTests(unittest.TestCase):
    ACK = "Seed value for random number generator is set to 42\n"

    def test_the_acknowledgement_line_must_name_the_seed(self):
        self.assertTrue(runner.seed_acknowledged("x\n" + self.ACK, 42))
        self.assertFalse(runner.seed_acknowledged("x\n" + self.ACK, 43))
        self.assertFalse(runner.seed_acknowledged("x\n", 42))

    def test_device_cards_are_kept_and_directives_dropped(self):
        log = (
            "Circuit: * probe\n\n"
            "\t* probe\n\n"
            "     3 : m1 1 2 0 0 nmod w=    3.5e-07\n"
            "     4 : .model nmod nmos level=1\n"
            "     5 : v1 1 0 dc    1.0e+00\n"
            "     6 : .end\n"
            "m_v1 = 1.0\n"
            "ngspice-47 done\n"
        )
        self.assertEqual(
            runner.expanded_devices(log),
            ("m1 1 2 0 0 nmod w=    3.5e-07", "v1 1 0 dc    1.0e+00"),
        )

    def test_nothing_before_the_listing_or_after_end_is_a_device(self):
        log = "Reference value :  5.0e-08\n\n     3 : .options seed=42\n     4 : .end\n"
        self.assertEqual(runner.expanded_devices(log), ())

    def test_a_log_without_a_listing_has_no_devices(self):
        self.assertEqual(runner.expanded_devices("m_v1 = 1.0\n"), ())


class StandInPointTests(unittest.TestCase):
    """``run_point`` under the stand-in simulator: what makes a seeded point ok."""

    def setUp(self) -> None:
        if not shutil.which("python3"):
            self.skipTest("python3 not installed: the stand-in simulator cannot run")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tb = hand_built_testbench(self.root)
        self.pdk = _fake_pdk_object(self.root / "pdk")
        self.sim = FakeSimulator(self.root)
        self.sim.__enter__()
        self.addCleanup(self.sim.__exit__, None, None, None)
        self.point = _mismatch_point()

    def run_point(self, workdir: str, **kwargs) -> runner.PointResult:
        return runner.run_point(
            self.tb, self.pdk, self.point, self.root / workdir, **kwargs
        )

    def test_an_acknowledged_seed_with_a_listing_is_recorded_on_the_point(self):
        result = self.run_point("ok", seed=42)
        self.assertEqual(result.status, "ok", result.message)
        self.assertEqual(result.seed, 42)
        self.assertEqual(result.draw_set, FAKE_DRAW_SET)
        self.assertEqual(result.draw_set_sha256, FAKE_DRAW_SET_SHA256)
        record = result.as_dict()
        self.assertEqual(record["seed"], 42)
        self.assertEqual(record["draw_set_sha256"], FAKE_DRAW_SET_SHA256)
        self.assertEqual(record["draw_set_devices"], 1)

    def test_an_unseeded_point_records_no_seed(self):
        record = self.run_point("unseeded").as_dict()
        self.assertNotIn("seed", record)
        self.assertNotIn("draw_set_sha256", record)
        self.assertEqual(self.sim.seeds_seen(), [])

    def test_a_seed_the_simulator_did_not_acknowledge_fails_the_point(self):
        self.sim.set_mode("silent")
        result = self.run_point("silent", seed=42)
        self.assertEqual(result.status, "failed")
        self.assertIn("did not acknowledge seed 42", result.message)
        self.assertEqual(result.seed, 42)
        self.assertEqual(result.draw_set, ())

    def test_an_acknowledged_seed_without_a_listing_fails_the_point(self):
        self.sim.set_mode("ack-no-listing")
        result = self.run_point("unlisted", seed=42)
        self.assertEqual(result.status, "failed")
        self.assertIn("listing e", result.message)

    def test_an_invalid_seed_is_refused_before_the_deck_is_written(self):
        with self.assertRaises(ValueError):
            self.run_point("bad", seed=2**31)
        self.assertFalse((self.root / "bad").exists())


class RealNgspiceSeedingTests(unittest.TestCase):
    """The real ``ro-smoke`` ``tt_mismatch`` point under ngspice, fake PDK."""

    #: ``sim/ro-smoke/fixture.json``'s crossing level for the period estimate.
    THRESHOLD_V = 0.6

    @classmethod
    def setUpClass(cls) -> None:
        if not shutil.which("ngspice"):
            raise unittest.SkipTest(
                "ngspice not installed: the seeded mismatch point was not simulated"
            )
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.variant = _fake_pdk.write_fake_pdk(cls.root / "pdk")
        cls.sim = _sim_tree(cls.root / "tree", binds_fake_install=True)
        sg13g2.register_corners()
        with _fake_pdk.env(cls.variant):
            tb = testbench.load(cls.sim / "ro-smoke" / "deck")
            pdk = sg13g2.find_sg13g2_pdk(cls.sim)
            # The five simulated points every test reads: seed 7 twice, seed 8
            # once, and unseeded twice.
            cls.runs = {}
            for name, seed in (
                ("seed7-a", 7),
                ("seed7-b", 7),
                ("seed8", 8),
                ("unseeded-a", None),
                ("unseeded-b", None),
            ):
                cls.runs[name] = runner.run_point(
                    tb,
                    pdk,
                    _mismatch_point(),
                    cls.root / "runs" / name,
                    num_threads=1,
                    extra_subckts=sg13g2.osdi_prelude,
                    seed=seed,
                )

    def period_s(self, result: runner.PointResult) -> float:
        from harness import entropy

        edges = entropy.edge_times_from_wrdata(
            result.log_path.parent / "ro_out.txt", self.THRESHOLD_V
        )
        return entropy.jitter_variance(edges).mean_period_s

    def test_the_same_seed_redraws_the_same_mismatch_point(self):
        first, again = self.runs["seed7-a"], self.runs["seed7-b"]
        for result in (first, again):
            self.assertEqual(result.status, "ok", result.message)
            self.assertEqual(result.seed, 7)
            self.assertTrue(result.draw_set_sha256)
            self.assertEqual(result.draw_set_devices, 11)  # 10 stand-in FETs and Vvdd
        self.assertEqual(first.measurements, again.measurements)
        self.assertEqual(self.period_s(first), self.period_s(again))
        self.assertEqual(first.draw_set, again.draw_set)
        self.assertIn(
            "Seed value for random number generator is set to 7",
            first.log_path.read_text(),
        )

    def test_another_seed_draws_another_point(self):
        seven, eight = self.runs["seed7-a"], self.runs["seed8"]
        self.assertEqual((seven.status, eight.status), ("ok", "ok"))
        self.assertNotEqual(seven.draw_set_sha256, eight.draw_set_sha256)
        self.assertNotEqual(seven.measurements, eight.measurements)
        self.assertNotEqual(self.period_s(seven), self.period_s(eight))

    def test_an_unseeded_point_is_not_reproducible(self):
        first, again = self.runs["unseeded-a"], self.runs["unseeded-b"]
        self.assertEqual((first.status, again.status), ("ok", "ok"))
        for result in (first, again):
            self.assertIsNone(result.seed)
            self.assertEqual(result.draw_set, ())
            self.assertNotIn("Seed value", result.log_path.read_text())
        self.assertNotEqual(
            self.period_s(first), self.period_s(again), "two unseeded runs drew alike"
        )


def _recordable_tree(root: Path) -> tuple[Path, Path]:
    """A sim/ tree the generic CLI can record from, bound to the fake PDK.

    The real ``ro-smoke`` deck becomes the experiment ``ring`` (under
    ``testbench/``, where ``cli``'s ``load()`` looks) with a single supply,
    so one recorded run is one point.
    """
    sim = _sim_tree(root / "tree")
    experiment = sim / "ring"
    experiment.mkdir()
    shutil.move(str(sim / "ro-smoke" / "deck"), experiment / "testbench")
    manifest = json.loads((experiment / "testbench" / "tb.json").read_text())
    manifest["supply_tolerance"] = 0.0
    (experiment / "testbench" / "tb.json").write_text(json.dumps(manifest))
    variant = _fake_pdk.write_fake_pdk(root / "pdk")
    (sim / "pdk.json").write_text(
        json.dumps(
            {
                "name": "sg13g2",
                "default_variant": _fake_pdk.VARIANT,
                "model_lib": f"{_fake_pdk.MODELS}/cornerMOSlv.lib",
                "osdi": [],  # level-1 stand-ins need no OSDI model
            }
        )
    )
    return sim, variant


class RecordedRunTests(unittest.TestCase):
    """``cli run`` against the stand-in: the seed guard and the record."""

    def setUp(self) -> None:
        sg13g2.register_corners()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sim, self.variant = _recordable_tree(self.root)
        self.fake = FakeSimulator(self.root)
        self.fake.__enter__()
        self.addCleanup(self.fake.__exit__, None, None, None)
        patcher = mock.patch.object(cli, "SIM_DIR", self.sim)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            _fake_pdk.env(self.variant),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(
                [
                    "run",
                    str(self.sim / "ring"),
                    "--workdir",
                    str(self.root / "scratch"),
                    *args,
                ]
            )
        return code, out.getvalue(), err.getvalue()

    def records(self) -> list[str]:
        directory = self.sim / "ring" / "records"
        return sorted(p.read_text() for p in directory.glob("*.md"))

    def test_a_recorded_statistical_run_without_a_seed_is_refused(self):
        code, _, err = self.run_cli(
            "--corners", "tt_mismatch", "--subset-reason", "test"
        )
        self.assertEqual(code, 2)
        self.assertIn("tt_mismatch", err)
        self.assertIn("--seed", err)
        self.assertEqual(self.records(), [])
        self.assertFalse((self.sim / "ring" / "corners").exists())
        self.assertEqual(self.fake.seeds_seen(), [])

    def test_a_recorded_statistical_run_carries_its_seed_into_the_record(self):
        code, out, err = self.run_cli(
            "--corners", "tt_mismatch", "--seed", "42", "--subset-reason", "test"
        )
        self.assertEqual(code, 0, out + err)
        (record,) = self.records()
        self.assertIn("**Statistical convention**: ", record)
        self.assertIn(".options seed=42 seedinfo", record)
        self.assertRegex(
            record,
            r"`tt_mismatch_27c_1\.20v` ok \(seed 42, draw set sha256 "
            + FAKE_DRAW_SET_SHA256
            + r", 1 device\)",
        )
        bundle = next((self.sim / "ring" / "corners").iterdir())
        deck = (bundle / "tt_mismatch_27c_1.20v.spice").read_text()
        log = (bundle / "tt_mismatch_27c_1.20v.log").read_text()
        self.assertIn(".options seed=42 seedinfo", deck)
        self.assertIn("listing e", deck)
        self.assertIn("Seed value for random number generator is set to 42", log)
        self.assertEqual(self.fake.seeds_seen(), ["seed=42"])

    def test_a_manifest_seed_option_is_refused_before_anything_runs(self):
        manifest = self.sim / "ring" / "testbench" / "tb.json"
        data = json.loads(manifest.read_text())
        data["options"] = data.get("options", []) + ["seed=7"]
        manifest.write_text(json.dumps(data))
        code, _, err = self.run_cli(
            "--corners", "tt_mismatch", "--seed", "42", "--subset-reason", "test"
        )
        self.assertEqual(code, 2)
        self.assertIn("'seed=7' set a seed", err)
        self.assertEqual(self.records(), [])
        self.assertFalse((self.sim / "ring" / "corners").exists())
        self.assertEqual(self.fake.seeds_seen(), [])

    def test_a_seed_the_simulator_ignored_fails_the_recorded_run(self):
        self.fake.set_mode("silent")
        code, _, _ = self.run_cli(
            "--corners", "tt_mismatch", "--seed", "42", "--subset-reason", "test"
        )
        self.assertEqual(code, 1)
        (record,) = self.records()
        self.assertIn("**Status**: error", record)
        self.assertIn("did not acknowledge seed 42", record)

    def test_a_disposable_statistical_run_needs_no_seed(self):
        code, out, err = self.run_cli("--corners", "tt_mismatch", "--no-write")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.records(), [])
        self.assertEqual(self.fake.seeds_seen(), [])

    def test_a_recorded_run_of_plain_corners_needs_no_seed(self):
        code, out, err = self.run_cli("--corners", "tt", "--subset-reason", "test")
        self.assertEqual(code, 0, out + err)
        (record,) = self.records()
        self.assertNotIn("Statistical convention", record)
        self.assertNotRegex(record, r"\(seed ")

    def test_selftest_hands_the_seed_to_both_of_its_grids(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            _fake_pdk.env(self.variant),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(
                [
                    "selftest",
                    str(self.sim / "ring"),
                    "--workdir",
                    str(self.root / "scratch"),
                    "--corners",
                    "tt,ss",
                    "--seed",
                    "42",
                ]
            )
        # The stand-in measures the same value at every corner, so the
        # sensitivity verdict fails -- but both grids ran, every point seeded
        # (two corners at one supply, twice).
        self.assertEqual(code, 1)
        self.assertEqual(self.fake.seeds_seen(), ["seed=42"] * 4)
        self.assertEqual(self.records(), [])

    def test_an_out_of_range_seed_is_a_usage_error(self):
        with (
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as held,
        ):
            self.run_cli(
                "--corners", "tt_mismatch", "--seed", "0", "--subset-reason", "test"
            )
        self.assertEqual(held.exception.code, 2)
        self.assertEqual(self.fake.seeds_seen(), [])


class RecordedPairUnderNgspiceTests(unittest.TestCase):
    """Two recorded ``cli run``s of the mismatch corner under the installed
    ngspice (fake PDK): the acceptance test on the record path.  The same
    seed must give two records that measure the same values and digest the
    same draw set.
    """

    #: The point line's seed and draw-set part, as ``report`` renders it.
    POINT = re.compile(
        r"`tt_mismatch_27c_1\.20v` ok \(seed (\d+), draw set sha256 ([0-9a-f]{64})"
    )

    @classmethod
    def setUpClass(cls) -> None:
        if not shutil.which("ngspice"):
            raise unittest.SkipTest("ngspice not installed: no seeded run was recorded")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.root = Path(cls._tmp.name)
        sg13g2.register_corners()
        cls.sim, cls.variant = _recordable_tree(cls.root)
        cls.codes = []
        with mock.patch.object(cli, "SIM_DIR", cls.sim), _fake_pdk.env(cls.variant):
            for _ in range(2):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    cls.codes.append(
                        cli.main(
                            [
                                "run",
                                str(cls.sim / "ring"),
                                "--workdir",
                                str(cls.root / "scratch"),
                                "--corners",
                                "tt_mismatch",
                                "--seed",
                                "42",
                                "--subset-reason",
                                "test",
                                "--num-threads",
                                "1",
                            ]
                        )
                    )
                cls.last_output = out.getvalue() + err.getvalue()
        cls.records = sorted(
            path.read_text() for path in (cls.sim / "ring" / "records").glob("*.md")
        )

    def test_both_runs_passed_and_wrote_a_record(self):
        self.assertEqual(self.codes, [0, 0], self.last_output)
        self.assertEqual(len(self.records), 2)

    def test_the_records_state_the_seed_and_digest_the_same_draw_set(self):
        found = [self.POINT.search(record) for record in self.records]
        self.assertTrue(all(found), self.records)
        self.assertEqual(
            {(m.group(1), m.group(2)) for m in found}, {("42", found[0].group(2))}
        )
        for record in self.records:
            self.assertIn(".options seed=42 seedinfo", record)
            self.assertIn("Process: tt_mismatch (statistical)", record)

    def test_the_records_measure_the_same_values(self):
        def summary(record: str) -> list[str]:
            return [
                line
                for line in record.split("## Summary")[1]
                .split("## Environment")[0]
                .splitlines()
                if line.strip()
            ]

        self.assertEqual(summary(self.records[0]), summary(self.records[1]))

    def test_each_bundle_holds_the_acknowledged_seed_and_the_expanded_deck(self):
        for bundle in sorted((self.sim / "ring" / "corners").iterdir()):
            with self.subTest(bundle=bundle.name):
                deck = (bundle / "tt_mismatch_27c_1.20v.spice").read_text()
                log = (bundle / "tt_mismatch_27c_1.20v.log").read_text()
                self.assertIn(".options seed=42 seedinfo", deck)
                self.assertIn("listing e", deck)
                self.assertIn(
                    "Seed value for random number generator is set to 42", log
                )
                self.assertEqual(len(runner.expanded_devices(log)), 11)


if __name__ == "__main__":
    unittest.main()

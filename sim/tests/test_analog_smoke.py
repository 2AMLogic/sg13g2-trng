#!/usr/bin/env python3
"""Hermetic unit tests for ``sim/harness/smoke.py`` (the analog smoke runner).

No PDK install is needed.  The grader is driven through an injected
``run_point`` that writes synthetic waveforms, so every smoke check is
exercised on a passing waveform and on planted negative-control waveforms
(a jittery "noiseless" deck, a failed point, sections that do not switch).
The skip, drift and ``--require-pdk`` paths run against injected tool
lookups.  One end-to-end test composes and runs the real ``ro-smoke`` deck
with the fake PDK (``_fake_pdk.py``) under the installed ngspice, and skips
-- never silently passes -- when ngspice is absent.  The injected runner
answers the fixture seed the way a seeded ngspice does (the same draw set for
the same seed), and the replays that break the ``mismatch_seed_replays``
check are planted the same way: another period, another draw set, a failed
replay, a dropped seed.
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SIM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SIM_DIR))
sys.path.append(str(Path(__file__).resolve().parent))

import _fake_pdk  # noqa: E402
import harness.corners as corners  # noqa: E402
import harness.pdk as pdk_mod  # noqa: E402
import harness.runner as runner  # noqa: E402
import harness.sg13g2 as sg13g2  # noqa: E402
import harness.smoke as smoke  # noqa: E402

REAL_FIXTURE = SIM_DIR / smoke.EXPERIMENT / smoke.FIXTURE_FILENAME
SEED = json.loads(REAL_FIXTURE.read_text())["seed"]
PERIODS = {"tt": 320e-12, "ss": 390e-12, "tt_mismatch": 323e-12}
NGSPICE_OK = lambda: "ngspice-47"  # noqa: E731
OSDI_OK = lambda: (True, "pre_osdi command available")  # noqa: E731
FOUND = lambda name: f"/usr/bin/{name}"  # noqa: E731


def _edges(period_s: float, sigma_1_s: float = 0.0, n: int = 600):
    from harness import synthetic

    return synthetic.ring_edges(n, period_s, sigma_1_s)


def write_wave(
    path: Path, edges: list[float], low_v: float = 0.0, high_v: float = 1.2
) -> None:
    """A waveform whose rising crossings sit exactly on ``edges``."""
    span = 0.3 * (edges[1] - edges[0])
    rows = []
    for edge in edges:
        rows.append(f"{edge - span:.9e} {low_v:.3e}\n{edge + span:.9e} {high_v:.3e}\n")
    path.write_text("".join(rows))


def _dummy_pdk() -> sg13g2.Sg13g2Pdk:
    return sg13g2.Sg13g2Pdk(
        name="sg13g2",
        path=Path("/fake/ihp-sg13g2"),
        variant="ihp-sg13g2",
        source="test",
        model_lib_rel="libs.tech/ngspice/models/cornerMOSlv.lib",
        release="0.3.0",
        osdi_names=(),
    )


def _same_draws(point, seed, call: int) -> tuple[str, ...]:
    """The draw set of a seeded point: the same cards for the same seed."""
    return (f"{point.corner.name} drawn with seed {seed}",)


def fake_run_point(
    periods=PERIODS,
    *,
    sigma: dict | None = None,
    fail: tuple[str, ...] = (),
    jitter_override=None,
    draws=_same_draws,
):
    """A ``run_point`` that writes the synthetic waveform each corner is told to have.

    It answers the ``seed`` it is given the way a seeded ngspice does: the
    result carries the seed and a draw set from ``draws(point, seed, call)``,
    ``call`` counting from the first point of the stage.
    """

    calls = 0

    def run(tb, pdk, point, workdir, **kwargs):
        nonlocal calls
        calls += 1
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        if point.corner.name in fail:
            return runner.PointResult(
                point=point, status="failed", message="ngspice exit 1"
            )
        sigma_1 = (sigma or {}).get(point.corner.name, 0.0)
        edges = _edges(periods[point.corner.name], sigma_1)
        if jitter_override:
            edges = jitter_override(point.corner.name, edges)
        write_wave(workdir / "ro_out.txt", edges)
        seed = kwargs.get("seed")
        return runner.PointResult(
            point=point,
            status="ok",
            measurements={"swing_v": 1.39, "vout_max_v": 1.31, "i_supply_a": 7e-5},
            seed=seed,
            draw_set=draws(point, seed, calls),
        )

    return run


def _sim_tree(
    root: Path, *, fixture_edits=None, pins=None, binds_fake_install: bool = False
) -> Path:
    """A sim/ tree holding only what the smoke reads, copied from the real one."""
    sim = root / "sim"
    experiment = sim / smoke.EXPERIMENT
    (experiment / "deck").mkdir(parents=True)
    for name in ("tb.json", "ro_smoke.sp"):
        shutil.copy(
            SIM_DIR / smoke.EXPERIMENT / "deck" / name,
            experiment / "deck" / name,
        )
    fixture = json.loads(REAL_FIXTURE.read_text())
    if fixture_edits:
        fixture_edits(fixture)
    (experiment / smoke.FIXTURE_FILENAME).write_text(json.dumps(fixture))
    pdk_config = {
        "name": "sg13g2",
        "default_variant": "no-such-variant",
        "model_lib": "x.lib",
        "osdi": [],
    }
    if binds_fake_install:
        pdk_config.update(
            default_variant=_fake_pdk.VARIANT,
            model_lib=f"{_fake_pdk.MODELS}/cornerMOSlv.lib",
        )
    (sim / "pdk.json").write_text(json.dumps(pdk_config))
    (sim / "toolchain.json").write_text(
        json.dumps(
            pins
            or {"pdk_version": "0.3.0", "ngspice_min_major": 1, "python_min": "3.9"}
        )
    )
    return sim


class SmokeCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sim = _sim_tree(self.root)

    def run_smoke(self, **overrides) -> dict:
        kwargs = dict(
            which=FOUND,
            pdk_finder=lambda sim_dir: _dummy_pdk(),
            osdi_support=OSDI_OK,
            ngspice_version=NGSPICE_OK,
            run_point=fake_run_point(),
        )
        kwargs.update(overrides)
        return smoke.run_smoke(self.sim, self.root / "scratch", **kwargs)

    @staticmethod
    def checks(report: dict) -> dict:
        return {c["name"]: c["pass"] for c in report["spice_stage"]["checks"]}


class SelfCheckTests(SmokeCase):
    def test_pdk_free_self_check_passes_on_the_committed_fixture(self):
        report = smoke.run_smoke(
            self.sim, self.root / "scratch", which=lambda name: None
        )
        self.assertTrue(all(item["pass"] for item in report["estimator_selfcheck"]))
        observed = {
            i["trace"].split(" (")[0]: i["observed"]
            for i in report["estimator_selfcheck"]
        }
        self.assertEqual(observed["white-jitter ring"], "pass")
        self.assertEqual(observed["zero-noise ring"], "fail")
        self.assertEqual(observed["injection-locked ring"], "fail")

    def test_a_floor_above_the_jittery_trace_fails_the_self_check(self):
        def raise_floor(fixture: dict) -> None:
            fixture["checks"]["jitter_floor_sigma_1_s"] = 1e-9

        sim = _sim_tree(self.root / "high", fixture_edits=raise_floor)
        report = smoke.run_smoke(sim, self.root / "scratch", which=lambda name: None)
        self.assertEqual((report["status"], report["exit"]), ("fail", 1))
        self.assertTrue(any(not i["pass"] for i in report["estimator_selfcheck"]))


class SkipTests(SmokeCase):
    def assertSkipped(self, report: dict, needle: str) -> None:
        self.assertEqual(report["spice_stage"]["status"], "skipped")
        self.assertIn(needle, report["spice_stage"]["reason"])
        self.assertEqual((report["status"], report["exit"]), ("pass", 0))

    def test_no_ngspice_skips_and_says_so(self):
        self.assertSkipped(
            self.run_smoke(which=lambda name: None), "ngspice not found on PATH"
        )

    def test_invalid_pdk_config_is_an_error_even_without_ngspice(self):
        (self.sim / "pdk.json").write_text("{invalid")
        for which in (FOUND, lambda name: None):
            with self.subTest(which=which):
                report = self.run_smoke(pdk_finder=sg13g2.find_sg13g2_pdk, which=which)
                self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                self.assertEqual(report["spice_stage"]["status"], "error")
                self.assertIn("not valid JSON", report["spice_stage"]["reason"])

    def test_invalid_osdi_and_toolchain_config_fail_on_a_pdk_free_host(self):
        for filename, invalid in (
            ("pdk.local.json", {"osdi": "models"}),
            ("toolchain.json", []),
        ):
            with self.subTest(filename=filename):
                path = self.sim / filename
                path.write_text(json.dumps(invalid))
                report = self.run_smoke(
                    pdk_finder=sg13g2.find_sg13g2_pdk, which=lambda name: None
                )
                self.assertEqual(
                    (report["exit"], report["spice_stage"]["status"]), (1, "error")
                )
                self.assertIn(
                    "osdi" if filename.startswith("pdk") else filename,
                    report["spice_stage"]["reason"],
                )
                path.unlink()

    def test_no_pdk_skips_and_says_so(self):
        def missing(sim_dir):
            raise pdk_mod.PdkNotFound(
                "Looked for sg13g2 variant 'ihp-sg13g2' in: nowhere"
            )

        self.assertSkipped(
            self.run_smoke(pdk_finder=missing), "sg13g2 install was not located"
        )

    def test_ngspice_without_osdi_skips_and_says_so(self):
        self.assertSkipped(
            self.run_smoke(
                osdi_support=lambda: (
                    False,
                    "pre_osdi: no such command available in ngspice",
                )
            ),
            "no pre_osdi command",
        )

    def test_missing_osdi_model_skips_and_says_so(self):
        pdk = sg13g2.Sg13g2Pdk(
            name="sg13g2",
            path=Path("/fake/ihp-sg13g2"),
            variant="ihp-sg13g2",
            source="test",
            model_lib_rel="x.lib",
            release="0.3.0",
            osdi_names=("psp103.osdi",),
        )
        self.assertSkipped(
            self.run_smoke(pdk_finder=lambda sim_dir: pdk),
            "lacks OSDI model(s) psp103.osdi",
        )

    def test_require_pdk_turns_a_skip_into_a_failure(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = smoke.main(
                [
                    "--sim-dir",
                    str(self.sim),
                    "--workdir",
                    str(self.root / "scratch"),
                    "--require-pdk",
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("FAIL (--require-pdk)", err.getvalue())
        self.assertIn("SKIP:", out.getvalue())

    def test_a_skip_without_require_pdk_exits_zero(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = smoke.main(
                ["--sim-dir", str(self.sim), "--workdir", str(self.root / "scratch")]
            )
        self.assertEqual(code, 0)
        self.assertIn("RESULT: PASS", out.getvalue())

    def test_the_spice_stage_declares_its_explicit_local_backend(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = smoke.main(
                [
                    "--sim-dir",
                    str(self.sim),
                    "--workdir",
                    str(self.root / "scratch"),
                    "--backend",
                    "local",
                ]
            )
        self.assertEqual(code, 0)
        self.assertIn(
            "backend: local (one ngspice -b per fixture point)", out.getvalue()
        )

    def test_a_batch_backend_is_a_usage_error_for_the_smoke(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            smoke.main(["--sim-dir", str(self.sim), "--backend", "batch"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("invalid choice: 'batch'", err.getvalue())


class ToolchainDriftTests(SmokeCase):
    def test_drift_refuses_to_simulate_with_exit_3(self):
        sim = _sim_tree(
            self.root / "drift",
            pins={"pdk_version": "9.9.9", "ngspice_min_major": 1, "python_min": "3.9"},
        )
        ran = []
        report = smoke.run_smoke(
            sim,
            self.root / "scratch",
            which=FOUND,
            pdk_finder=lambda s: _dummy_pdk(),
            osdi_support=OSDI_OK,
            ngspice_version=NGSPICE_OK,
            run_point=lambda *a, **k: ran.append(a),
        )
        self.assertEqual(
            (report["exit"], report["spice_stage"]["status"]), (3, "drift")
        )
        self.assertIn("pdk", report["spice_stage"]["reason"])
        self.assertEqual(ran, [])

    def test_allowed_drift_is_recorded_and_runs(self):
        sim = _sim_tree(
            self.root / "drift",
            pins={"pdk_version": "9.9.9", "ngspice_min_major": 1, "python_min": "3.9"},
        )
        report = smoke.run_smoke(
            sim,
            self.root / "scratch",
            allow_toolchain_drift=True,
            which=FOUND,
            pdk_finder=lambda s: _dummy_pdk(),
            osdi_support=OSDI_OK,
            ngspice_version=NGSPICE_OK,
            run_point=fake_run_point(),
        )
        self.assertEqual(report["exit"], 0)
        self.assertTrue(report["toolchain"]["drift_allowed"])
        self.assertEqual(len(report["toolchain"]["drift"]), 1)


class GradingTests(SmokeCase):
    def test_noiseless_passing_waveforms_pass_every_check(self):
        report = self.run_smoke()
        self.assertEqual((report["status"], report["exit"]), ("pass", 0))
        checks = self.checks(report)
        self.assertEqual(
            sorted(checks),
            [
                "corner_section_effect",
                "mismatch_include_effect",
                "mismatch_seed_replays",
                "noiseless_below_jitter_floor",
                "noiseless_fails_entropy_grade",
                "points_ok",
            ],
        )
        self.assertTrue(all(checks.values()), checks)

    def test_the_report_names_the_local_backend_and_refuses_another(self):
        self.assertEqual(self.run_smoke()["backend"], "local")
        with self.assertRaisesRegex(ValueError, "local"):
            self.run_smoke(backend="batch")

    def test_each_jittery_deck_fails_the_noiseless_controls(self):
        for corner in PERIODS:
            with self.subTest(corner=corner):
                report = self.run_smoke(run_point=fake_run_point(sigma={corner: 3e-12}))
                checks = self.checks(report)
                self.assertEqual((report["status"], report["exit"]), ("fail", 1))
                self.assertFalse(checks["noiseless_below_jitter_floor"])
                self.assertFalse(checks["noiseless_fails_entropy_grade"])
                self.assertTrue(checks["points_ok"])

    def test_reversing_the_fixture_points_preserves_the_comparisons(self):
        self.sim = _sim_tree(
            self.root / "reordered", fixture_edits=lambda f: f["points"].reverse()
        )
        report = self.run_smoke()
        self.assertEqual(report["exit"], 0, report["spice_stage"]["checks"])

    def test_a_failed_point_fails_the_smoke(self):
        report = self.run_smoke(run_point=fake_run_point(fail=("ss",)))
        self.assertEqual(report["exit"], 1)
        self.assertFalse(self.checks(report)["points_ok"])
        self.assertEqual(report["spice_stage"]["points"][1]["status"], "failed")

    def test_sections_that_do_not_switch_fail(self):
        same = {"tt": 320e-12, "ss": 320e-12, "tt_mismatch": 320e-12}
        checks = self.checks(self.run_smoke(run_point=fake_run_point(same)))
        self.assertFalse(checks["corner_section_effect"])
        self.assertFalse(checks["mismatch_include_effect"])

    def test_a_missing_waveform_fails_rather_than_passes(self):
        def no_wave(tb, pdk, point, workdir, **kwargs):
            Path(workdir).mkdir(parents=True, exist_ok=True)
            return runner.PointResult(
                point=point, status="ok", measurements={"swing_v": 1.4}
            )

        report = self.run_smoke(run_point=no_wave)
        self.assertEqual(report["exit"], 1)
        self.assertIn("jitter_error", report["spice_stage"]["points"][0])

    def test_points_run_sequentially_with_the_osdi_prelude(self):
        seen = []
        fake = self.root / "fake-install"
        (fake / _fake_pdk.OSDI).mkdir(parents=True)
        (fake / _fake_pdk.OSDI / "psp103.osdi").write_bytes(b"osdi")
        pdk = sg13g2.Sg13g2Pdk(
            name="sg13g2",
            path=fake,
            variant="ihp-sg13g2",
            source="test",
            model_lib_rel="x.lib",
            release="0.3.0",
            osdi_names=("psp103.osdi",),
        )

        def run(tb, pdk, point, workdir, **kwargs):
            seen.append(kwargs)
            return fake_run_point()(tb, pdk, point, workdir, **kwargs)

        report = self.run_smoke(run_point=run, pdk_finder=lambda s: pdk)
        self.assertEqual(report["exit"], 0, report)
        self.assertEqual(len(seen), 4)
        prelude = [
            ".control",
            f"pre_osdi {fake / _fake_pdk.OSDI / 'psp103.osdi'}",
            ".endc",
        ]
        for kwargs in seen:
            self.assertEqual(kwargs["num_threads"], 1)
            self.assertEqual(kwargs["extra_subckts"](pdk), prelude)

    def test_every_point_runs_with_the_fixture_seed_and_the_mismatch_point_is_replayed(
        self,
    ):
        seen = []

        def run(tb, pdk, point, workdir, **kwargs):
            seen.append((point.corner.name, Path(workdir), kwargs.get("seed")))
            return fake_run_point()(tb, pdk, point, workdir, **kwargs)

        report = self.run_smoke(run_point=run)
        self.assertEqual(
            [corner for corner, _, _ in seen], list(PERIODS) + ["tt_mismatch"]
        )
        self.assertEqual({seed for _, _, seed in seen}, {SEED})
        self.assertEqual(len({workdir for _, workdir, _ in seen}), 4)
        stage = report["spice_stage"]
        self.assertEqual((stage["seed"], report["seed"]), (SEED, SEED))
        self.assertIn(".options seed=", stage["seeding"])
        self.assertEqual({row["seed"] for row in stage["points"]}, {SEED})
        self.assertTrue(all(row["draw_set_sha256"] for row in stage["points"]))
        mismatch = next(row for row in stage["points"] if row["role"] == "mismatch")
        replay = stage["replay"]
        self.assertEqual(
            (replay["corner_id"], replay["seed"], replay["status"]),
            (mismatch["corner_id"], SEED, "ok"),
        )
        self.assertEqual(replay["draw_set_sha256"], mismatch["draw_set_sha256"])
        self.assertNotIn("replay", [row["role"] for row in stage["points"]])

    def _replay_fails(self, report: dict, needle: str) -> None:
        self.assertEqual(report["exit"], 1)
        checks = self.checks(report)
        self.assertTrue(checks["points_ok"], report["spice_stage"]["checks"])
        self.assertFalse(checks["mismatch_seed_replays"])
        detail = next(
            c["detail"]
            for c in report["spice_stage"]["checks"]
            if c["name"] == "mismatch_seed_replays"
        )
        self.assertIn(needle, detail)

    def test_a_replay_that_measures_another_period_fails(self):
        mismatch_runs = []

        def drift(corner, edges):
            if corner == "tt_mismatch":
                mismatch_runs.append(1)
                if len(mismatch_runs) == 2:
                    return _edges(PERIODS[corner] * 1.01)
            return edges

        self._replay_fails(
            self.run_smoke(run_point=fake_run_point(jitter_override=drift)), "period"
        )

    def test_a_replay_with_another_draw_set_fails(self):
        changing = lambda point, seed, call: (f"draw {call} of seed {seed}",)  # noqa: E731
        self._replay_fails(
            self.run_smoke(run_point=fake_run_point(draws=changing)), "draw set"
        )

    def test_a_failed_replay_fails_the_check(self):
        calls = []

        def run(tb, pdk, point, workdir, **kwargs):
            calls.append(1)
            if len(calls) == 4:
                return runner.PointResult(
                    point=point,
                    status="failed",
                    message=f"ngspice did not acknowledge seed {SEED}",
                    seed=kwargs.get("seed"),
                )
            return fake_run_point()(tb, pdk, point, workdir, **kwargs)

        self._replay_fails(self.run_smoke(run_point=run), "did not acknowledge seed")

    def test_a_point_that_ignored_the_seed_fails_the_check(self):
        def run(tb, pdk, point, workdir, **kwargs):
            kwargs.pop("seed", None)
            return fake_run_point()(tb, pdk, point, workdir, **kwargs)

        self._replay_fails(self.run_smoke(run_point=run), "seed")

    def test_text_report_states_the_seed_and_the_replay(self):
        text = smoke.format_report(self.run_smoke())
        self.assertIn(f"seed: {SEED} (ngspice .options seed={SEED} seedinfo", text)
        self.assertIn("PASS  mismatch_seed_replays", text)

    def test_text_report_names_every_check_and_the_result(self):
        text = smoke.format_report(
            self.run_smoke(run_point=fake_run_point(sigma={"tt": 2e-12}))
        )
        self.assertIn("estimator self-check (PDK-free): PASS", text)
        self.assertIn("FAIL  noiseless_below_jitter_floor", text)
        self.assertIn("RESULT: FAIL", text)
        skipped = smoke.format_report(self.run_smoke(which=lambda name: None))
        self.assertIn("SKIP: SPICE stage -- ngspice not found on PATH", skipped)
        self.assertIn("RESULT: PASS", skipped)


class FixtureTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sim = _sim_tree(self.root)
        self.path = self.sim / smoke.EXPERIMENT / smoke.FIXTURE_FILENAME

    def _load(self) -> smoke.Fixture:
        return smoke.load_fixture(self.path)

    def _edit(self, edit) -> None:
        fixture = json.loads(self.path.read_text())
        edit(fixture)
        self.path.write_text(json.dumps(fixture))

    def test_committed_fixture_loads(self):
        self.assertEqual(
            smoke.load_fixture(REAL_FIXTURE).checks["jitter_floor_sigma_1_s"], 1e-13
        )

    def test_generic_cli_does_not_advertise_the_dedicated_smoke(self):
        from harness.testbench import discover

        self.assertNotIn(SIM_DIR / smoke.EXPERIMENT, discover(SIM_DIR))

    def test_each_role_is_required_exactly_once(self):
        self._edit(lambda f: f["points"].pop(1))
        with self.assertRaisesRegex(smoke.FixtureError, "alternate"):
            self._load()
        self._edit(lambda f: f["points"][1].__setitem__("role", "nominal"))
        with self.assertRaisesRegex(smoke.FixtureError, "two points"):
            self._load()

    def test_unknown_fields_are_refused(self):
        self._edit(lambda f: f.__setitem__("jitter_floor", 1e-13))
        with self.assertRaisesRegex(smoke.FixtureError, "unknown fixture field"):
            self._load()

    def test_the_seed_is_required(self):
        self._edit(lambda f: f.pop("seed"))
        with self.assertRaisesRegex(smoke.FixtureError, "missing fixture field.*seed"):
            self._load()

    def test_the_seed_must_be_an_integer_ngspice_accepts(self):
        for value in (0, -1, 2**31, 1.5, "7", True):
            with self.subTest(seed=value):
                self._edit(lambda f, v=value: f.__setitem__("seed", v))
                with self.assertRaisesRegex(smoke.FixtureError, "'seed'"):
                    self._load()

    def test_non_positive_or_out_of_range_limits_are_refused(self):
        for key, value in (
            ("jitter_floor_sigma_1_s", 0.0),
            ("t_sample_s", -1.0),
            ("min_h_bound", 1.5),
        ):
            with self.subTest(key=key, value=value):
                self._edit(lambda f, k=key, v=value: f["checks"].__setitem__(k, v))
                with self.assertRaises(smoke.FixtureError):
                    self._load()

    def test_wave_file_must_be_a_bare_name(self):
        self._edit(lambda f: f.__setitem__("wave_file", "../escape.txt"))
        with self.assertRaisesRegex(smoke.FixtureError, "bare file name"):
            self._load()

    def test_duplicate_keys_are_refused(self):
        self.path.write_text(
            '{"points": [], "points": [], "threshold_v": 0.6, "wave_file": "ro_out.txt", "checks": {}}'
        )
        with self.assertRaises(smoke.FixtureError):
            self._load()


class FakePdkEndToEndTests(unittest.TestCase):
    """The real ``ro-smoke`` deck through the real core runner and ngspice.

    The smoke runs once per class: its report is what every test reads."""

    @classmethod
    def setUpClass(cls) -> None:
        if not shutil.which("ngspice"):
            raise unittest.SkipTest(
                "ngspice not installed: the ro-smoke deck was not composed or simulated"
            )
        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.root = Path(cls._tmp.name)
        cls.variant = _fake_pdk.write_fake_pdk(cls.root)
        cls.sim = _sim_tree(cls.root / "tree", binds_fake_install=True)
        with _fake_pdk.env(cls.variant):
            cls.report = smoke.run_smoke(
                cls.sim, cls.root / "scratch", osdi_support=OSDI_OK
            )

    def test_deck_composes_runs_and_passes_against_the_fake_install(self):
        report = self.report
        self.assertEqual(report["exit"], 0, json.dumps(report, indent=1, default=str))
        self.assertEqual(report["pdk"]["version"], "0.3.0")
        self.assertTrue(
            all(c["pass"] for c in report["spice_stage"]["checks"]),
            report["spice_stage"]["checks"],
        )
        periods = {
            p["corner_id"].split("_")[0] + "_m" * p["corner_id"].count("mismatch"): p[
                "jitter"
            ]["mean_period_s"]
            for p in report["spice_stage"]["points"]
        }
        self.assertGreater(periods["ss"] / periods["tt"], 1.05)

    def test_the_seeded_mismatch_point_replays_identically_under_ngspice(self):
        report = self.report
        self.assertEqual(report["exit"], 0, json.dumps(report, indent=1, default=str))
        stage = report["spice_stage"]
        self.assertEqual({row["seed"] for row in stage["points"]}, {SEED})
        self.assertTrue(all(row["draw_set_sha256"] for row in stage["points"]))
        mismatch = next(row for row in stage["points"] if row["role"] == "mismatch")
        replay = stage["replay"]
        self.assertEqual(replay["seed"], SEED)
        self.assertEqual(
            replay["jitter"]["mean_period_s"], mismatch["jitter"]["mean_period_s"]
        )
        self.assertEqual(replay["draw_set_sha256"], mismatch["draw_set_sha256"])
        self.assertEqual(replay["draw_set_devices"], 11)  # 10 stand-in FETs and Vvdd

    def test_composed_deck_carries_the_section_and_no_osdi_for_a_fake_without_models(
        self,
    ):
        sg13g2.register_corners()
        from harness import runner as runner_mod
        from harness import testbench as tb_mod

        with _fake_pdk.env(self.variant):
            pdk = sg13g2.find_sg13g2_pdk(self.sim)
        tb = tb_mod.load(self.sim / smoke.EXPERIMENT / "deck")
        for name, section in (("ss", "mos_ss"), ("tt_mismatch", "mos_tt_mismatch")):
            with self.subTest(corner=name):
                deck = runner_mod.compose_deck(
                    tb,
                    pdk,
                    corners.PvtPoint(corners.CORNERS[name], 27.0, 1.2),
                    num_threads=1,
                    extra_subckts=sg13g2.osdi_prelude,
                )
                self.assertIn(
                    f'{self.variant / _fake_pdk.MODELS / "cornerMOSlv.lib"}" {section}',
                    deck,
                )
                self.assertNotIn("pre_osdi", deck)
                self.assertIn("wrdata ro_out.txt v(out)", deck)


if __name__ == "__main__":
    unittest.main()

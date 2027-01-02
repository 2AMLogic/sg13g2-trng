#!/usr/bin/env python3
"""Hermetic unit tests for ``sim/harness/klt_request.py`` and the runner's
``klt sim`` batch dispatch (issue #8).

No ``klt``, no fleet, no PDK install, no ngspice: the one subprocess call the
real submitter makes is patched, and the runner's batch path is driven
through an injected submitter (:class:`FakeFleet`) that leaves the unit
trees and the report the fleet runner would.  The local path's single
``ngspice -b`` is patched the same way, so a test that reached a real
process would fail rather than run one.
"""

from __future__ import annotations

import argparse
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

SIM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SIM_DIR))
sys.path.append(str(Path(__file__).resolve().parent))

import _fake_pdk  # noqa: E402

import harness.corners as corners  # noqa: E402
import harness.klt_request as klt_request  # noqa: E402
import harness.pdk as pdk_mod  # noqa: E402
import harness.report as report_mod  # noqa: E402
import harness.runner as runner  # noqa: E402
import harness.testbench as tb_mod  # noqa: E402

MODEL_LIB = "libs.tech/ngspice/models/cornerMOSlv.lib"
OSDI = "libs.tech/ngspice/osdi/psp103.osdi"
JOB_ID = "job-7f3a9c"
KLT_VERSION = "0.10.6.dev35+g80b666988975"
NGSPICE_OUT = "\nCircuit: deck\n\nm_vout = 1.000000e+00\n"
WAVE = "ro_out.txt"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _points(*names: str) -> list[corners.PvtPoint]:
    return [corners.PvtPoint(corners.CORNERS[name], 27.0, 1.2) for name in names]


class FakeFleet:
    """Stands in for ``klt sim`` on the batch fleet: records each submission
    and leaves the unit trees and the report the fleet runner would.

    Call it as the runner's injected ``submitter``, or use :meth:`process`
    to answer the real submitter's ``klt sim`` subprocess instead.
    """

    def __init__(
        self,
        *,
        job_id: str | None = JOB_ID,
        units: dict[str, dict] | None = None,
        omit: tuple[str, ...] = (),
        worker_pdk: dict | None = None,
        engine_version: str | None = "47",
        stdout: str = NGSPICE_OUT,
    ) -> None:
        self.job_id = job_id
        self.units = units or {}
        self.omit = omit
        self.worker_pdk = worker_pdk
        self.engine_version = engine_version
        self.stdout = stdout
        self.calls: list[dict] = []

    def __call__(self, request_path, *, backend, outdir, capacity_wait_s) -> dict:
        request_path = Path(request_path)
        outdir = Path(outdir)
        request = json.loads(request_path.read_text())
        self.calls.append(
            {
                "request": request,
                "backend": backend,
                "outdir": outdir,
                "capacity_wait_s": capacity_wait_s,
            }
        )
        outdir.mkdir(parents=True, exist_ok=True)
        units = []
        for deck in request["decks"]:
            unit_id = deck["id"]
            if unit_id in self.omit:
                continue
            unit_dir = outdir / unit_id
            unit_dir.mkdir()
            spec = {"status": "pass", "exit_code": 0, "timed_out": False}
            spec.update(self.units.get(unit_id, {}))
            stdout, stderr = spec.pop("streams", (self.stdout, ""))
            (unit_dir / "stdout.bin").write_text(stdout)
            (unit_dir / "stderr.bin").write_text(stderr)
            present = []
            dropped = spec.pop("drop_outputs", ())
            for name in deck.get("outputs", []):
                if name in dropped:
                    continue
                (unit_dir / name).write_text("0.0 1.2\n1e-9 0.0\n")
                present.append(name)
            units.append(
                {
                    "id": unit_id,
                    "deck": deck["deck"],
                    "duration_s": 1.25,
                    "deck_sha256": sha256(
                        (request_path.parent / deck["deck"]).read_bytes()
                    ),
                    "stdout": f"{unit_id}/stdout.bin",
                    "stderr": f"{unit_id}/stderr.bin",
                    "outputs": present,
                    "missing_outputs": [
                        name for name in deck.get("outputs", []) if name not in present
                    ],
                    "diagnostics": [],
                    **spec,
                }
            )
        errored = sum(1 for u in units if u["status"] == "error")
        timed_out = sum(1 for u in units if u["status"] == "timeout")
        remote = {"provider": "aws", "region": "eu-central-1"}
        if self.job_id is not None:
            remote["job_id"] = self.job_id
        remote["capacity_wait"] = {"requested_s": capacity_wait_s, "source": "flag"}
        if self.worker_pdk is not None:
            remote["worker_environment"] = {"capture": "ok", "pdk": self.worker_pdk}
        report = {
            "schema_version": 4,
            "mode": "decks",
            "status": "pass" if not (errored or timed_out) else "error",
            "unit_count": len(units),
            "passed": len(units) - errored - timed_out,
            "errored": errored,
            "timed_out": timed_out,
            "units": units,
            "outdir": {"path": None, "scope": "external"},
            "environment": {
                "engine": "ngspice",
                "engine_version": self.engine_version,
                "klt_version": KLT_VERSION,
                "remote": remote,
            },
        }
        (outdir / klt_request.REPORT_FILENAME).write_text(json.dumps(report))
        return report

    def process(self) -> object:
        """A ``subprocess.run`` answering the real submitter's ``klt sim``."""

        def run(argv, **kwargs):
            if argv[0] != "klt":
                raise AssertionError(f"no real process may start here: {argv}")
            report = self(
                Path(argv[2]),
                backend=argv[argv.index("--backend") + 1],
                outdir=Path(argv[argv.index("-o") + 1]),
                capacity_wait_s=int(argv[argv.index("--wait-for-capacity") + 1]),
            )
            self.calls[-1].update(argv=argv, kwargs=kwargs)
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(report),
                stderr="klt sim: batch job: submitted\n",
            )

        return run


def fake_ngspice(seen: list) -> object:
    """A ``subprocess.run`` that answers only the local ``ngspice -b`` call."""

    def run(argv, **kwargs):
        if argv[0] != runner.NGSPICE:
            raise AssertionError(f"no real process may start here: {argv}")
        seen.append(argv)
        return subprocess.CompletedProcess(
            argv, 0, stdout="m_vout = 2.5e+00\n", stderr=""
        )

    return run


class HarnessCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pdk = pdk_mod.Pdk(
            name="sg13g2",
            path=self.root / "pdk" / "ihp-sg13g2",
            variant="ihp-sg13g2",
            source="test",
            model_lib_rel=MODEL_LIB,
        )
        self.fragment = self.root / "tb" / "frag.sp"
        self.fragment.parent.mkdir()
        self.fragment.write_text("V1 out 0 1\nR1 out 0 1k\n")
        self.tb = tb_mod.Testbench(
            directory=self.fragment.parent,
            name="t",
            netlist=self.fragment,
            analyses=("op",),
            measure={"vout": "v(out)"},
            manifest_bytes=b"{}\n",
        )
        self.points = _points("tt", "ss", "ff")
        self.workdir = self.root / "run"
        self.bundle = self.root / "bundle"


class RoutingTests(unittest.TestCase):
    def test_one_unit_runs_locally_by_default(self):
        self.assertEqual(
            klt_request.route(1),
            klt_request.Routing(backend="local", source="default", requested=None),
        )

    def test_several_units_go_to_batch_by_default(self):
        for n in (2, 3, 30):
            with self.subTest(units=n):
                self.assertEqual(
                    klt_request.route(n),
                    klt_request.Routing(
                        backend="batch", source="default", requested=None
                    ),
                )

    def test_an_explicit_backend_is_never_overridden(self):
        self.assertEqual(
            klt_request.route(1, "batch"),
            klt_request.Routing(backend="batch", source="flag", requested="batch"),
        )
        self.assertEqual(
            klt_request.route(30, "local"),
            klt_request.Routing(backend="local", source="flag", requested="local"),
        )

    def test_an_unknown_backend_is_refused(self):
        with self.assertRaisesRegex(ValueError, "remote"):
            klt_request.route(3, "remote")


class RequestTests(HarnessCase):
    def units(self) -> list[klt_request.DeckUnit]:
        return [
            klt_request.DeckUnit(id=p.corner_id, deck=Path(f"{p.corner_id}.spice"))
            for p in self.points
        ]

    def test_one_grid_is_one_deck_list_request(self):
        request = klt_request.build_request(self.units(), pdk=self.pdk, timeout_s=300)
        self.assertEqual(
            request,
            {
                "backend": "batch",
                "models": {"pdk": "ihp-sg13g2"},
                "batch": {"capacity_wait_s": 600},
                "options": {"timeout_s": 300, "ngspice_init": ["set num_threads=1"]},
                "decks": [
                    {"id": p.corner_id, "deck": f"{p.corner_id}.spice"}
                    for p in self.points
                ],
            },
        )

    def test_every_request_pins_ngspice_to_one_thread(self):
        # A fleet worker runs several decks at once; an unpinned ngspice
        # starts an OpenMP thread per logical CPU of the whole instance, and
        # the workers spin on each other's barriers (measured on the fleet:
        # 310 ns in 100 s beside one neighbour, 6 ns in 400 s beside three).
        request = klt_request.build_request(self.units(), pdk=self.pdk, timeout_s=300)
        self.assertEqual(request["options"]["ngspice_init"], ["set num_threads=1"])
        self.assertEqual(klt_request.NGSPICE_INIT, ("set num_threads=1",))
        self.assertEqual(
            klt_request.request_text(request).count('"set num_threads=1"'), 1
        )

    def test_the_capacity_wait_is_600_seconds_unless_overridden(self):
        self.assertEqual(klt_request.DEFAULT_CAPACITY_WAIT_S, 600)
        request = klt_request.build_request(self.units(), pdk=self.pdk, timeout_s=1)
        self.assertEqual(request["batch"], {"capacity_wait_s": 600})
        other = klt_request.build_request(
            self.units(), pdk=self.pdk, timeout_s=1, capacity_wait_s=1200
        )
        self.assertEqual(other["batch"], {"capacity_wait_s": 1200})

    def test_declared_outputs_ride_each_deck_and_are_omitted_when_empty(self):
        units = [
            klt_request.DeckUnit(
                id=self.points[0].corner_id,
                deck=Path("a.spice"),
                outputs=(WAVE, "out/raw"),
            )
        ]
        request = klt_request.build_request(units, pdk=self.pdk, timeout_s=5)
        self.assertEqual(request["decks"][0]["outputs"], [WAVE, "out/raw"])
        bare = klt_request.build_request(self.units(), pdk=self.pdk, timeout_s=5)
        self.assertNotIn("outputs", bare["decks"][0])

    def test_the_request_text_is_deterministic_json_with_no_host_paths(self):
        request = klt_request.build_request(self.units(), pdk=self.pdk, timeout_s=300)
        text = klt_request.request_text(request)
        self.assertEqual(text, klt_request.request_text(json.loads(text)))
        self.assertEqual(json.loads(text), request)
        self.assertNotIn(str(self.root), text)
        self.assertNotIn(str(self.pdk.path), text)

    def test_an_empty_or_malformed_unit_list_is_refused(self):
        def build(units):
            return klt_request.build_request(units, pdk=self.pdk, timeout_s=1)

        with self.assertRaisesRegex(ValueError, "at least one deck"):
            build([])
        first = self.units()[0]
        with self.assertRaisesRegex(ValueError, "duplicates"):
            build([first, first])
        for bad in ("a/b", "..", ".", "a\\b", ""):
            with (
                self.subTest(id=bad),
                self.assertRaisesRegex(ValueError, "single path"),
            ):
                build([klt_request.DeckUnit(id=bad, deck=Path("a.spice"))])
        for bad in ("../escape.txt", "/abs/escape.txt"):
            with (
                self.subTest(output=bad),
                self.assertRaisesRegex(ValueError, "relative"),
            ):
                build(
                    [klt_request.DeckUnit(id="a", deck=Path("a.spice"), outputs=(bad,))]
                )

    def test_a_negative_capacity_wait_or_timeout_is_refused(self):
        with self.assertRaisesRegex(ValueError, "capacity_wait_s"):
            klt_request.build_request(
                self.units(), pdk=self.pdk, timeout_s=1, capacity_wait_s=-1
            )
        with self.assertRaisesRegex(ValueError, "timeout_s"):
            klt_request.build_request(self.units(), pdk=self.pdk, timeout_s=0)

    def test_a_job_cap_and_a_concurrency_cap_ride_the_batch_block(self):
        request = klt_request.build_request(
            self.units(), pdk=self.pdk, timeout_s=1, max_units_per_job=250,
            max_concurrent_jobs=4,
        )
        self.assertEqual(
            request["batch"],
            {"capacity_wait_s": 600, "max_units_per_job": 250, "max_concurrent_jobs": 4},
        )
        capped_only = klt_request.build_request(
            self.units(), pdk=self.pdk, timeout_s=1, max_units_per_job=250
        )
        self.assertEqual(capped_only["batch"], {"capacity_wait_s": 600, "max_units_per_job": 250})
        self.assertEqual(
            klt_request.request_text(request),
            klt_request.request_text(json.loads(klt_request.request_text(request))),
        )

    def test_a_stated_job_bound_rides_the_batch_block_only_when_given(self):
        request = klt_request.build_request(
            self.units(), pdk=self.pdk, timeout_s=1, max_units_per_job=90, job_timeout_s=3480
        )
        self.assertEqual(
            request["batch"],
            {"capacity_wait_s": 600, "max_units_per_job": 90, "job_timeout_s": 3480},
        )
        for bad in (0, -1, float("nan"), True, "60"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "job_timeout_s"):
                klt_request.build_request(
                    self.units(), pdk=self.pdk, timeout_s=1, job_timeout_s=bad
                )

    def test_a_malformed_job_cap_is_refused_before_any_request_exists(self):
        for name in ("max_units_per_job", "max_concurrent_jobs"):
            for bad in (0, -5, 2.5, True, "10", "ten"):
                with (
                    self.subTest(name=name, bad=bad),
                    self.assertRaisesRegex(ValueError, name),
                ):
                    klt_request.build_request(
                        self.units(), pdk=self.pdk, timeout_s=1, **{name: bad}
                    )


class PortableDeckTests(HarnessCase):
    """A deck the fleet can run spells the PDK and the fragment the way
    ``klt sim`` transports them; nothing else in the deck changes."""

    def hook(self, pdk) -> list[str]:
        return [".control", f"pre_osdi {pdk.path / OSDI}", ".endc"]

    def deck(self, portable: bool, pdk=None) -> str:
        return runner.compose_deck(
            self.tb,
            pdk or self.pdk,
            self.points[1],
            num_threads=1,
            extra_subckts=self.hook,
            portable=portable,
        )

    def test_portable_deck_names_pdk_files_under_pdk_root(self):
        deck = self.deck(True)
        section = self.points[1].corner.sections[0]
        self.assertIn(f'.lib "$PDK_ROOT/ihp-sg13g2/{MODEL_LIB}" {section}', deck)
        self.assertIn(f"pre_osdi $PDK_ROOT/ihp-sg13g2/{OSDI}", deck)
        self.assertIn('.include "frozen/frag.sp"', deck)
        self.assertNotIn(str(self.root), deck)

    def test_absolute_deck_is_unchanged_by_the_portable_option(self):
        deck = self.deck(False)
        section = self.points[1].corner.sections[0]
        self.assertIn(f'.lib "{self.pdk.path / MODEL_LIB}" {section}', deck)
        self.assertIn(f"pre_osdi {self.pdk.path / OSDI}", deck)
        self.assertIn(f'.include "{self.fragment}"', deck)
        self.assertNotIn("PDK_ROOT", deck)

    def test_only_the_path_spellings_differ(self):
        rooted = f"$PDK_ROOT/{self.pdk.variant}"
        expected = [
            line.replace(str(self.pdk.path), rooted).replace(
                f'.include "{self.fragment}"', '.include "frozen/frag.sp"'
            )
            for line in self.deck(False).splitlines()
        ]
        self.assertEqual(self.deck(True).splitlines(), expected)

    def test_a_design_include_is_spelled_under_pdk_root_too(self):
        pdk = pdk_mod.Pdk(
            name="sg13g2",
            path=self.pdk.path,
            variant="ihp-sg13g2",
            source="test",
            model_lib_rel=MODEL_LIB,
            design_include_rel="libs.tech/ngspice/design.ngspice",
        )
        deck = self.deck(True, pdk)
        self.assertIn(
            '.include "$PDK_ROOT/ihp-sg13g2/libs.tech/ngspice/design.ngspice"', deck
        )

    def test_runner_ref_follows_the_variant_directory(self):
        self.assertEqual(
            runner.runner_ref(self.pdk, Path("a") / "b.lib"),
            "$PDK_ROOT/ihp-sg13g2/a/b.lib",
        )

    def test_staging_a_portable_point_puts_the_captured_fragment_beside_the_deck(
        self,
    ):
        self.fragment.write_text("V1 out 0 1\nR1 out 0 1k\n* edited after load\n")
        staged = runner.stage_point(
            self.tb, self.pdk, self.points[0], self.workdir, portable=True
        )
        self.assertEqual(
            (self.workdir / "frozen" / "frag.sp").read_bytes(),
            self.tb.captured_netlist(),
        )
        self.assertEqual(
            staged.deck_path, self.workdir / f"{self.points[0].corner_id}.spice"
        )
        self.assertIn('.include "frozen/frag.sp"', staged.deck_path.read_text())

    def test_a_local_stage_leaves_no_fragment_copy(self):
        runner.stage_point(self.tb, self.pdk, self.points[0], self.workdir)
        self.assertEqual(
            sorted(p.name for p in self.workdir.iterdir()),
            [f"{self.points[0].corner_id}.spice"],
        )


class SubmitTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.request = self.root / "klt-request.json"
        self.request.write_text("{}\n")
        self.out = self.root / "out"
        self.report = {
            "schema_version": 4,
            "mode": "decks",
            "status": "pass",
            "units": [],
        }

    def run_klt(self, returncode: int, stderr: str = "", stdout: str | None = None):
        seen = {}

        def run(argv, **kwargs):
            seen["argv"] = argv
            seen["kwargs"] = kwargs
            Path(argv[argv.index("--report-out") + 1]).write_text(
                json.dumps(self.report)
            )
            return subprocess.CompletedProcess(
                argv,
                returncode,
                stdout=stdout or json.dumps(self.report),
                stderr=stderr,
            )

        with mock.patch("subprocess.run", run):
            try:
                report = klt_request.submit(
                    self.request, backend="batch", outdir=self.out
                )
            except klt_request.KltSimError as caught:
                report = caught
        return seen, report

    def test_batch_submits_once_with_the_capacity_wait_on_the_command_line(self):
        seen, report = self.run_klt(0)
        self.assertEqual(report, self.report)
        self.assertEqual(
            seen["argv"],
            [
                "klt",
                "sim",
                str(self.request),
                "--backend",
                "batch",
                "--wait-for-capacity",
                "600",
                "--format",
                "json",
                "-o",
                str(self.out),
                "--report-out",
                str(self.out / klt_request.REPORT_FILENAME),
            ],
        )
        self.assertEqual(seen["kwargs"]["check"], False)

    def test_a_report_on_stdout_is_returned_for_every_exit_code_that_has_one(self):
        for code in (0, 3, 4):
            with self.subTest(exit=code):
                _, report = self.run_klt(code)
                self.assertEqual(report, self.report)

    def test_an_error_envelope_after_progress_lines_becomes_the_exception(self):
        stderr = (
            "klt sim: batch job j-1: submitted\nwaiting for capacity (30s)\n"
            + json.dumps(
                {
                    "schema_version": 1,
                    "error": {
                        "command": "sim",
                        "message": "no Spot capacity",
                        "code": "batch_no_capacity",
                    },
                }
            )
            + "\n"
        )
        _, error = self.run_klt(1, stderr=stderr, stdout="")
        self.assertIsInstance(error, klt_request.KltSimError)
        self.assertEqual(error.code, 1)
        self.assertEqual(error.envelope["code"], "batch_no_capacity")
        self.assertEqual(error.stderr, stderr)
        self.assertIn("batch_no_capacity", str(error))
        self.assertIn("no Spot capacity", str(error))

    def test_a_usage_error_has_no_envelope_but_keeps_the_transcript(self):
        _, error = self.run_klt(2, stderr="usage: klt sim ...", stdout="")
        self.assertEqual((error.code, error.envelope), (2, None))
        self.assertEqual(error.stderr, "usage: klt sim ...")
        self.assertIn("usage: klt sim ...", str(error))

    def test_an_exit_that_promises_a_report_but_prints_none_is_an_error(self):
        _, error = self.run_klt(0, stdout="not json")
        self.assertIsInstance(error, klt_request.KltSimError)
        self.assertEqual(error.code, 0)

    def test_a_missing_klt_is_named(self):
        exe = self.root / "klt"

        def run(argv, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", str(exe))

        with mock.patch("subprocess.run", run):
            with self.assertRaises(klt_request.KltMissing) as caught:
                klt_request.submit(
                    self.request, backend="batch", outdir=self.out, klt=str(exe)
                )
        self.assertIn(str(exe), str(caught.exception))
        self.assertIsInstance(caught.exception, klt_request.KltSimError)

    def test_a_pinned_klt_command_is_split_into_argv(self):
        seen = {}

        def run(argv, **kwargs):
            seen["argv"] = argv
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.report))

        with mock.patch("subprocess.run", run):
            klt_request.submit(
                self.request,
                backend="batch",
                outdir=self.out,
                klt="uvx --from klayout-tools==0.10.6 klt",
            )
        self.assertEqual(
            seen["argv"][:7],
            [
                "uvx",
                "--from",
                "klayout-tools==0.10.6",
                "klt",
                "sim",
                str(self.request),
                "--backend",
            ],
        )


class DispatchRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "tt_27c_1.20v.spice").write_text("* deck\n")
        request = root / "klt-request.json"
        request.write_text(
            json.dumps(
                {"decks": [{"id": "tt_27c_1.20v", "deck": "tt_27c_1.20v.spice"}]}
            )
        )
        fleet = FakeFleet(
            worker_pdk={"variant": "ihp-sg13g2", "stamp_text": "store:0.3.0"}
        )
        self.report = fleet(
            request, backend="batch", outdir=root / "klt", capacity_wait_s=600
        )

    def test_a_batch_record_names_the_job_and_what_ran_it(self):
        self.assertEqual(
            klt_request.dispatch_record(klt_request.route(3), self.report),
            {
                "resolved": "batch",
                "source": "default",
                "requested": None,
                "job_id": JOB_ID,
                "capacity_wait_s": 600,
                "klt_version": KLT_VERSION,
                "engine_version": "47",
                "worker_pdk": {"variant": "ihp-sg13g2", "stamp_text": "store:0.3.0"},
            },
        )

    def test_a_local_record_says_so_and_carries_no_fleet_fields(self):
        self.assertEqual(
            klt_request.dispatch_record(klt_request.route(1)),
            {"resolved": "local", "source": "default", "requested": None},
        )
        self.assertEqual(
            klt_request.dispatch_record(klt_request.route(3, "local")),
            {"resolved": "local", "source": "flag", "requested": "local"},
        )

    def test_a_batch_report_that_says_less_is_recorded_as_saying_less(self):
        record = klt_request.dispatch_record(klt_request.route(2), {"environment": {}})
        self.assertEqual(
            record,
            {
                "resolved": "batch",
                "source": "default",
                "requested": None,
                "job_id": None,
                "capacity_wait_s": None,
                "klt_version": None,
                "engine_version": None,
                "worker_pdk": None,
            },
        )

    def test_the_capacity_wait_the_harness_asked_for_is_recorded(self):
        record = klt_request.dispatch_record(
            klt_request.route(2), {"environment": {}}, capacity_wait_s=600
        )
        self.assertEqual(record["capacity_wait_s"], 600)

    def test_a_split_report_records_every_shard_and_no_single_job(self):
        pdk = {"variant": "ihp-sg13g2", "install": {"version": "0.3.0"}}
        report = {
            "environment": {
                "klt_version": KLT_VERSION,
                "engine_version": "47",
                "remote": {
                    "provider": "aws-batch-fleet",
                    "split": True,
                    "shard_count": 3,
                    "shards": [
                        {"index": 0, "job_id": "job-a", "worker_pdk": pdk, "remote": {}},
                        {
                            "index": 1,
                            "job_id": "job-b",
                            "worker_pdk": None,
                            "remote": {"worker_environment": {"pdk": {"variant": "ihp-sg13g2", "stamp_text": "store:0.3.0"}}},
                        },
                        {"index": 2, "job_id": "job-c", "worker_pdk": None, "remote": None},
                    ],
                },
            }
        }
        record = klt_request.dispatch_record(klt_request.route(5), report, capacity_wait_s=600)
        self.assertEqual(
            record,
            {
                "resolved": "batch",
                "source": "default",
                "requested": None,
                "job_id": None,
                "capacity_wait_s": 600,
                "klt_version": KLT_VERSION,
                "engine_version": "47",
                "worker_pdk": None,
                "job_ids": ["job-a", "job-b", "job-c"],
                "shard_count": 3,
                "worker_pdks": [pdk, {"variant": "ihp-sg13g2", "stamp_text": "store:0.3.0"}, None],
            },
        )
        self.assertEqual(
            klt_request.worker_pdk_releases(record), ["0.3.0", "store:0.3.0", "unknown"]
        )
        # an unsplit record is unchanged and names the one worker
        one = klt_request.dispatch_record(klt_request.route(3), self.report)
        self.assertNotIn("job_ids", one)
        self.assertEqual(klt_request.worker_pdk_releases(one), ["store:0.3.0"])
        self.assertEqual(report_mod._job_text(record), "klt sim jobs job-a, job-b, job-c (3 shards)")
        self.assertEqual(
            report_mod._worker_pdk_lines(record),
            [
                "- Fleet worker PDK (shard 1): ihp-sg13g2 (release 0.3.0; stamp not reported)",
                "- Fleet worker PDK (shard 2): ihp-sg13g2 (release store:0.3.0; stamp store:0.3.0)",
                "- Fleet worker PDK (shard 3): not reported (release unknown; stamp not reported)",
            ],
        )
        self.assertEqual(report_mod._job_text(one), f"klt sim job {JOB_ID}")
        self.assertEqual(
            report_mod._worker_pdk_lines(one),
            ["- Fleet worker PDK: ihp-sg13g2 (release store:0.3.0; stamp store:0.3.0)"],
        )


class FleetGridTests(HarnessCase):
    def run_grid(self, fleet=None, points=None, **kwargs) -> tuple[list, FakeFleet]:
        fleet = fleet or FakeFleet()
        results = runner.run_grid(
            self.tb,
            self.pdk,
            self.points if points is None else points,
            self.workdir,
            log_dir=self.bundle,
            outputs=(WAVE,),
            submitter=fleet,
            **kwargs,
        )
        return results, fleet

    def test_a_multi_point_grid_is_one_submission_not_a_per_point_loop(self):
        results, fleet = self.run_grid()
        self.assertEqual(len(fleet.calls), 1)
        self.assertEqual(
            [d["id"] for d in fleet.calls[0]["request"]["decks"]],
            [p.corner_id for p in self.points],
        )
        self.assertEqual(fleet.calls[0]["backend"], "batch")
        self.assertEqual(fleet.calls[0]["capacity_wait_s"], 600)
        self.assertEqual([r.point for r in results], self.points)
        self.assertEqual([r.status for r in results], ["ok"] * 3)
        self.assertEqual([r.measurements for r in results], [{"vout": 1.0}] * 3)

    def test_two_monte_carlo_samples_share_one_batch_job(self):
        point = _points("tt")[0]
        seeds = (42, 17)
        ids = [f"{point.corner_id}_seed{seed}" for seed in seeds]
        units = {
            unit_id: {
                "streams": (
                    f"Seed value for random number generator is set to {seed}\n"
                    f"\t1 : r1 out 0 {seed}k\n" + NGSPICE_OUT,
                    "",
                )
            }
            for unit_id, seed in zip(ids, seeds)
        }
        results, fleet = self.run_grid(
            fleet=FakeFleet(units=units),
            points=[point],
            monte_carlo_seeds=seeds,
        )
        self.assertEqual(len(fleet.calls), 1)
        decks = fleet.calls[0]["request"]["decks"]
        self.assertEqual([deck["id"] for deck in decks], ids)
        self.assertEqual([r.point.corner_id for r in results], ids)
        self.assertEqual([r.seed for r in results], list(seeds))
        self.assertEqual([r.status for r in results], ["ok", "ok"])
        self.assertEqual({r.dispatch["job_id"] for r in results}, {JOB_ID})
        self.assertEqual(len({r.draw_set_sha256 for r in results}), 2)
        self.assertTrue(
            report_mod.reconcile_results([r.point for r in results], results)[
                "complete"
            ]
        )
        for deck, seed in zip(decks, seeds):
            self.assertIn(
                f".options seed={seed} seedinfo",
                (self.bundle / deck["deck"]).read_text(),
            )

    def test_invalid_campaign_seeds_are_refused_before_staging(self):
        fleet = FakeFleet()
        for seeds, grid_seed in (
            ((), None),
            ((None,), None),
            ((42, 42), None),
            ((0,), None),
            ((42,), 17),
        ):
            with self.subTest(seeds=seeds, grid_seed=grid_seed):
                with self.assertRaises(ValueError):
                    self.run_grid(fleet=fleet, monte_carlo_seeds=seeds, seed=grid_seed)
        self.assertFalse(fleet.calls)
        self.assertFalse(self.workdir.exists())

    def test_the_whole_chain_submits_once_with_the_capacity_wait(self):
        fleet = FakeFleet()
        with mock.patch("subprocess.run", fleet.process()):
            results = runner.run_grid(
                self.tb, self.pdk, self.points, self.workdir, outputs=(WAVE,)
            )
        self.assertEqual(len(fleet.calls), 1)
        argv = fleet.calls[0]["argv"]
        self.assertEqual(
            argv[:7],
            ["klt", "sim", argv[2], "--backend", "batch", "--wait-for-capacity", "600"],
        )
        self.assertEqual(
            argv[argv.index("-o") + 1],
            str(self.workdir / klt_request.ARTIFACTS_DIRNAME),
        )
        self.assertEqual([r.status for r in results], ["ok"] * 3)
        self.assertEqual(results[0].dispatch["job_id"], JOB_ID)
        self.assertEqual(results[0].dispatch["capacity_wait_s"], 600)
        for point in self.points:
            self.assertTrue((self.workdir / point.corner_id / WAVE).is_file())

    def test_a_single_point_stays_on_the_local_ngspice_path(self):
        fleet = FakeFleet()
        seen = []
        with mock.patch("subprocess.run", fake_ngspice(seen)):
            results, _ = self.run_grid(fleet, points=self.points[:1])
        self.assertEqual(fleet.calls, [])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][:2], ["ngspice", "-b"])
        self.assertEqual(
            (results[0].status, results[0].measurements["vout"]), ("ok", 2.5)
        )
        self.assertEqual(
            results[0].dispatch,
            {"resolved": "local", "source": "default", "requested": None},
        )

    def test_a_single_point_submitted_explicitly_goes_to_the_fleet(self):
        results, fleet = self.run_grid(points=self.points[:1], backend="batch")
        self.assertEqual(len(fleet.calls), 1)
        self.assertEqual(
            results[0].dispatch["source"],
            "flag",
        )
        self.assertEqual(results[0].dispatch["requested"], "batch")

    def test_an_explicit_local_backend_keeps_a_whole_grid_on_this_host(self):
        fleet = FakeFleet()
        seen = []
        with mock.patch("subprocess.run", fake_ngspice(seen)):
            results, _ = self.run_grid(fleet, backend="local")
        self.assertEqual((fleet.calls, len(seen)), ([], 3))
        self.assertEqual({r.dispatch["source"] for r in results}, {"flag"})

    def test_the_request_is_written_beside_the_decks_and_names_no_host_path(self):
        self.run_grid()
        request = self.workdir / klt_request.REQUEST_FILENAME
        self.assertEqual(
            json.loads(request.read_text()),
            klt_request.build_request(
                [
                    klt_request.DeckUnit(
                        id=p.corner_id,
                        deck=Path(f"{p.corner_id}.spice"),
                        outputs=(WAVE,),
                    )
                    for p in self.points
                ],
                pdk=self.pdk,
                timeout_s=runner.DEFAULT_TIMEOUT_S,
            ),
        )
        self.assertNotIn(str(self.root), request.read_text())

    def test_the_fleet_ran_the_portable_decks_the_bundle_retains(self):
        self.run_grid()
        for point in self.points:
            deck = (self.workdir / f"{point.corner_id}.spice").read_text()
            self.assertIn('.lib "$PDK_ROOT/ihp-sg13g2/', deck)
            self.assertIn('.include "frozen/frag.sp"', deck)
            self.assertEqual(
                (self.bundle / f"{point.corner_id}.spice").read_text(), deck
            )

    def test_each_point_gets_its_log_and_the_submission_is_kept_beside_them(self):
        results, fleet = self.run_grid()
        for result in results:
            self.assertEqual(
                (self.bundle / f"{result.point.corner_id}.log").read_text(),
                NGSPICE_OUT + "\n",
            )
            self.assertEqual(result.seconds, 1.25)
            self.assertEqual(
                (self.bundle / f"{result.point.corner_id}.log"), result.log_path
            )
        kept = self.bundle / klt_request.REQUEST_FILENAME
        self.assertEqual(json.loads(kept.read_text()), fleet.calls[0]["request"])
        self.assertTrue((self.bundle / klt_request.REPORT_FILENAME).is_file())

    def test_a_disposable_fleet_run_leaves_the_submission_in_the_workspace(self):
        fleet = FakeFleet()
        runner.run_grid(self.tb, self.pdk, self.points, self.workdir, submitter=fleet)
        self.assertTrue((self.workdir / klt_request.REQUEST_FILENAME).is_file())
        self.assertTrue((self.workdir / f"{self.points[0].corner_id}.log").is_file())
        self.assertEqual(
            fleet.calls[0]["outdir"], self.workdir / klt_request.ARTIFACTS_DIRNAME
        )

    def test_a_unit_that_failed_is_graded_by_the_shared_parser(self):
        failed = {
            "status": "error",
            "exit_code": 1,
            "streams": ("Error: undefined subcircuit\n", ""),
        }
        results, _ = self.run_grid(
            fleet=FakeFleet(units={self.points[1].corner_id: failed})
        )
        self.assertEqual([r.status for r in results], ["ok", "failed", "ok"])
        self.assertEqual(
            results[1].message, "ngspice exit 1: Error: undefined subcircuit"
        )
        self.assertEqual(
            (self.bundle / f"{self.points[1].corner_id}.log").read_text(),
            "Error: undefined subcircuit\n\n",
        )

    def test_a_timed_out_unit_reports_the_harness_timeout(self):
        unit = {"status": "timeout", "exit_code": None, "timed_out": True}
        results, _ = self.run_grid(
            fleet=FakeFleet(units={self.points[0].corner_id: unit})
        )
        self.assertEqual(results[0].status, "error")
        self.assertEqual(
            results[0].message, f"ngspice timed out after {runner.DEFAULT_TIMEOUT_S}s"
        )
        self.assertIn(
            "TIMEOUT", (self.bundle / f"{self.points[0].corner_id}.log").read_text()
        )

    def test_a_unit_the_fleet_never_ran_names_its_diagnostic(self):
        unit = {
            "status": "error",
            "exit_code": None,
            "diagnostics": [
                {"code": "batch_job_failed", "message": "runner exited 87"}
            ],
        }
        results, _ = self.run_grid(
            fleet=FakeFleet(units={self.points[2].corner_id: unit})
        )
        self.assertEqual(results[2].status, "error")
        self.assertEqual(
            results[2].message,
            "klt sim did not run ff_27c_1.20v: batch_job_failed: runner exited 87",
        )

    def test_a_unit_missing_from_the_report_is_an_error_not_a_dropped_point(self):
        results, _ = self.run_grid(fleet=FakeFleet(omit=(self.points[0].corner_id,)))
        self.assertEqual(len(results), 3)
        self.assertEqual(results[0].status, "error")
        self.assertIn("no unit", results[0].message)

    def test_missing_requested_outputs_fail_the_point_and_keep_its_log(self):
        point_id = self.points[0].corner_id
        fleet = FakeFleet(
            units={point_id: {"drop_outputs": (WAVE,), "missing_outputs": []}}
        )
        results, _ = self.run_grid(fleet=fleet)
        self.assertEqual(results[0].status, "error")
        self.assertEqual(results[0].measurements, {"vout": 1.0})
        self.assertIn(f"missing requested output(s): {WAVE}", results[0].message)
        self.assertIn(NGSPICE_OUT, results[0].log_path.read_text())
        self.assertEqual([r.status for r in results[1:]], ["ok", "ok"])

    def test_an_output_reported_as_delivered_must_exist(self):
        point_id = self.points[0].corner_id
        fleet = FakeFleet(
            units={
                point_id: {
                    "drop_outputs": (WAVE,),
                    "outputs": [WAVE],
                    "missing_outputs": [],
                }
            }
        )
        results, _ = self.run_grid(fleet=fleet)
        self.assertEqual(results[0].status, "error")
        self.assertIn(WAVE, results[0].message)
        self.assertIn(NGSPICE_OUT, results[0].log_path.read_text())

    def test_a_deck_hash_that_does_not_match_the_retained_deck_is_an_error(self):
        fleet = FakeFleet()
        real_call = fleet.__call__

        def tampered(request_path, **kwargs):
            report = real_call(request_path, **kwargs)
            report["units"][0]["deck_sha256"] = "0" * 64
            return report

        results = runner.run_grid(
            self.tb, self.pdk, self.points, self.workdir, submitter=tampered
        )
        self.assertEqual(results[0].status, "error")
        self.assertIn("deck_sha256", results[0].message)

    def test_a_failed_submission_raises_and_never_falls_back_to_local(self):
        seen = []

        def refused(request_path, *, backend, outdir, capacity_wait_s):
            raise klt_request.KltSimError(
                "klt sim exited 1: batch_no_capacity",
                code=1,
                envelope={"code": "batch_no_capacity"},
            )

        with mock.patch("subprocess.run", fake_ngspice(seen)):
            with self.assertRaisesRegex(klt_request.KltSimError, "batch_no_capacity"):
                runner.run_grid(
                    self.tb, self.pdk, self.points, self.workdir, submitter=refused
                )
        self.assertEqual(seen, [])
        self.assertFalse(self.bundle.exists())

    def test_results_reach_on_result_in_grid_order(self):
        seen = []
        results, _ = self.run_grid(on_result=seen.append)
        self.assertEqual(seen, results)

    def test_a_seeded_point_is_held_to_the_same_acknowledgement_on_the_fleet(self):
        ack = "Seed value for random number generator is set to 42\n"
        listing = "".join(
            line + "\n"
            for line in (
                "\t1 : .param vdd_val=1.2",
                "\t2 : vvdd vdd 0 dc 1.2",
                "\t3 : r1 out 0 1k",
                "\t4 : .end",
            )
        )

        def seeded_run(stdout: str, attempt: int) -> list:
            self.workdir = self.root / f"run{attempt}"
            self.bundle = self.root / f"bundle{attempt}"
            units = {p.corner_id: {"streams": (stdout, "")} for p in self.points}
            results, _ = self.run_grid(fleet=FakeFleet(units=units), seed=42)
            return results

        results = seeded_run(NGSPICE_OUT, 1)
        self.assertEqual({r.status for r in results}, {"failed"})
        self.assertIn("did not acknowledge seed 42", results[0].message)
        results = seeded_run(ack + NGSPICE_OUT, 2)
        self.assertIn("printed no expanded deck for seed 42", results[0].message)
        results = seeded_run(ack + listing + NGSPICE_OUT, 3)
        self.assertEqual([r.status for r in results], ["ok"] * 3)
        self.assertEqual(
            [(r.seed, r.draw_set) for r in results],
            [(42, ("vvdd vdd 0 dc 1.2", "r1 out 0 1k"))] * 3,
        )
        self.assertTrue(all(r.draw_set_sha256 for r in results))
        deck = (self.bundle / "tt_27c_1.20v.spice").read_text()
        self.assertIn(".options seed=42 seedinfo", deck)
        self.assertIn("listing e", deck)


class EvidenceRecordTests(HarnessCase):
    def record(self, results) -> dict:
        return report_mod.build_record(
            self.tb,
            self.pdk,
            self.points,
            results,
            "ngspice-47",
            self.root,
            "20261216-000000-abc1234",
            "2026-12-16T00:00:00+00:00",
            1.0,
        )

    def test_a_batch_record_carries_the_job_id_and_backend(self):
        # The worker PDK block as a real fleet report carries it (2026-12-16):
        # no SOURCES stamp on the image, the release under `install`.
        fleet = FakeFleet(
            worker_pdk={"variant": "ihp-sg13g2", "install": {"version": "0.3.0"}}
        )
        results = runner.run_grid(
            self.tb, self.pdk, self.points, self.workdir, submitter=fleet
        )
        backend = self.record(results)["environment"]["backend"]
        self.assertEqual(
            (backend["resolved"], backend["job_id"], backend["source"]),
            ("batch", JOB_ID, "default"),
        )
        text = report_mod.render_markdown(self.record(results))
        self.assertIn(f"Backend: batch (klt sim job {JOB_ID}", text)
        self.assertIn("capacity wait 600 s", text)
        self.assertIn("Fleet worker PDK: ihp-sg13g2 (release 0.3.0", text)
        self.assertIn("submitting host", text)

    def test_a_local_record_says_local(self):
        record = self.record(
            [
                runner.PointResult(point=p, status="ok", measurements={"vout": 1.0})
                for p in self.points
            ]
        )
        self.assertEqual(
            record["environment"]["backend"],
            {"resolved": "local", "source": "default", "requested": None},
        )
        text = report_mod.render_markdown(record)
        self.assertIn("Backend: local", text)
        self.assertNotIn("klt sim job", text)
        self.assertNotIn("submitting host", text)

    def test_an_explicit_backend_is_recorded_as_requested(self):
        results = runner.run_grid(
            self.tb,
            self.pdk,
            self.points,
            self.workdir,
            submitter=FakeFleet(),
            backend="batch",
        )
        backend = self.record(results)["environment"]["backend"]
        self.assertEqual((backend["source"], backend["requested"]), ("flag", "batch"))
        self.assertIn(
            "explicit backend batch", report_mod.render_markdown(self.record(results))
        )


class CliTests(HarnessCase):
    def test_run_exposes_the_backend_choice(self):
        from harness import cli

        parser = cli.build_parser()
        self.assertEqual(parser.parse_args(["run", "x"]).backend, "auto")
        self.assertEqual(
            parser.parse_args(["run", "x", "--backend", "batch"]).backend, "batch"
        )
        self.assertEqual(
            parser.parse_args(["run", "x", "--backend", "local"]).backend, "local"
        )
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                parser.parse_args(["run", "x", "--backend", "remote"])
        self.assertEqual(caught.exception.code, 2)

    def test_selftest_keeps_both_of_its_grids_on_the_local_runner(self):
        from harness import cli

        grids = []

        def fake_grid(tb, pdk, points, workdir, **kwargs):
            grids.append(kwargs)
            return [
                runner.PointResult(point=p, status="ok", measurements={"vout": 1.0})
                for p in points
            ]

        args = argparse.Namespace(
            experiment="x",
            corners="tt,ss",
            jobs=1,
            workdir=str(self.root / "selftest"),
            allow_toolchain_drift=False,
        )
        with (
            mock.patch.object(cli, "load", return_value=self.tb),
            mock.patch.object(cli, "_resolve_pdk", return_value=self.pdk),
            mock.patch.object(
                cli, "_toolchain_preflight", return_value=("ngspice-47", {})
            ),
            mock.patch.object(cli, "run_grid", fake_grid),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            cli.cmd_selftest(args)
        self.assertEqual(len(grids), 2)
        self.assertEqual({g["backend"] for g in grids}, {"local"})

    def test_run_refuses_a_fleet_grid_before_reserving_a_record_when_klt_is_absent(
        self,
    ):
        from harness import cli

        reserved = []
        args = argparse.Namespace(
            experiment="x",
            corners="tt,ss",
            jobs=1,
            num_threads=0,
            workdir="",
            claim="",
            supersedes="",
            subset_reason="",
            no_write=True,
            sabotage=False,
            allow_toolchain_drift=False,
            backend="batch",
        )
        with (
            mock.patch.object(cli, "load", return_value=self.tb),
            mock.patch.object(cli, "_resolve_pdk", return_value=self.pdk),
            mock.patch.object(
                cli, "_toolchain_preflight", return_value=("ngspice-47", {})
            ),
            mock.patch.object(cli, "reserve_record_id", side_effect=reserved.append),
            mock.patch.object(cli, "_allocate_workspace", side_effect=reserved.append),
            mock.patch.object(cli.shutil, "which", return_value=None),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = cli.cmd_run(args)
        self.assertEqual(code, 1)
        self.assertIn("klt not found on PATH", err.getvalue())
        self.assertEqual(reserved, [])

    def _recorded_run(self, run_grid, err: io.StringIO) -> int:
        from harness import cli

        args = argparse.Namespace(
            experiment="x",
            corners="tt,ss",
            jobs=1,
            num_threads=0,
            workdir=str(self.root / "ws"),
            claim="",
            supersedes="",
            subset_reason="probe",
            no_write=False,
            sabotage=False,
            allow_toolchain_drift=False,
            backend="batch",
        )
        with (
            mock.patch.object(cli, "load", return_value=self.tb),
            mock.patch.object(cli, "_resolve_pdk", return_value=self.pdk),
            mock.patch.object(
                cli,
                "_toolchain_preflight",
                return_value=("ngspice-47", {"pinned": True, "conforms": True}),
            ),
            mock.patch.object(cli, "run_grid", run_grid),
            mock.patch.object(cli.shutil, "which", return_value="/usr/bin/klt"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err),
        ):
            return cli.cmd_run(args)

    def _record_fixture(self, release, engine, *args):
        from harness import cli

        sim = self.root / "sim"
        shutil.copytree(
            SIM_DIR / "ro-smoke" / "deck",
            sim / "ro-smoke" / "deck",
            ignore=shutil.ignore_patterns("_build", "_selftest"),
        )
        for config in ("pdk.json", "toolchain.json"):
            shutil.copyfile(SIM_DIR / config, sim / config)
        variant = _fake_pdk.write_fake_pdk(self.root / "pdk")
        worker_pdk = (
            {"variant": variant.name, "install": {"version": release}}
            if release
            else None
        )
        fleet = FakeFleet(
            worker_pdk=worker_pdk,
            engine_version=engine,
            stdout="m_swing_v = 1.1\nm_vout_max_v = 1.2\nm_i_supply_a = 1e-4\n",
        )
        scratch = self.root / "scratch"
        err = io.StringIO()
        with (
            _fake_pdk.env(variant),
            mock.patch.object(cli, "SIM_DIR", sim),
            mock.patch.object(cli, "ngspice_version", return_value="ngspice-47"),
            mock.patch.object(cli.shutil, "which", return_value="/usr/bin/klt"),
            mock.patch.object(klt_request, "submit", fleet),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(
                [
                    "run",
                    str(sim / "ro-smoke" / "deck"),
                    "--corners",
                    "tt,ss",
                    "--workdir",
                    str(scratch),
                    "--backend",
                    "batch",
                    "--subset-reason",
                    "test",
                    *args,
                ]
            )
        self.assertEqual(len(fleet.calls), 1, err.getvalue())
        experiment = sim / "ro-smoke"
        bundle = next((experiment / "corners").iterdir())
        records = list((experiment / "records").glob("*.md"))
        return code, err.getvalue(), fleet, bundle, records

    def test_a_recorded_fleet_run_binds_sg13g2_and_keeps_a_replayable_request(self):
        code, err, fleet, bundle, records = self._record_fixture("0.3.0", "47")
        self.assertEqual(code, 0, err)
        text = records[0].read_text()
        self.assertIn(f"Backend: batch (klt sim job {JOB_ID}", text)
        self.assertIn("capacity wait 600 s", text)
        self.assertIn("**satisfied** (submitting host and fleet worker)", text)
        self.assertFalse((bundle / "INCOMPLETE").exists())
        request = json.loads((bundle / klt_request.REQUEST_FILENAME).read_text())
        report = json.loads((bundle / klt_request.REPORT_FILENAME).read_text())
        self.assertEqual(request, fleet.calls[0]["request"])
        self.assertEqual(len(request["decks"]), 6)
        for deck, unit in zip(request["decks"], report["units"]):
            deck_path = bundle / deck["deck"]
            body = deck_path.read_text()
            section = "mos_" + deck["id"].split("_", 1)[0]
            self.assertIn(f'cornerMOSlv.lib" {section}\n', body)
            self.assertEqual(body.count("pre_osdi $PDK_ROOT/ihp-sg13g2/"), 4)
            fragment = deck_path.parent / "frozen" / "ro_smoke.sp"
            self.assertIn('.include "frozen/ro_smoke.sp"', body)
            self.assertEqual(
                fragment.read_bytes(),
                (SIM_DIR / "ro-smoke/deck/ro_smoke.sp").read_bytes(),
            )
            self.assertEqual(sha256(deck_path.read_bytes()), unit["deck_sha256"])

    def test_worker_drift_refuses_the_record_and_retains_the_report(self):
        code, err, _, bundle, records = self._record_fixture("0.2.0", "45")
        self.assertEqual(code, 3)
        self.assertIn("pinned 0.3.0, found 0.2.0", err)
        self.assertIn("pinned >= 46, found 45", err)
        self.assertFalse(records)
        self.assertTrue((bundle / klt_request.REPORT_FILENAME).is_file())
        self.assertIn(
            "fleet worker toolchain drift", (bundle / "INCOMPLETE").read_text()
        )

    def test_worker_drift_override_records_the_worker_mismatches(self):
        code, err, _, bundle, records = self._record_fixture(
            "0.2.0", "45", "--allow-toolchain-drift"
        )
        self.assertEqual(code, 0, err)
        text = records[0].read_text()
        self.assertIn("**DRIFTED** (submitting host and fleet worker)", text)
        self.assertIn("Fleet worker pdk: pinned 0.3.0, found 0.2.0", text)
        self.assertIn("Fleet worker ngspice: pinned >= 46, found 45", text)
        self.assertFalse((bundle / "INCOMPLETE").exists())

    def test_missing_worker_provenance_cannot_satisfy_the_pins(self):
        code, err, _, _, records = self._record_fixture(None, None)
        self.assertEqual(code, 3)
        self.assertIn("pinned 0.3.0, found unknown", err)
        self.assertIn("pinned >= 46, found unknown", err)
        self.assertFalse(records)

    def test_a_failed_submission_leaves_an_incomplete_bundle_and_no_record(self):
        def refused(*args, **kwargs):
            raise klt_request.KltSimError(
                "klt sim exited 1: batch_no_capacity: no Spot capacity",
                code=1,
                envelope={"code": "batch_no_capacity"},
            )

        err = io.StringIO()
        self.assertEqual(self._recorded_run(refused, err), 1)
        self.assertIn("batch_no_capacity: no Spot capacity", err.getvalue())
        self.assertIn("resubmit the run later", err.getvalue())
        bundle = next((self.root / "corners").iterdir())
        self.assertIn("batch submission failed", (bundle / "INCOMPLETE").read_text())
        self.assertFalse((self.root / "records").exists())

#!/usr/bin/env python3
"""Hermetic unit tests for ``sim/harness/sg13g2.py`` (SG13G2 binding).

Standard library only, no simulator and no PDK install: every PDK is the
fake tree ``_fake_pdk.py`` writes to a temporary directory, and the OSDI
capability probe runs against an injected ``run``.  The committed
``sim/pdk.json`` and ``sim/toolchain.json`` are read from the real tree.
"""

from __future__ import annotations

import ast
import shutil
import subprocess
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
import harness.report as report  # noqa: E402
import harness.runner as runner  # noqa: E402
import harness.sg13g2 as sg13g2  # noqa: E402
import harness.testbench as testbench  # noqa: E402
import harness.toolchain as toolchain_mod  # noqa: E402

PINS = {"pdk_version": "0.3.0", "ngspice_min_major": 46, "python_min": "3.9"}


def _sim_dir(root: Path, *, osdi=("psp103.osdi",), name="sg13g2") -> Path:
    import json

    sim = root / "sim"
    sim.mkdir(parents=True, exist_ok=True)
    config = {
        "name": name,
        "default_variant": _fake_pdk.VARIANT,
        "model_lib": f"{_fake_pdk.MODELS}/cornerMOSlv.lib",
    }
    if osdi is not None:
        config["osdi"] = list(osdi)
    (sim / "pdk.json").write_text(json.dumps(config))
    return sim


class CornerBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        sg13g2.register_corners()

    def test_generic_corners_are_bound_to_the_lv_sections(self):
        for name, section in sg13g2.LV_SECTIONS.items():
            with self.subTest(corner=name):
                self.assertEqual(corners.CORNERS[name].sections, (section,))
                self.assertEqual(
                    corners.CORNERS[name + "_mismatch"].sections,
                    (section + "_mismatch",),
                )

    def test_sets_are_registered(self):
        self.assertEqual(corners.CORNER_SETS["mos"], ("tt", "ff", "ss", "fs", "sf"))
        self.assertEqual(
            corners.CORNER_SETS["mos_mismatch"],
            tuple(f"{c}_mismatch" for c in ("tt", "ff", "ss", "fs", "sf")),
        )
        self.assertEqual(corners.CORNER_SETS["smoke"], ("tt", "ss", "tt_mismatch"))
        self.assertEqual(
            [c.name for c in corners.resolve_corners(["smoke"])],
            ["tt", "ss", "tt_mismatch"],
        )

    def test_registering_twice_changes_nothing(self):
        before = {k: v for k, v in corners.CORNER_SETS.items()}
        sg13g2.register_corners()
        self.assertEqual(corners.CORNER_SETS, before)

    def test_sabotage_still_forces_the_typical_section(self):
        sabotaged = corners.sabotage(corners.resolve_corners(["ss"]))
        self.assertEqual(sabotaged[0].sections, ("mos_tt",))


class CornerMatrixTests(unittest.TestCase):
    def setUp(self):
        sg13g2.register_corners()
        self.tb = testbench.Testbench(SIM_DIR, "matrix", SIM_DIR / "matrix.sp")
        self.mos = corners.resolve_corners(["mos"])
        self.rails = [1.08, 1.20, 1.32]
        self.points = corners.build_grid(self.mos, [-40, 25, 125], self.rails)

    def test_default_grid_covers_all_45_specified_tuples(self):
        defaults = corners.build_grid(
            corners.resolve_corners(self.tb.corners), self.tb.temperatures_c,
            corners.supply_points(self.tb.nominal_supply_v, self.tb.supply_tolerance),
        )
        self.assertEqual(defaults, self.points)
        result = report.matrix_conformance(self.tb, self.points)
        self.assertTrue(result["full"], result["missing"])
        self.assertEqual(result["coverage"]["observed"], 45)

    def test_each_required_tuple_must_be_present(self):
        for i, point in enumerate(self.points):
            with self.subTest(point=point.corner_id):
                partial = self.points[:i] + self.points[i + 1:]
                result = report.matrix_conformance(self.tb, partial)
                self.assertFalse(result["full"])
                self.assertEqual(result["coverage"]["absent_samples"], [
                    {"corner": point.corner.name, "temp_c": point.temp_c, "vdd": point.vdd},
                ])

    def test_manifest_overrides_cannot_redefine_full_coverage(self):
        for names, temperatures, nominal, missing in (
            (["mos"], [-40, 27, 125], 1.2, 15),
            (["tt", "ff", "ss", "fs"], [-40, 25, 125], 1.2, 9),
            (["mos"], [-40, 25, 125], 1.8, 45),
        ):
            with self.subTest(corners=names, temps=temperatures, nominal=nominal):
                self.tb.corners = tuple(names)
                self.tb.temperatures_c = tuple(temperatures)
                self.tb.nominal_supply_v = nominal
                grid = corners.build_grid(
                    corners.resolve_corners(names), temperatures, corners.supply_points(nominal),
                )
                result = report.matrix_conformance(self.tb, grid)
                self.assertFalse(result["full"])
                self.assertEqual(result["coverage"]["absent"], missing)


class PdkBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.variant = _fake_pdk.write_fake_pdk(self.root)

    def test_pdk_is_bound_with_release_and_osdi_models(self):
        sim = _sim_dir(self.root, osdi=("psp103.osdi", "r3_cmc.osdi"))
        with _fake_pdk.env(self.variant):
            pdk = sg13g2.find_sg13g2_pdk(sim)
        self.assertIsInstance(pdk, sg13g2.Sg13g2Pdk)
        self.assertEqual(
            (pdk.version, pdk.variant, pdk.source),
            ("0.3.0", _fake_pdk.VARIANT, "SG13G2_PDK_PATH"),
        )
        self.assertEqual(pdk.osdi_names, ("psp103.osdi", "r3_cmc.osdi"))
        self.assertEqual(pdk.missing_osdi(), [])
        self.assertEqual(
            pdk.pre_osdi_lines(),
            [
                f"pre_osdi {self.variant / _fake_pdk.OSDI / 'psp103.osdi'}",
                f"pre_osdi {self.variant / _fake_pdk.OSDI / 'r3_cmc.osdi'}",
            ],
        )

    def test_default_osdi_list_is_the_four_model_convention(self):
        sim = _sim_dir(self.root, osdi=None)
        with _fake_pdk.env(self.variant):
            pdk = sg13g2.find_sg13g2_pdk(sim)
        self.assertEqual(pdk.osdi_names, sg13g2.REQUIRED_OSDI)
        self.assertEqual(pdk.missing_osdi(), [])

    def test_missing_osdi_models_are_named(self):
        sim = _sim_dir(self.root, osdi=("psp103.osdi", "absent.osdi"))
        with _fake_pdk.env(self.variant):
            pdk = sg13g2.find_sg13g2_pdk(sim)
        self.assertEqual(pdk.missing_osdi(), ["absent.osdi"])
        self.assertIn("absent.osdi", "; ".join(sg13g2.osdi_status(pdk, (True, "ok"))))

    def test_release_marker_absent_or_blank_reads_unknown(self):
        sim = _sim_dir(self.root)
        (self.variant / ".fetched-version").write_text("\n")
        with _fake_pdk.env(self.variant):
            self.assertEqual(sg13g2.find_sg13g2_pdk(sim).version, "unknown")

    def test_custom_release_marker_is_honoured(self):
        import json

        sim = _sim_dir(self.root)
        (self.variant / "RELEASE").write_text("1.2.3\nignored\n")
        config = json.loads((sim / "pdk.json").read_text())
        config["release_marker"] = "RELEASE"
        (sim / "pdk.json").write_text(json.dumps(config))
        with _fake_pdk.env(self.variant):
            self.assertEqual(sg13g2.find_sg13g2_pdk(sim).version, "1.2.3")

    def test_malformed_osdi_config_is_refused(self):
        sim = _sim_dir(self.root, osdi=None)
        (sim / "pdk.json").write_text(
            '{"name": "sg13g2", "model_lib": "x.lib", "osdi": "psp103.osdi"}'
        )
        with _fake_pdk.env(self.variant), self.assertRaises(pdk_mod.PdkConfigError):
            sg13g2.find_sg13g2_pdk(sim)

    def test_missing_pdk_raises_the_core_error(self):
        sim = _sim_dir(self.root)
        with _fake_pdk.env(self.root / "nowhere"):
            with self.assertRaises(pdk_mod.PdkNotFound):
                sg13g2.find_sg13g2_pdk(sim)


class OsdiPreludeTests(unittest.TestCase):
    def _pdk(self, names: tuple[str, ...]) -> sg13g2.Sg13g2Pdk:
        return sg13g2.Sg13g2Pdk(
            name="sg13g2",
            path=Path("/pdk root/ihp-sg13g2"),
            variant="ihp-sg13g2",
            source="test",
            model_lib_rel="libs.tech/ngspice/models/cornerMOSlv.lib",
            osdi_names=names,
        )

    def test_prelude_is_a_control_block_of_unquoted_pre_osdi_lines(self):
        prelude = sg13g2.osdi_prelude(self._pdk(("psp103.osdi",)))
        self.assertEqual(
            prelude,
            [
                ".control",
                "pre_osdi /pdk root/ihp-sg13g2/libs.tech/ngspice/osdi/psp103.osdi",
                ".endc",
            ],
        )

    def test_no_osdi_models_means_no_prelude(self):
        self.assertEqual(sg13g2.osdi_prelude(self._pdk(())), [])

    def test_committed_pdk_json_names_what_the_binding_expects(self):
        import json

        config = json.loads((SIM_DIR / "pdk.json").read_text())
        self.assertEqual(config["name"], "sg13g2")
        self.assertEqual(config["default_variant"], sg13g2.VARIANT)
        self.assertEqual(
            config["model_lib"], "libs.tech/ngspice/models/cornerMOSlv.lib"
        )
        self.assertEqual(config["release_marker"], sg13g2.RELEASE_MARKER)
        self.assertEqual(tuple(config["osdi"]), sg13g2.REQUIRED_OSDI)


class OsdiSupportProbeTests(unittest.TestCase):
    @staticmethod
    def _run(output: str, returncode: int = 0):
        def run(argv, **kwargs):
            self_argv = argv
            assert self_argv[1:2] == ["-b"], self_argv
            return subprocess.CompletedProcess(
                argv, returncode, stdout=output, stderr=""
            )

        return run

    def test_a_ngspice_without_the_command_is_reported_unsupported(self):
        supported, detail = sg13g2.ngspice_osdi_support(
            which=lambda name: "/usr/bin/ngspice",
            run=self._run(
                "pre_osdi: no such command available in ngspice\nngspice-26 done\n"
            ),
        )
        self.assertFalse(supported)
        self.assertIn("no such command available", detail)

    def test_a_ngspice_with_the_command_is_reported_supported_even_when_the_file_is_missing(
        self,
    ):
        supported, detail = sg13g2.ngspice_osdi_support(
            which=lambda name: "/usr/bin/ngspice",
            run=self._run(
                'Error opening osdi lib "sg13g2-osdi-capability-probe.osdi": No such file or directory!\n',
                1,
            ),
        )
        self.assertTrue(supported)
        self.assertIn("exit 1", detail)

    def test_missing_ngspice_raises(self):
        with self.assertRaises(runner.NgspiceMissing):
            sg13g2.ngspice_osdi_support(which=lambda name: None, run=self._run(""))

    def test_a_hung_probe_is_bounded(self):
        def run(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        with self.assertRaises(RuntimeError):
            sg13g2.ngspice_osdi_support(which=lambda name: "/usr/bin/ngspice", run=run)

    def test_installed_ngspice_answers_one_way_or_the_other(self):
        if not shutil.which("ngspice"):
            self.skipTest(
                "ngspice not installed: the real OSDI capability probe was not exercised"
            )
        supported, detail = sg13g2.ngspice_osdi_support()
        self.assertIsInstance(supported, bool)
        self.assertTrue(detail)


class ToolchainPinTests(unittest.TestCase):
    def test_committed_pins_validate_and_match_the_binding(self):
        pins = toolchain_mod.load_pins(SIM_DIR)
        self.assertEqual(set(pins), set(PINS))
        self.assertGreaterEqual(pins["ngspice_min_major"], 46)

    def test_a_drifted_release_or_old_ngspice_is_refused(self):
        drifts = toolchain_mod.check(
            "0.2.9", "ngspice-42", "3.12", toolchain_mod.load_pins(SIM_DIR)
        )
        self.assertEqual(sorted(d.tool for d in drifts), ["ngspice", "pdk"])

    def test_block_modules_parse_at_the_pinned_python_grammar(self):
        floor = toolchain_mod.load_pins(SIM_DIR)["python_min"]
        major, minor = (int(part) for part in floor.split(".")[:2])
        modules = sorted((SIM_DIR / "harness").glob("*.py"))
        self.assertGreaterEqual(len(modules), 10)
        for module in modules:
            with self.subTest(module=module.name):
                ast.parse(
                    module.read_text(),
                    filename=str(module),
                    feature_version=(major, minor),
                )


if __name__ == "__main__":
    unittest.main()

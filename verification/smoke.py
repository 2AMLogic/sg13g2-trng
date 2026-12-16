"""Digital smoke: the cocotb + Icarus bench for ``rtl/trng_health_test.v``.

Compiles the RTL health-test fixture with Icarus Verilog, runs the cocotb
bench in ``verification/health_test/`` and reports its JUnit results.  The
bench drives the three fixture streams of
``verification/health_test_fixture.json`` and requires the DUT's ``fault``
timing to equal the independent reference model's on every cycle.

No PDK is involved.  When cocotb or Icarus (``iverilog`` and ``vvp``) is not
installed the smoke SKIPS with a reason naming what is missing (exit 0);
``--require-tools`` turns that into a failure for an environment that is
supposed to exercise the RTL.  Any failing or erroring cocotb test, a
compile error, or a fixture whose cutoffs disagree with their derivation
formulas FAILS (exit 1).  The skip-or-fail discipline follows gf180-trng's
``sim/selftest.sh [--require-pdk]``.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import health_model as hm  # noqa: E402

RTL = REPO_ROOT / "rtl" / "trng_health_test.v"
BENCH_DIR = HERE / "health_test"
TEST_MODULE = "test_health_test"
REQUIRED_CASES = frozenset(
    {
        "test_healthy_stream_completes_with_fault_clear",
        "test_stuck_at_stream_trips_rct_at_the_configured_boundary",
        "test_biased_stream_trips_apt_inside_the_window_without_rct",
        "test_fault_is_sticky_until_reset",
    }
)
TOP = "trng_health_test"
FIXTURE = HERE / "health_test_fixture.json"
BUILD_PARENT = HERE / "_build"
TOOLS: tuple[str, ...] = ("iverilog", "vvp")
DEFINE_KEYS: dict[str, str] = {
    "TRNG_HEALTH_C_RCT": "c_rct",
    "TRNG_HEALTH_C_APT": "c_apt",
    "TRNG_HEALTH_W": "window",
}

EXIT_PASS, EXIT_FAIL, EXIT_USAGE = 0, 1, 2


class SmokeSkipped(Exception):
    """The bench cannot run here; ``reason`` says what is absent."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class FixtureError(ValueError):
    """The fixture configuration is missing, malformed or inconsistent."""


def load_fixture(path: Path = FIXTURE) -> dict:
    """Load ``health_test_fixture.json`` and check its cutoffs against the
    reference formulas (``health_model.c_rct`` / ``c_apt``)."""
    import json

    try:
        fixture = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise FixtureError(f"{path}: {exc}") from exc
    for key in ("window", "c_rct", "c_apt"):
        value = fixture.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise FixtureError(
                f"{path}: {key!r} must be a positive integer, got {value!r}"
            )
    if fixture["c_apt"] > fixture["window"]:
        raise FixtureError(
            f"{path}: c_apt exceeds the window (the APT degeneracy floor)"
        )
    try:
        expected = (
            hm.c_rct(fixture["assumed_h"], fixture["alpha"]),
            hm.c_apt(fixture["assumed_h"], fixture["alpha"], fixture["window"]),
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise FixtureError(
            f"{path}: cutoffs cannot be derived from assumed_h/alpha: {exc}"
        ) from exc
    if expected != (fixture["c_rct"], fixture["c_apt"]):
        raise FixtureError(
            f"{path}: cutoffs (c_rct={fixture['c_rct']}, c_apt={fixture['c_apt']}) disagree with "
            f"the reference formulas (c_rct={expected[0]}, c_apt={expected[1]}) at assumed_h="
            f"{fixture['assumed_h']}, alpha={fixture['alpha']}, window={fixture['window']}"
        )
    streams = fixture.get("streams")
    if not isinstance(streams, dict) or set(streams) != {
        "healthy",
        "stuck_at",
        "biased",
    }:
        raise FixtureError(
            f"{path}: 'streams' must hold exactly healthy, stuck_at and biased"
        )
    return fixture


def rtl_default_defines(text: str = None) -> dict[str, int]:
    """The ``TRNG_HEALTH_*`` default defines declared in the RTL."""
    text = RTL.read_text() if text is None else text
    found = {}
    for name in DEFINE_KEYS:
        match = re.search(rf"`define\s+{name}\s+(\d+)\s", text)
        if not match:
            raise FixtureError(f"{RTL}: no `define {name} default found")
        found[name] = int(match.group(1))
    return found


def rtl_defaults_match(fixture: dict) -> list[str]:
    """Ways the RTL's default defines disagree with the fixture (empty: none)."""
    defaults = rtl_default_defines()
    return [
        f"{name}: RTL default {defaults[name]} != fixture {fixture[key]}"
        for name, key in DEFINE_KEYS.items()
        if defaults[name] != fixture[key]
    ]


def cocotb_available() -> bool:
    """Is the cocotb Python package importable?  Its runner is
    ``cocotb_tools.runner`` on 2.x and ``cocotb.runner`` on 1.9; both are
    looked up at run time by :func:`_get_runner`."""
    return importlib.util.find_spec("cocotb") is not None


def prerequisites(*, which=shutil.which, cocotb=cocotb_available) -> None:
    """Raise :class:`SmokeSkipped` naming every missing prerequisite."""
    missing = [f"{name} not found on PATH" for name in TOOLS if not which(name)]
    if not cocotb():
        missing.append(
            "the cocotb Python package is not importable (pip install cocotb)"
        )
    if missing:
        raise SmokeSkipped("; ".join(missing))


def defines(fixture: dict) -> dict[str, int]:
    """The fixture's cutoffs and window as ``TRNG_HEALTH_*`` define values.

    The values are ``int`` on purpose (``load_fixture`` has already checked
    that).  cocotb 1.9's runner interpolates a define as ``-DNAME=<value>``,
    but cocotb 2.x's renders it as a SystemVerilog literal and quotes a
    ``str``: ``"41"`` then reaches the RTL as the *string* ``"41"``, the
    packed ASCII constant 13361, not the cutoff 41 -- and no fault case can
    trip against it.
    """
    return {name: fixture[key] for name, key in DEFINE_KEYS.items()}


def parse_results(xml_path: Path) -> dict:
    """Counts and failing test names from a cocotb JUnit (xUnit) report."""
    root = ET.parse(xml_path).getroot()
    cases = list(root.iter("testcase"))
    failed = [c.get("name", "?") for c in cases if c.find("failure") is not None]
    errored = [c.get("name", "?") for c in cases if c.find("error") is not None]
    skipped = [c.get("name", "?") for c in cases if c.find("skipped") is not None]
    return {
        "tests": len(cases),
        "failures": len(failed),
        "errors": len(errored),
        "skipped": len(skipped),
        "failed": failed + errored,
        "names": [c.get("name", "?") for c in cases],
    }


def run_smoke(
    build_dir: Path | None = None,
    *,
    fixture_path: Path = FIXTURE,
    which=shutil.which,
    cocotb=cocotb_available,
    run_tests=None,
) -> dict:
    """Run the bench and return its report; ``status`` is ``pass``, ``fail`` or ``skipped``."""
    report: dict = {"status": "fail", "exit": EXIT_FAIL, "rtl": str(RTL), "checks": []}
    try:
        fixture = load_fixture(fixture_path)
        report["fixture"] = {
            "window": fixture["window"],
            "assumed_h": fixture["assumed_h"],
            "alpha": fixture["alpha"],
            "c_rct": fixture["c_rct"],
            "c_apt": fixture["c_apt"],
        }
    except FixtureError as exc:
        report["checks"].append(
            {"name": "fixture_consistent", "pass": False, "detail": str(exc)}
        )
        return report
    report["checks"].append(
        {
            "name": "fixture_consistent",
            "pass": True,
            "detail": "cutoffs match health_model.c_rct / c_apt",
        }
    )

    drift = rtl_defaults_match(fixture)
    report["checks"].append(
        {
            "name": "rtl_defaults_match_fixture",
            "pass": not drift,
            "detail": "; ".join(drift)
            or "RTL TRNG_HEALTH_* defaults equal the fixture",
        }
    )

    try:
        prerequisites(which=which, cocotb=cocotb)
    except SmokeSkipped as exc:
        report["status"] = "skipped"
        report["exit"] = (
            EXIT_PASS if all(c["pass"] for c in report["checks"]) else EXIT_FAIL
        )
        report["skip_reason"] = exc.reason
        return report

    build = _allocate_build_dir(build_dir)
    report["build_dir"] = str(build)
    if run_tests is None:
        results = _run_cocotb(fixture, build)
    else:
        results = run_tests(fixture, build)
    report.update(results)
    missing = sorted(REQUIRED_CASES.difference(results["names"]))
    failed_count = results["failures"] + results["errors"]
    passed_count = max(0, results["tests"] - failed_count - results["skipped"])
    details = [f"{passed_count}/{results['tests']} cocotb tests passed"]
    if results["failed"]:
        details.append(f"failed: {', '.join(results['failed'])}")
    if results["skipped"]:
        details.append(f"skipped: {results['skipped']}")
    if missing:
        details.append(f"missing required cases: {', '.join(missing)}")
    report["checks"].append(
        {
            "name": "cocotb_bench",
            "pass": not (missing or failed_count or results["skipped"]),
            "detail": "; ".join(details),
        }
    )
    ok = all(c["pass"] for c in report["checks"])
    report["status"] = "pass" if ok else "fail"
    report["exit"] = EXIT_PASS if ok else EXIT_FAIL
    return report


def _allocate_build_dir(build_dir: Path | None) -> Path:
    import datetime as _dt
    import tempfile

    parent = Path(build_dir or BUILD_PARENT)
    parent.mkdir(parents=True, exist_ok=True)
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path(tempfile.mkdtemp(prefix=f"smoke-{stamp}-", dir=parent))


def _get_runner():
    try:
        from cocotb_tools.runner import get_runner
    except ImportError:
        from cocotb.runner import get_runner
    return get_runner


def _find_results(build: Path) -> Path | None:
    """The JUnit file cocotb wrote: ``results.xml`` normally; launched from
    inside pytest cocotb 2.x names it ``<test>.results.xml`` and cocotb 1.9
    ``<test>.None`` (it interpolates an unset default)."""
    candidates = [
        p
        for p in Path(build).iterdir()
        if p.is_file()
        and (
            p.name == "results.xml"
            or p.name.endswith(".results.xml")
            or p.name.endswith(".None")
        )
    ]
    return max(candidates, key=lambda p: p.stat().st_mtime) if candidates else None


def _run_cocotb(fixture: dict, build: Path) -> dict:
    """Build with Icarus, run the bench in ``build``, and turn cocotb's JUnit
    report into counts.  The bench module is found through ``sys.path``
    (cocotb 1.x forwards it as the simulator's ``PYTHONPATH``) and through
    ``extra_env`` (cocotb 2.x); ``results_xml`` is deliberately not passed
    because cocotb 1.x refuses it under pytest."""
    runner = _get_runner()("icarus")
    if str(BENCH_DIR) not in sys.path:
        sys.path.insert(0, str(BENCH_DIR))
    try:
        runner.build(
            sources=[RTL],
            hdl_toplevel=TOP,
            build_dir=build,
            defines=dict(defines(fixture), TRNG_HEALTH_C_RCT=42),
            timescale=("1ns", "1ps"),
            always=True,
        )
        runner.test(
            test_module=TEST_MODULE,
            hdl_toplevel=TOP,
            test_dir=build,
            build_dir=build,
            timescale=("1ns", "1ps"),
            extra_env={
                "PYTHONPATH": os.pathsep.join(
                    [str(BENCH_DIR), os.environ.get("PYTHONPATH", "")]
                )
            },
        )
    except Exception as exc:  # cocotb raises on a failed run; the XML still says why
        if _find_results(build) is None:
            return {
                "tests": 0,
                "failures": 0,
                "errors": 1,
                "skipped": 0,
                "failed": [f"cocotb: {type(exc).__name__}: {exc}"],
                "names": [],
            }
    results_xml = _find_results(build)
    if results_xml is None:
        return {
            "tests": 0,
            "failures": 0,
            "errors": 1,
            "skipped": 0,
            "failed": [
                f"cocotb wrote no JUnit report into {build} (see the simulator output above)"
            ],
            "names": [],
        }
    return parse_results(results_xml)


def format_report(report: dict) -> str:
    lines = ["== sg13g2-trng digital smoke (cocotb + Icarus) =="]
    if "fixture" in report:
        f = report["fixture"]
        lines.append(
            f"fixture: window {f['window']}, H {f['assumed_h']}, alpha {f['alpha']:g} -> "
            f"c_rct {f['c_rct']}, c_apt {f['c_apt']} (FIXTURE values, not ratified)"
        )
    for check in report["checks"]:
        lines.append(
            f"  {'PASS' if check['pass'] else 'FAIL'}  {check['name']}: {check['detail']}"
        )
    if report["status"] == "skipped":
        lines.append(f"SKIP: cocotb bench -- {report['skip_reason']}")
    elif "build_dir" in report:
        lines.append(f"build dir: {report['build_dir']}")
    lines.append(f"RESULT: {report['status'].upper()}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 verification/smoke.py",
        description="sg13g2-trng digital smoke: cocotb + Icarus bench of the RCT/APT health-test fixture.",
    )
    parser.add_argument(
        "--build-dir",
        default=None,
        help="parent for build artifacts (default: verification/_build)",
    )
    parser.add_argument(
        "--require-tools",
        action="store_true",
        help="fail instead of skipping when cocotb or Icarus is missing",
    )
    parser.add_argument(
        "--json", action="store_true", help="print the full report as JSON"
    )
    args = parser.parse_args(argv)
    report = run_smoke(args.build_dir)
    if args.json:
        import json

        print(json.dumps(report, indent=2))
    else:
        print(format_report(report))
    if args.require_tools and report["status"] == "skipped":
        print(f"FAIL (--require-tools): {report['skip_reason']}", file=sys.stderr)
        return EXIT_FAIL
    return report["exit"]


if __name__ == "__main__":
    sys.exit(main())

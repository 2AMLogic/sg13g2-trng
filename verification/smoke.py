"""Digital smoke: the cocotb + Icarus benches for the RTL under ``rtl/``.

Two benches, each compiled with Icarus Verilog and run by cocotb, then a
negative control:

* ``cocotb_bench`` -- ``rtl/trng_health_test.v`` from ``verification/health_test/``:
  the three fixture streams of ``verification/health_test_fixture.json`` are
  driven and the DUT's ``fault`` timing must equal the independent reference
  model's on every cycle.
* ``conditioner_bench`` -- ``rtl/trng_conditioner.v`` from
  ``verification/conditioner/``: every conditioned word must equal the
  normative behavioural model's (``verification/conditioner_model.py``) --
  the DR-0001 known-answer vector, no fewer than 10**4 randomized blocks
  read from a vector file this runner writes, backpressure and the restart
  (flush) rule.
* ``conditioner_negative_control`` -- the conditioner RTL is built twice
  more with a planted fault, a wrong polynomial and a missing state clear,
  and the bench must observe the expected readback mismatch for each.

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
import json
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import conditioner_model as cm  # noqa: E402
import health_model as hm  # noqa: E402

RTL = REPO_ROOT / "rtl" / "trng_health_test.v"
REQUIRED_CASES = frozenset(
    {
        "test_healthy_stream_completes_with_fault_clear",
        "test_stuck_at_stream_trips_rct_at_the_configured_boundary",
        "test_biased_stream_trips_apt_inside_the_window_without_rct",
        "test_fault_is_sticky_until_reset",
    }
)
CONDITIONER_RANDOM_CASE = "test_random_blocks_match_the_model"
CONDITIONER_CASES = frozenset(
    {
        "test_known_answer_block",
        CONDITIONER_RANDOM_CASE,
        "test_a_word_depends_only_on_its_own_block",
        "test_backpressure_holds_the_head_word_and_valid",
        "test_a_full_fifo_takes_no_sample_until_a_slot_frees",
        "test_flush_on_a_ready_edge_transfers_no_word",
        "test_flush_clears_a_partial_block",
        "test_random_handshake_matches_the_model_cycle_by_cycle",
    }
)
FIXTURE = HERE / "health_test_fixture.json"
BUILD_PARENT = HERE / "_build"
TOOLS: tuple[str, ...] = ("iverilog", "vvp")
TIMESCALE = ("1ns", "1ps")
DEFINE_KEYS: dict[str, str] = {
    "TRNG_HEALTH_C_RCT": "c_rct",
    "TRNG_HEALTH_C_APT": "c_apt",
    "TRNG_HEALTH_W": "window",
}
#: The conditioner bench's randomized blocks: SHA-256 counter-mode vectors
#: from ``conditioner_model.uniform_blocks``, written to a file the bench
#: reads in the simulator.
CONDITIONER_SEED = 23
CONDITIONER_BLOCKS = 10_000
#: Textual edits that plant a fault in ``rtl/trng_conditioner.v``: the
#: anchor, which must occur exactly once in the RTL, and its faulty form.
PLANTED_FAULTS: dict[str, tuple[str, str]] = {
    "wrong_polynomial": ("32'hEDB88320", "32'hEDB88321"),
    "no_state_clear": ("last ? 32'b0 : crc_next", "crc_next"),
}
# The first mismatching block in the randomized test, numbered from zero.
FAULT_MISMATCH_BLOCKS = {"wrong_polynomial": 0, "no_state_clear": 1}

EXIT_PASS, EXIT_FAIL, EXIT_USAGE = 0, 1, 2


class SmokeSkipped(Exception):
    """The bench cannot run here; ``reason`` says what is absent."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class FixtureError(ValueError):
    """The fixture configuration is missing, malformed or inconsistent."""


@dataclass(frozen=True)
class Bench:
    """One cocotb module run against one top, and the check it reports as."""

    name: str
    check: str
    rtl: Path
    hdl_sources: tuple[Path, ...]
    top: str
    module: str
    bench_dir: Path
    required_cases: frozenset[str]
    define_keys: tuple[tuple[str, str], ...] = ()
    vector_words: int = 0

    def sources(self, rtl: Path | None = None) -> list[Path]:
        """The build's sources, with the DUT replaced by ``rtl`` when given."""
        if rtl is None:
            return list(self.hdl_sources)
        return [rtl if source == self.rtl else source for source in self.hdl_sources]

    def defines(self, fixture: dict) -> dict[str, int]:
        """The ``TRNG_HEALTH_*`` defines the fixture hands this bench (none
        for a bench whose RTL carries no fixture values).

        The values are ``int`` on purpose (``load_fixture`` has already
        checked that).  cocotb 1.9's runner interpolates a define as
        ``-DNAME=<value>``, but cocotb 2.x's renders it as a SystemVerilog
        literal and quotes a ``str``: ``"41"`` then reaches the RTL as the
        *string* ``"41"``, the packed ASCII constant 13361, not the cutoff
        41 -- and no fault case can trip against it.
        """
        return {name: fixture[key] for name, key in self.define_keys}


@dataclass(frozen=True)
class Run:
    """One build-and-simulate of a bench: on the committed RTL, or on a
    planted-fault copy of it when ``fault`` is set."""

    bench: Bench
    build: Path
    fault: str | None = None
    defines: dict[str, int] | None = None


HEALTH_TEST = Bench(
    name="health_test",
    check="cocotb_bench",
    rtl=RTL,
    hdl_sources=(RTL,),
    top="trng_health_test",
    module="test_health_test",
    bench_dir=HERE / "health_test",
    required_cases=REQUIRED_CASES,
    define_keys=tuple(DEFINE_KEYS.items()),
)
CONDITIONER = Bench(
    name="conditioner",
    check="conditioner_bench",
    rtl=REPO_ROOT / "rtl" / "trng_conditioner.v",
    hdl_sources=(
        HERE / "conditioner" / "trng_conditioner_bench.v",
        REPO_ROOT / "rtl" / "trng_conditioner.v",
    ),
    top="trng_conditioner_bench",
    module="test_conditioner",
    bench_dir=HERE / "conditioner",
    required_cases=CONDITIONER_CASES,
    vector_words=4 * CONDITIONER_BLOCKS,
)
BENCHES = (HEALTH_TEST, CONDITIONER)


def load_fixture(path: Path = FIXTURE) -> dict:
    """Load ``health_test_fixture.json`` and check its cutoffs against the
    reference formulas (``health_model.c_rct`` / ``c_apt``)."""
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


def defines(fixture: dict) -> dict[str, int]:
    """The fixture's cutoffs and window as ``TRNG_HEALTH_*`` define values."""
    return HEALTH_TEST.defines(fixture)


def write_conditioner_vectors(path: Path) -> int:
    """Write the conditioner bench's randomized blocks to ``path`` for the
    simulator to read: one 32-bit word of samples per line, least-significant
    bit first.  Returns the word count."""
    blocks = cm.uniform_blocks(CONDITIONER_SEED, CONDITIONER_BLOCKS)
    words = cm.pack_words(bit for block in blocks for bit in block)
    path.write_text("".join(f"{word:08x}\n" for word in words))
    return len(words)


def plant_fault(text: str, fault: str) -> str:
    """``text`` (the conditioner RTL) with ``fault`` planted: a copy the
    bench must fail on.  The anchor has to occur exactly once, so the edit
    is a real single-site change and never a silent no-op."""
    try:
        anchor, replacement = PLANTED_FAULTS[fault]
    except KeyError as exc:
        raise ValueError(
            f"unknown planted fault {fault!r}: choose from {sorted(PLANTED_FAULTS)}"
        ) from exc
    if text.count(anchor) != 1:
        raise FixtureError(
            f"cannot plant {fault!r}: {anchor!r} occurs {text.count(anchor)} times "
            "in rtl/trng_conditioner.v, expected exactly once"
        )
    return text.replace(anchor, replacement)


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
    run_bench=None,
) -> dict:
    """Run both benches and the negative control; ``status`` is ``pass``,
    ``fail`` or ``skipped``.  ``run_bench`` replaces the simulator (it
    receives each :class:`Run` and returns a JUnit-style result dict)."""
    run_bench = run_bench or _run_cocotb
    report: dict = {
        "status": "fail",
        "exit": EXIT_FAIL,
        "benches": {},
        "planted_faults": {},
        "checks": [],
    }
    try:
        fixture = load_fixture(fixture_path)
    except FixtureError as exc:
        report["checks"].append(
            {"name": "fixture_consistent", "pass": False, "detail": str(exc)}
        )
        return report
    report["fixture"] = {
        "window": fixture["window"],
        "assumed_h": fixture["assumed_h"],
        "alpha": fixture["alpha"],
        "c_rct": fixture["c_rct"],
        "c_apt": fixture["c_apt"],
    }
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

    for bench in BENCHES:
        run = Run(bench, _allocate_build_dir(build_dir), defines=bench.defines(fixture))
        results = run_bench(run)
        report["benches"][bench.name] = {
            "rtl": str(bench.rtl),
            "build_dir": str(run.build),
            **results,
        }
        report["checks"].append(_bench_check(bench, results))

    for fault in PLANTED_FAULTS:
        run = Run(CONDITIONER, _allocate_build_dir(build_dir), fault=fault)
        results = run_bench(run)
        report["planted_faults"][fault] = {"build_dir": str(run.build), **results}
    report["checks"].append(_negative_control_check(report["planted_faults"]))

    ok = all(c["pass"] for c in report["checks"])
    report["status"] = "pass" if ok else "fail"
    report["exit"] = EXIT_PASS if ok else EXIT_FAIL
    return report


def _bench_check(bench: Bench, results: dict) -> dict:
    """The check entry for one bench: every required case present and
    passed, nothing failed, errored or skipped."""
    missing = sorted(bench.required_cases.difference(results["names"]))
    failed_count = results["failures"] + results["errors"]
    passed_count = max(0, results["tests"] - failed_count - results["skipped"])
    details = [f"{passed_count}/{results['tests']} cocotb tests passed"]
    if results["failed"]:
        details.append(f"failed: {', '.join(results['failed'])}")
    if results["skipped"]:
        details.append(f"skipped: {results['skipped']}")
    if missing:
        details.append(f"missing required cases: {', '.join(missing)}")
    return {
        "name": bench.check,
        "pass": not (missing or failed_count or results["skipped"]),
        "detail": "; ".join(details),
    }


def _caught(fault: str, results: dict) -> bool:
    """Did the randomized test fail on the expected word comparison?"""
    ran_all = CONDITIONER_CASES <= set(results["names"])
    mismatch = results.get("word_mismatch")
    return (
        ran_all
        and results["errors"] == 0
        and results["skipped"] == 0
        and CONDITIONER_RANDOM_CASE in results["failed"]
        and mismatch is not None
        and mismatch["block"] == FAULT_MISMATCH_BLOCKS.get(fault)
        and mismatch["actual"] != mismatch["expected"]
    )


def _negative_control_check(runs: dict[str, dict]) -> dict:
    """The check entry for the expected mismatch on each planted fault."""
    ok = set(runs) == set(PLANTED_FAULTS)
    details = []
    for fault, results in runs.items():
        if _caught(fault, results):
            mismatch = results["word_mismatch"]
            details.append(
                f"{fault}: mismatch at randomized block {mismatch['block']} "
                f"(RTL 0x{mismatch['actual']:08X}, model 0x{mismatch['expected']:08X})"
            )
        else:
            ok = False
            details.append(
                f"{fault}: NOT caught ({results['failures']} failures, "
                f"{results['errors']} errors, {results['skipped']} skipped in "
                f"{results['tests']} cases)"
            )
    return {
        "name": "conditioner_negative_control",
        "pass": ok,
        "detail": "; ".join(details),
    }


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


_NO_RESULTS = {
    "tests": 0,
    "failures": 0,
    "errors": 1,
    "skipped": 0,
    "failed": ["cocotb wrote no JUnit report"],
    "names": [],
}


def _run_cocotb(run: Run) -> dict:
    """Build with Icarus, run the bench in ``run.build``, and turn cocotb's
    JUnit report into counts.  The bench module is found through ``sys.path``
    (cocotb 1.x forwards it as the simulator's ``PYTHONPATH``) and through
    ``extra_env`` (cocotb 2.x); ``results_xml`` is deliberately not passed
    because cocotb 1.x refuses it under pytest."""
    bench = run.bench
    runner = _get_runner()("icarus")
    if str(bench.bench_dir) not in sys.path:
        sys.path.insert(0, str(bench.bench_dir))
    rtl: Path | None = None
    extra_env = {}
    plusargs: list[str] = []
    mismatch_file = run.build / "word-mismatch.json"
    if run.fault is not None:
        rtl = run.build / f"{bench.top}-{run.fault}.v"
        rtl.write_text(plant_fault(bench.rtl.read_text(), run.fault))
    if bench.vector_words:
        vectors = run.build / "samples.hex"
        written = write_conditioner_vectors(vectors)
        if written > bench.vector_words:
            raise FixtureError(
                f"{vectors}: {written} words, the bench expects at most "
                f"{bench.vector_words}"
            )
        # Icarus reads the plusarg into a fixed-width Verilog register.
        # Both readers run in the build directory, so pass the basename.
        plusargs = [f"+samples={vectors.name}"]
        extra_env["TRNG_COND_SAMPLES"] = vectors.name
        extra_env["TRNG_COND_MISMATCH"] = mismatch_file.name
        mismatch_file.unlink(missing_ok=True)
    try:
        runner.build(
            sources=bench.sources(rtl),
            hdl_toplevel=bench.top,
            build_dir=run.build,
            defines=run.defines or {},
            timescale=TIMESCALE,
            always=True,
        )
        runner.test(
            test_module=bench.module,
            hdl_toplevel=bench.top,
            test_dir=run.build,
            build_dir=run.build,
            timescale=TIMESCALE,
            plusargs=plusargs,
            extra_env={
                "PYTHONPATH": os.pathsep.join(
                    [str(bench.bench_dir), os.environ.get("PYTHONPATH", "")]
                ),
                **extra_env,
            },
        )
    except Exception as exc:  # cocotb raises on a failed run; the XML still says why
        if _find_results(run.build) is None:
            return dict(_NO_RESULTS, failed=[f"cocotb: {type(exc).__name__}: {exc}"])
    results_xml = _find_results(run.build)
    if results_xml is None:
        return dict(
            _NO_RESULTS,
            failed=[
                f"cocotb wrote no JUnit report into {run.build} "
                "(see the simulator output above)"
            ],
        )
    results = parse_results(results_xml)
    if bench.vector_words and mismatch_file.is_file():
        results["word_mismatch"] = json.loads(mismatch_file.read_text())
    return results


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
    for name, run in report.get("benches", {}).items():
        lines.append(f"bench {name}: rtl {run['rtl']}, build dir: {run['build_dir']}")
    for fault, run in report.get("planted_faults", {}).items():
        lines.append(f"planted fault {fault}: build dir: {run['build_dir']}")
    if report["status"] == "skipped":
        lines.append(f"SKIP: cocotb bench -- {report['skip_reason']}")
    lines.append(f"RESULT: {report['status'].upper()}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 verification/smoke.py",
        description=(
            "sg13g2-trng digital smoke: the cocotb + Icarus benches of the "
            "RCT/APT health-test fixture and the CRC-32 conditioner."
        ),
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
        print(json.dumps(report, indent=2))
    else:
        print(format_report(report))
    if args.require_tools and report["status"] == "skipped":
        print(f"FAIL (--require-tools): {report['skip_reason']}", file=sys.stderr)
        return EXIT_FAIL
    return report["exit"]


if __name__ == "__main__":
    sys.exit(main())

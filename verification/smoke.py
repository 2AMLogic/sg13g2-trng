"""Digital smoke: the cocotb + Icarus benches for the RTL under ``rtl/``.

Four benches, each compiled with Icarus Verilog and run by cocotb, then two
negative controls:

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
* ``digital_bench`` and ``digital_small_bench`` -- ``rtl/trng_digital.v``
  from ``verification/digital/`` at two parameter sets: the spec's
  design-point cutoffs, and a small set.  On every cycle the DUT's pins must
  equal the independent cycle-level model's (``verification/digital_model.py``):
  the spec's block fault acceptance trace, the boundary and host-control
  cases, seeded random stimulus and a long randomized stream replayed
  through the model.
* ``digital_negative_control`` -- the digital RTL is built three more times
  with a planted fault, and for each the bench case that guards that
  behaviour must fail at its own named assertion.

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
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import conditioner_model as cm  # noqa: E402
import digital_model as dgm  # noqa: E402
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


class PlantedFault(NamedTuple):
    """A fault planted in the digital RTL: the single-site text edit, and
    the bench case and its named assertion that must fail on it."""

    anchor: str
    replacement: str
    case: str
    check: str


DIGITAL_RTL = REPO_ROOT / "rtl" / "trng_digital.v"
DIGITAL_CASES = frozenset(
    {
        "test_block_fault_acceptance_trace",
        "test_first_trip_on_a_ready_edge_transfers_nothing",
        "test_retrip_on_the_last_rerun_sample_latches_fault",
        "test_single_transient_trip_recovers_into_a_fresh_word",
        "test_raw_tap_is_never_gated",
        "test_test_req_on_a_ready_edge_transfers_nothing",
        "test_enabled_clear_fault_on_a_ready_edge_transfers_nothing",
        "test_each_ring_liveness_rct_trips_at_its_own_cutoff",
        "test_rct_and_apt_trip_at_their_cutoffs",
        "test_test_req_acceptance_rules",
        "test_a_trip_takes_priority_over_a_coincident_clear",
        "test_random_stimulus_matches_the_model_cycle_by_cycle",
        "test_long_random_stream_matches_the_model",
    }
)
DIGITAL_PLANTED_FAULTS: dict[str, PlantedFault] = {
    "retrip_off_by_one": PlantedFault(
        "if (rerun && qual_count == L_LAST) begin",
        "if (rerun && qual_count == L_LAST - 1) begin",
        "test_retrip_on_the_last_rerun_sample_latches_fault",
        "retrip_last_sample",
    ),
    "no_first_trip_flush": PlantedFault(
        "wire cond_flush = !en || fault || restart;",
        "wire cond_flush = !en || fault || clear_fault || test_acc;",
        "test_first_trip_on_a_ready_edge_transfers_nothing",
        "trip_edge_data_valid",
    ),
    "retrip_does_not_latch": PlantedFault(
        "if (rerun) begin fault <= 1'b1; fault_src <= fault_src | trip_bits; end",
        "if (rerun) begin fault_src <= fault_src | trip_bits; end",
        "test_block_fault_acceptance_trace",
        "retrip_latches",
    ),
}

#: The per-test design point of the spec's "Health-test parameters", and
#: the raw min-entropy its cutoffs are derived from.  Bench values, not
#: ratified numbers.
ALPHA_TEST = 2.0**-43
H_ZERO = 0.5
#: Per-ring min-entropy behind each ring's liveness cutoff of the design
#: point bench: the spec's own ``H_ring = 0.04`` for ring 0, which makes
#: its cutoff the qualification length, then two shorter, distinct ones.
H_RING = (0.04, 0.0675, H_ZERO)


@dataclass(frozen=True)
class DigitalConfig:
    """One parameter set of the digital bench: the ``-P`` overrides the
    DUT is built with and the cutoffs its model is built from."""

    name: str
    n: int
    w: int
    c_rct: int
    c_apt: int
    c_live: tuple[int, ...]
    k: int = 4

    @property
    def parameters(self) -> tuple[tuple[str, int], ...]:
        """``(name, value)`` pairs for the simulator's ``-P`` overrides."""
        return (
            ("N", self.n),
            ("W", self.w),
            ("C_RCT", self.c_rct),
            ("C_APT", self.c_apt),
            ("C_LIVE", dgm.pack_c_live(self.c_live)),
            ("K", self.k),
        )


def digital_configs() -> dict[str, DigitalConfig]:
    """The digital benches and their cutoffs, derived from the reference
    formulas (``health_model.c_rct`` / ``c_apt`` / ``digital_model.c_live``).

    ``digital`` is the spec's design point: ``W = 1024``, ``C_RCT = 87``,
    ``C_APT = 828`` at ``H = 0.5`` and ``alpha_test = 2**-43``, and a
    liveness cutoff of 1076 for ring 0 at ``H_ring = 0.04``, which is also
    the qualification length ``L``.  ``digital_small`` is a second
    parameterization with ``N = 2`` and ``L = 64``, tight enough for the
    randomized case to meet its coverage quickly: fair bits at
    ``alpha_test = 2**-19`` inside a 64-sample window, ring 0's cutoff equal
    to the window and ring 1's at ``2**-23``.
    """
    return {
        "digital": DigitalConfig(
            name="digital",
            n=len(H_RING),
            w=1024,
            c_rct=hm.c_rct(H_ZERO, ALPHA_TEST),
            c_apt=hm.c_apt(H_ZERO, ALPHA_TEST, 1024),
            c_live=tuple(dgm.c_live(h_ring, ALPHA_TEST) for h_ring in H_RING),
        ),
        "digital_small": DigitalConfig(
            name="digital_small",
            n=2,
            w=64,
            c_rct=hm.c_rct(1.0, 2.0**-19),
            c_apt=hm.c_apt(1.0, 2.0**-19, 64),
            c_live=(64, dgm.c_live(1.0, 2.0**-23)),
        ),
    }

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
    parameters: tuple[tuple[str, int], ...] = ()
    config: DigitalConfig | None = None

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
def digital_bench(config: DigitalConfig) -> Bench:
    """The digital bench built with ``config``."""
    return Bench(
        name=config.name,
        check=f"{config.name}_bench",
        rtl=DIGITAL_RTL,
        hdl_sources=(
            HERE / "digital" / "trng_digital_bench.v",
            DIGITAL_RTL,
            REPO_ROOT / "rtl" / "trng_conditioner.v",
        ),
        top="trng_digital_bench",
        module="test_digital",
        bench_dir=HERE / "digital",
        required_cases=DIGITAL_CASES,
        parameters=config.parameters,
        config=config,
    )


DIGITAL_CONFIGS = digital_configs()
DIGITAL = digital_bench(DIGITAL_CONFIGS["digital"])
DIGITAL_SMALL = digital_bench(DIGITAL_CONFIGS["digital_small"])
BENCHES = (HEALTH_TEST, CONDITIONER, DIGITAL, DIGITAL_SMALL)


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


def plant_fault(text: str, fault: str, table: dict = PLANTED_FAULTS) -> str:
    """``text`` (the committed RTL) with ``fault`` from ``table`` planted: a
    copy the bench must fail on.  The anchor has to occur exactly once, so
    the edit is a real single-site change and never a silent no-op."""
    try:
        anchor, replacement = table[fault][:2]
    except KeyError as exc:
        raise ValueError(
            f"unknown planted fault {fault!r}: choose from {sorted(table)}"
        ) from exc
    if text.count(anchor) != 1:
        raise FixtureError(
            f"cannot plant {fault!r}: {anchor!r} occurs {text.count(anchor)} times "
            "in the RTL, expected exactly once"
        )
    return text.replace(anchor, replacement)


def write_digital_vectors(path: Path, config: DigitalConfig) -> int:
    """Write the digital bench's long randomized stream to ``path`` for the
    simulator to read: one 32-bit sample word per line.  Returns the count,
    which the bench checks against the stream it regenerates."""
    words = dgm.bench_stream(dgm.BENCH_STREAM_SEED, config.n, config.c_rct, config.c_live)
    path.write_text("".join(f"{word:08x}\n" for word in words))
    return len(words)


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
    """Run every bench and both negative controls; ``status`` is ``pass``,
    ``fail`` or ``skipped``.  ``run_bench`` replaces the simulator (it
    receives each :class:`Run` and returns a JUnit-style result dict)."""
    run_bench = run_bench or _run_cocotb
    report: dict = {
        "status": "fail",
        "exit": EXIT_FAIL,
        "benches": {},
        "planted_faults": {},
        "digital_planted_faults": {},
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

    for fault in DIGITAL_PLANTED_FAULTS:
        run = Run(DIGITAL, _allocate_build_dir(build_dir), fault=fault)
        results = run_bench(run)
        report["digital_planted_faults"][fault] = {"build_dir": str(run.build), **results}
    report["checks"].append(_digital_negative_control_check(report["digital_planted_faults"]))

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


def _digital_caught(fault: str, results: dict) -> bool:
    """Did the bench case that guards ``fault`` fail at its own named
    assertion?  A short run, an error, a skip or a failure elsewhere is
    not a detection."""
    planted = DIGITAL_PLANTED_FAULTS[fault]
    return (
        DIGITAL_CASES <= set(results["names"])
        and results["errors"] == 0
        and results["skipped"] == 0
        and planted.case in results["failed"]
        and any(
            record.get("case") == planted.case and record.get("check") == planted.check
            for record in results.get("detections", [])
        )
    )


def _digital_negative_control_check(runs: dict[str, dict]) -> dict:
    """The check entry for the expected assertion on each planted digital fault."""
    ok = set(runs) == set(DIGITAL_PLANTED_FAULTS)
    details = []
    for fault, results in runs.items():
        planted = DIGITAL_PLANTED_FAULTS[fault]
        if _digital_caught(fault, results):
            details.append(f"{fault}: {planted.case} failed at {planted.check}")
        else:
            ok = False
            recorded = sorted({str(record.get("check")) for record in results.get("detections", [])})
            details.append(
                f"{fault}: NOT caught ({results['failures']} failures, "
                f"{results['errors']} errors, {results['skipped']} skipped in "
                f"{results['tests']} cases; failed: {', '.join(results['failed']) or 'none'}; "
                f"assertions recorded: {', '.join(recorded) or 'none'})"
            )
    return {
        "name": "digital_negative_control",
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
    detect_file = run.build / "detections.jsonl"
    build_args: list[str] = []
    if run.fault is not None:
        rtl = run.build / f"{bench.top}-{run.fault}.v"
        rtl.write_text(
            plant_fault(
                bench.rtl.read_text(),
                run.fault,
                DIGITAL_PLANTED_FAULTS if bench.config is not None else PLANTED_FAULTS,
            )
        )
    if bench.config is not None:
        # The DUT is built with the bench's parameters and its vector
        # memory sized to the vector file.  Icarus takes a parameter
        # override as a plain number, so the packed C_LIVE is passed decimal.
        vectors = run.build / "samples.hex"
        written = write_digital_vectors(vectors, bench.config)
        build_args = [f"-P{bench.top}.{name}={value}" for name, value in bench.parameters]
        build_args.append(f"-P{bench.top}.SAMPLE_WORDS={written}")
        log = run.build / "transfers.txt"
        for stale in (log, detect_file):
            stale.unlink(missing_ok=True)
        # Both readers run in the build directory, so pass the basenames.
        plusargs = [f"+samples={vectors.name}", f"+count={written}", f"+transfers={log.name}"]
        extra_env = {
            "TRNG_DIGITAL_SAMPLES": vectors.name,
            "TRNG_DIGITAL_COUNT": str(written),
            "TRNG_DIGITAL_TRANSFERS": log.name,
            "TRNG_DIGITAL_DETECT": detect_file.name,
            "TRNG_DIGITAL_C_LIVE": ",".join(str(cutoff) for cutoff in bench.config.c_live),
        }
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
            **({"build_args": build_args} if build_args else {}),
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
    if bench.config is not None and detect_file.is_file():
        results["detections"] = [json.loads(line) for line in detect_file.read_text().splitlines() if line.strip()]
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
    for fault, run in report.get("digital_planted_faults", {}).items():
        lines.append(f"planted digital fault {fault}: build dir: {run['build_dir']}")
    if report["status"] == "skipped":
        lines.append(f"SKIP: cocotb bench -- {report['skip_reason']}")
    lines.append(f"RESULT: {report['status'].upper()}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 verification/smoke.py",
        description=(
            "sg13g2-trng digital smoke: the cocotb + Icarus benches of the "
            "RCT/APT health-test fixture, the CRC-32 conditioner and the digital partition."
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

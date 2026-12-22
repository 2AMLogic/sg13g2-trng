#!/usr/bin/env python3
"""Sustained conditioned throughput of the mapped netlist: the ``RATE`` row's count.

``spec/target-spec.md`` asks the ``RATE`` row to "count accepted words over
>= 10^6 sample periods with ``data_ready`` high at nominal and 8 MHz (40 MHz
for stretch); report words/s and bit/s", by "gate-level simulation of the
digital partition".  This runner takes that count on
``flow/trng_digital_synth.v``:

* it binds the netlist, the RTL, the cell models and the PDK exactly as
  ``verification/gate_level.py`` does (the same checks, the same refusals:
  exit 3 before any simulator starts);
* it feeds the netlist a healthy pseudorandom stream
  (``digital_model.uniform_samples``: every bit fair and independent, the raw
  bit and the ``N`` ring bits) with ``data_ready`` high on every sample
  period, from a reset release, once at a clock period of 125 ns (8.0 MHz,
  the row's baseline ``f_s``) and once at 25 ns (40 MHz, its stretch);
* the counting window is a whole number of 128-sample blocks that opens the
  sample period after the first accepted word: 7813 blocks, 1,000,064
  sample periods, the smallest whole number of blocks that is at least
  10^6.  The start-up interval -- the sample periods through the first
  accepted word -- is reported apart from it;
* every transferred word must equal the normative model's
  (``verification/digital_model.py``) on the same cycle over the whole run,
  the run must end with ``fault`` low and ``trip_count`` 0, and the netlist
  must have seen ``data_ready`` high on every fed cycle;
* the record reports each window's words/s and bit/s beside the row's
  2.0 Mbit/s floor and 10 Mbit/s stretch, whatever the result: the rate is
  a reading, not a verdict.

Negative control: the same netlist and stream, once more, with the bench top
withdrawing ``data_ready`` for 4000 fed cycles inside the window -- longer
than the two-word FIFO and the gathering block can absorb, so the
conditioner stops admitting samples -- and the words comparison must fail
*that way*: the transfers before the stall equal the model's, the first
differing one lies at or after the stall, and words the model accepts in the
window are missing.  A crash, a short run, a compile error or a run that
still matches is not a detection.

The verdict is the runner's.  The cocotb bench
(``verification/throughput/test_throughput.py``) feeds the stream and
collects the cycle-stamped transfer log, the final registers and the bench
top's ready counters; the model is replayed here, once, because it is
cycle-level and both clock periods and the control feed the same cycles.

``--record [DIR]`` appends the run's report as
``DIR/<UTC stamp>-<netlist hash prefix>.json`` (default DIR
``verification/records/throughput``, a subdirectory because
``tests/test_gate_level.py`` reads the newest ``records/*.json`` as a
gate-level record) and never overwrites.  With cocotb, Icarus (``iverilog``
and ``vvp``) or the PDK missing, the run SKIPS with a reason (exit 0);
``--require-tools`` turns that into a failure, as ``verification/smoke.py``
does.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from itertools import zip_longest
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import conditioner_model as cm  # noqa: E402
import digital_model as dgm  # noqa: E402
import gate_level as gl  # noqa: E402
import smoke  # noqa: E402

BENCH_TOP = "trng_throughput_bench"
BENCH_MODULE = "test_throughput"
BENCH_CASE = "test_sustained_throughput"
BENCH_DIR = HERE / "throughput"
#: What decides the verdict -- the bench top, its module, the model the
#: words are checked against and this runner -- hashed into the record,
#: beside the binding ``gate_level.py`` applies.
BENCH_SOURCES = (
    "verification/throughput/trng_throughput_bench.v",
    "verification/throughput/test_throughput.py",
    "verification/digital_model.py",
    "verification/conditioner_model.py",
    "verification/health_model.py",
    "verification/gate_level.py",
    "verification/throughput.py",
)
SIMULATION = "zero-delay functional simulation: the cell models' specify blocks are compiled and not timed; no SDF"
SCHEMA = "sg13g2-trng.throughput/1"
#: Exit codes: a passed run, a failed one, a usage error (argparse's), and a
#: run refused before any simulator started.
EXIT_PASS, EXIT_FAIL, EXIT_USAGE, EXIT_REFUSED = 0, 1, 2, 3
RECORD_STATUSES = ("pass", "fail")
RECORD_DIR = "verification/records/throughput"
#: The row's ">= 10^6 sample periods".
MIN_SAMPLE_PERIODS = 10**6
#: The ``RATE`` row's bounds (``spec/target-spec.md``, row table): the
#: target at ``f_s`` = 8.0 MHz and the stretch at 40 MHz, in Mbit/s.
FLOOR_MBIT_S = 2.0
STRETCH_MBIT_S = 10.0
#: Seed of the healthy stream the count feeds.
STREAM_SEED = 47_047
#: The negative control's consumer stall: ``data_ready`` withdrawn for
#: ``STALL_CYCLES`` fed cycles from the middle of the window (a quarter of
#: the window at most, on a short bench run).  4000 cycles is about 31
#: blocks: the two queued words and the gathering block fill after 384
#: samples, and the conditioner admits nothing more until the consumer is
#: ready again.  A stall of up to ``ABSORBED_BLOCKS`` blocks is taken up by
#: the queue and the gathering block and costs no word, so it is no control.
STALL_CYCLES = 4000
ABSORBED_BLOCKS = 3
#: Rising edges the cocotb bench measures the clock period across, while
#: the DUT is held in reset; and the idle edges between the edge after the
#: last sample and the read of the final registers (one: the first disabled
#: edge).
PERIOD_EDGES = 8
DRAIN = 1

SETTINGS = re.compile(r"trng_throughput_bench: half_period_ns (\S+) sample_words (\d+) stall_at (\d+) stall_len (\d+)")
TRANSFER = re.compile(r"^(\d+) ([0-9a-f]{8})$")
SHA256 = gl.SHA256

#: What the record is and is not, stated in it so that no reader takes the
#: count for more than a count (the issue's acceptance criteria).
READING = (
    "A zero-delay functional count at N = 3: the cell models' specify blocks are compiled and not timed, and no SDF is annotated.",
    "It shows nothing about timing at 40 MHz: the 25 ns run changes only the clock period of an untimed simulation, "
    "and the netlist has been timed only at 8 MHz (flow/README.md).",
    "The RATE row is not met by this record: the row also needs f_s,max from RAW-TAP to exceed 8.0 MHz for the floor "
    "and to cover 40 MHz for the stretch.",
    "The stimulus is a healthy pseudorandom stream (SHA-256 counter mode), not a simulation of the entropy source; "
    "the count is the digital partition's conditioning cadence at one 32-bit word per 128 samples.",
    "Bench values, not ratified numbers: the in-file defaults the netlist was synthesized at (W = 1024, C_RCT = 87, "
    "C_APT = 828, C_LIVE = 1076 on every ring, K = 4).",
)
READING_NEEDLES = ("zero-delay functional count at N = 3", "nothing about timing at 40 MHz", "not met by this record", "f_s,max from RAW-TAP")


class Period(NamedTuple):
    """A clock period the count is taken at."""

    period_ns: float
    label: str

    @property
    def key(self) -> str:
        """The record's key for this period."""
        return f"{self.period_ns:g}"

    @property
    def mhz(self) -> float:
        return 1000.0 / self.period_ns


#: The row's baseline and stretch sample clocks.
PERIODS = (Period(125.0, "the RATE row's baseline f_s"), Period(25.0, "the RATE row's stretch f_s"))
#: The period the negative control runs at.
CONTROL = PERIODS[0]


class ThroughputError(RuntimeError):
    """The measurement cannot be planned on this stream."""


@dataclass(frozen=True)
class ThroughputRun:
    """One build-and-simulate of the throughput bench on the committed
    netlist: the clean run at a clock period, or the stalled control."""

    netlist: Path
    cell_models: tuple[Path, ...]
    period_ns: float
    stall: tuple[int, int]
    build: Path

    @property
    def control(self) -> bool:
        return self.stall != (0, 0)


@dataclass(frozen=True)
class Plan:
    """The stream the count feeds and what the normative model says of it."""

    seed: int
    block: int
    blocks: int
    words: tuple[int, ...]
    transfers: tuple[tuple[int, int], ...]
    model_final: tuple[bool, int, int]
    vectors_sha256: str

    @property
    def samples(self) -> int:
        return len(self.words)

    @property
    def first_cycle(self) -> int:
        """The cycle of the model's first accepted word."""
        return self.transfers[0][0]

    @property
    def startup_periods(self) -> int:
        """The start-up interval: sample periods through the first accepted word."""
        return self.first_cycle + 1

    @property
    def window_periods(self) -> int:
        return self.blocks * self.block

    @property
    def window_start(self) -> int:
        return self.first_cycle + 1

    @property
    def window_end(self) -> int:
        return self.window_start + self.window_periods - 1


def window_blocks(block: int, minimum: int = MIN_SAMPLE_PERIODS) -> int:
    """The smallest whole number of ``block``-sample blocks that is at
    least ``minimum`` sample periods."""
    return max(1, -(-minimum // block))


WINDOW_BLOCKS = window_blocks(cm.WORD_BITS * dgm.DEFAULTS["k"])


def vectors_text(words) -> str:
    """The vector file's text: one 32-bit sample word per line."""
    return "".join(f"{word:08x}\n" for word in words)


def _model(config: smoke.DigitalConfig) -> dgm.DigitalPartition:
    return dgm.DigitalPartition(config.n, config.w, config.c_rct, config.c_apt, config.c_live, config.k)


def replay(config: smoke.DigitalConfig, words) -> tuple[list[tuple[int, int]], tuple[bool, int, int]]:
    """The model's ``(cycle, word)`` transfers and final registers over
    ``words``, fed from a reset with ``data_ready`` high on every cycle."""
    model = _model(config)
    transfers = []
    for cycle, word in enumerate(words):
        view, transferred = model.cycle(dgm.Inputs.sample(word, config.n, enable=1, data_ready=1))
        if transferred:
            transfers.append((cycle, view.data))
    return transfers, (model.fault, model.fault_src, model.trip_count)


def plan(
    blocks: int = WINDOW_BLOCKS,
    *,
    seed: int = STREAM_SEED,
    config: smoke.DigitalConfig | None = None,
) -> Plan:
    """What a run feeds and expects.

    The default ``blocks`` is the smallest whole number of blocks that
    covers ``MIN_SAMPLE_PERIODS`` sample periods.  A smaller one serves a
    short bench run and is never a record (:func:`record_problems` refuses
    it).

    The stream is ``uniform_samples(seed, samples, n)`` where ``samples`` is
    the start-up interval plus the window: the model's first accepted word
    fixes the window, which opens the sample period after it and ends on
    the last fed sample.  ``uniform_samples`` is a counter-mode stream, so
    its prefix does not depend on its length and the whole stream is the
    prefix the first word was looked for in.
    """
    if isinstance(blocks, bool) or not isinstance(blocks, int) or blocks < 1:
        raise ValueError(f"blocks must be an integer >= 1, got {blocks!r}")
    config = config or gl.netlist_config()
    block = cm.WORD_BITS * config.k
    head = 2 * _model(config).length + 4 * block
    head_transfers, _ = replay(config, dgm.uniform_samples(seed, head, config.n))
    if not head_transfers:
        raise ThroughputError(f"the model accepts no word in the first {head} samples of seed {seed}: nothing to measure")
    words = tuple(dgm.uniform_samples(seed, head_transfers[0][0] + 1 + blocks * block, config.n))
    transfers, model_final = replay(config, words)
    return Plan(
        seed=seed,
        block=block,
        blocks=blocks,
        words=words,
        transfers=tuple(transfers),
        model_final=model_final,
        vectors_sha256=hashlib.sha256(vectors_text(words).encode("ascii")).hexdigest(),
    )


def control_stall(plan_: Plan) -> tuple[int, int]:
    """The negative control's ``(stall_at, stall_len)``: ``data_ready``
    withdrawn from the middle of the window for ``STALL_CYCLES`` fed cycles,
    or a quarter of the window on a short bench run.  The window must be
    long enough for the stall to cost words."""
    stall = (plan_.window_start + plan_.window_periods // 2, min(STALL_CYCLES, plan_.window_periods // 4))
    if stall[1] <= ABSORBED_BLOCKS * plan_.block:
        raise ThroughputError(
            f"a window of {plan_.window_periods} sample periods is too short for a stall longer than {ABSORBED_BLOCKS * plan_.block} cycles"
        )
    return stall


def _meets(accepted: int, periods: int, period_ns: float, bound_mbit_s: float) -> bool:
    """Are ``accepted`` words over ``periods`` sample periods of
    ``period_ns`` at least ``bound_mbit_s``?  Compared exactly: one word per
    128 samples lands on the floor and on the stretch exactly, where a
    rounded quotient could fall either side."""
    return accepted * cm.WORD_BITS * 1000 >= bound_mbit_s * periods * period_ns


def rate(accepted: int, periods: int, period_ns: float) -> dict:
    """The reading of one window: words/s and bit/s over ``periods`` sample
    periods of ``period_ns``, beside the row's floor and stretch."""
    seconds = periods * period_ns * 1e-9
    words_per_s = accepted / seconds
    bits_per_s = words_per_s * cm.WORD_BITS
    mbit_s = bits_per_s / 1e6
    return {
        "sample_periods": periods,
        "period_ns": period_ns,
        "seconds": round(seconds, 9),
        "accepted": accepted,
        "words_per_s": round(words_per_s, 3),
        "bits_per_s": round(bits_per_s, 1),
        "mbit_s": round(mbit_s, 6),
        "floor_mbit_s": FLOOR_MBIT_S,
        "meets_floor": _meets(accepted, periods, period_ns, FLOOR_MBIT_S),
        "stretch_mbit_s": STRETCH_MBIT_S,
        "meets_stretch": _meets(accepted, periods, period_ns, STRETCH_MBIT_S),
    }


def _settings_problems(results: Mapping, plan_: Plan, period_ns: float, stall: tuple[int, int]) -> list[str]:
    """Ways the bench that ran is not the bench the runner asked for."""
    settings = results.get("settings")
    if settings is None:
        return ["the bench top printed no settings line"]
    problems = []
    if float(settings["half_period_ns"]) != period_ns / 2:
        problems.append(f"the bench was built for a half period of {settings['half_period_ns']} ns, not {period_ns / 2:g} ns")
    if int(settings["sample_words"]) != plan_.samples:
        problems.append(f"the bench was built for {settings['sample_words']} sample words, the stream has {plan_.samples}")
    if (int(settings["stall_at"]), int(settings["stall_len"])) != stall:
        problems.append(f"the bench was built to stall at {settings['stall_at']} for {settings['stall_len']} cycles, not {stall}")
    return problems


def words_check(results: Mapping, plan_: Plan, *, period_ns: float, stall: tuple[int, int] = (0, 0)) -> dict:
    """The words comparison of one run against the plan.

    Every transfer must equal the model's on its cycle over the whole run;
    the words accepted inside the window are counted against the model's;
    the final registers must be the model's, with ``fault`` low and
    ``trip_count`` 0; and, unless a stall was asked for, the netlist must
    have seen ``data_ready`` high on every fed cycle.  ``first_cycle`` is
    the cycle of the first transfer that differs from the model's.
    """
    details: list[str] = []
    case = (results.get("cases") or {}).get(BENCH_CASE) or {}
    if case.get("result") != "pass":
        details.append(f"{BENCH_CASE} {case.get('result', 'did not run')}" + (f": {case.get('message')}" if case.get("message") else ""))
    if results.get("detail"):
        details.append(str(results["detail"]))
    recorded = sorted({f"{record.get('check')}" for record in results.get("detections") or []})
    if recorded:
        details.append(f"assertions recorded: {', '.join(recorded)}")
    details.extend(_settings_problems(results, plan_, period_ns, stall))
    start, end = plan_.window_start, plan_.window_end
    got = results.get("transfers")
    observed = results.get("observed") or {}
    handshakes = _count(observed.get("accepted_handshakes"))
    log_problem = None
    accepted = expected = missing = 0
    first: int | None = None
    if got is None:
        log_problem = "no transfer log: the run did not complete"
    else:
        got = [tuple(transfer) for transfer in got]
        if handshakes is None:
            log_problem = "accepted handshake count unavailable"
        elif len(got) != handshakes:
            log_problem = f"transfer log has {len(got)} entries, bench counted {handshakes} accepted handshakes"
        accepted = sum(start <= cycle <= end for cycle, _ in got)
        expected = sum(start <= cycle <= end for cycle, _ in plan_.transfers)
        missing = max(0, expected - accepted)
        for got_transfer, transfer in zip_longest(got, plan_.transfers):
            if got_transfer != transfer:
                # Either stream can expose the first difference. For a
                # missing word the model's cycle precedes the next log entry.
                first = min(item[0] for item in (got_transfer, transfer) if item is not None)
                break
        if first is not None:
            details.append(
                f"the transfer on cycle {first} differs from the model's, is extra or is missing; "
                f"{len(got)} transfers over the run, the model {len(plan_.transfers)}"
            )
        if accepted != expected:
            details.append(f"accepted words in the window (cycles {start} to {end}): {accepted}, the model {expected}")
    if log_problem is not None:
        details.append(log_problem)
    final = observed.get("final")
    want = {"fault": int(plan_.model_final[0]), "fault_src": plan_.model_final[1], "trip_count": plan_.model_final[2]}
    if final != want:
        details.append(f"final registers {final}, the model's {want}")
    if plan_.model_final[0] or plan_.model_final[2]:
        details.append(f"the model itself ends with fault {plan_.model_final[0]} and trip_count {plan_.model_final[2]}: the stream is not healthy")
    if final is not None and (final.get("fault"), final.get("trip_count")) != (0, 0):
        details.append(f"the run did not end with fault low and trip_count 0: {final}")
    fed, ready, low = observed.get("fed_cycles"), observed.get("ready_cycles"), observed.get("stall_cycles")
    if stall == (0, 0):
        if (fed, low, ready) != (plan_.samples, 0, plan_.samples):
            details.append(f"data_ready was not high on every fed cycle: fed {fed}, ready {ready}, low {low}; the stream has {plan_.samples} samples")
    elif (fed, low) != (plan_.samples, stall[1]):
        details.append(
            f"the stall was not applied as asked: fed {fed}, data_ready low on {low} cycles, the control asked for {stall[1]} from cycle {stall[0]}"
        )
    return {
        "pass": not details,
        "detail": "; ".join(details) or (
            f"{len(plan_.transfers)} transfers equal the model's cycle for cycle; {accepted} accepted words in the window "
            f"(cycles {start} to {end}), the model {expected}; fault low, trip_count 0; data_ready high on all {plan_.samples} fed cycles"
        ),
        "accepted": accepted,
        "expected": expected,
        "missing": missing,
        "first_cycle": first,
        "observed": observed,
        "log_problem": log_problem,
    }


def caught(results: Mapping, plan_: Plan, stall: tuple[int, int]) -> dict:
    """Did the stalled run fail the words comparison the way the control
    intends?  A run that did not complete, whose bench case did not pass,
    that was not built as asked, that still matches the model, differs
    before the stall, loses no word in the window, did not see the stall or
    ended with anything latched is not a detection."""
    comparison = words_check(results, plan_, period_ns=CONTROL.period_ns, stall=stall)
    observed = comparison["observed"]
    reasons = []
    if results.get("detail"):
        reasons.append(results["detail"])
    if comparison["log_problem"]:
        reasons.append(comparison["log_problem"])
    else:
        if comparison["first_cycle"] is None:
            reasons.append("every transfer still equals the model's")
        elif comparison["first_cycle"] < stall[0]:
            reasons.append(f"transfers differ from the model before the stall (cycle {comparison['first_cycle']} < {stall[0]})")
        if comparison["missing"] < 1:
            reasons.append(f"{comparison['accepted']} words accepted in the window, the model {comparison['expected']}: none missing")
    case = (results.get("cases") or {}).get(BENCH_CASE) or {}
    if case.get("result") != "pass":
        reasons.append(f"{BENCH_CASE} {case.get('result', 'did not run')}" + (f": {case.get('message')}" if case.get("message") else ""))
    if results.get("detections"):
        reasons.append("assertions recorded: " + ", ".join(sorted({f"{record.get('check')}" for record in results["detections"]})))
    reasons.extend(_settings_problems(results, plan_, CONTROL.period_ns, stall))
    if observed.get("stall_cycles") != stall[1]:
        reasons.append(f"the DUT saw data_ready low on {observed.get('stall_cycles')} fed cycles, the control asked for {stall[1]}")
    if observed.get("final") != {"fault": 0, "fault_src": 0, "trip_count": 0}:
        reasons.append(f"the stalled run ended with registers {observed.get('final')}")
    if reasons:
        return {"pass": False, "detail": f"stall of {stall[1]} cycles from cycle {stall[0]}: NOT caught (" + "; ".join(reasons) + ")"}
    return {
        "pass": True,
        "detail": (
            f"stall of {stall[1]} cycles from cycle {stall[0]}: the first differing transfer is on cycle {comparison['first_cycle']}, "
            f"and {comparison['missing']} of the model's {comparison['expected']} window words are missing "
            f"({comparison['accepted']} accepted); fault low, trip_count 0"
        ),
        "missing": comparison["missing"],
        "accepted": comparison["accepted"],
        "expected": comparison["expected"],
        "first_cycle": comparison["first_cycle"],
        "transfers": len(results["transfers"]),
        "accepted_handshakes": observed["accepted_handshakes"],
    }


def _allocate_build_dir(build_dir: Path | None) -> Path:
    parent = Path(build_dir or smoke.BUILD_PARENT)
    parent.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path(tempfile.mkdtemp(prefix=f"throughput-{stamp}-", dir=parent))


def parse_transfers(path: Path) -> list[tuple[int, int]]:
    """The bench top's transfer log: ``(cycle, word)`` per line."""
    transfers = []
    for number, line in enumerate(Path(path).read_text(encoding="ascii", errors="replace").splitlines(), start=1):
        match = TRANSFER.match(line)
        if match is None:
            raise ValueError(f"{Path(path).name}:{number}: malformed transfer line {line!r}")
        cycle = int(match.group(1))
        if transfers and cycle <= transfers[-1][0]:
            raise ValueError(f"{Path(path).name}:{number}: transfer cycles must strictly increase")
        transfers.append((cycle, int(match.group(2), 16)))
    return transfers


def bench_settings(log: Path) -> dict | None:
    """What the bench top printed it was built with, or ``None`` when the
    line is not in ``log``."""
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        match = SETTINGS.search(line)
        if match:
            return {
                "half_period_ns": match.group(1),
                "sample_words": int(match.group(2)),
                "stall_at": int(match.group(3)),
                "stall_len": int(match.group(4)),
            }
    return None


def _run_cocotb(run: ThroughputRun, plan_: Plan) -> dict:
    """Build with Icarus and run the throughput bench in ``run.build``.

    The bench top is built with the stream's length and the clock's half
    period as ``-P`` overrides; the case selection reaches cocotb 1.9
    through ``TESTCASE`` and cocotb 2.x through ``COCOTB_TEST_FILTER``.
    """
    runner = gl._get_runner()("icarus")
    if str(BENCH_DIR) not in sys.path:
        sys.path.insert(0, str(BENCH_DIR))
    vectors = run.build / "samples.hex"
    vectors.write_text(vectors_text(plan_.words), encoding="ascii")
    transfers = run.build / "transfers.txt"
    observed = run.build / "observed.json"
    detect = run.build / "detections.jsonl"
    for stale in (transfers, observed, detect):
        stale.unlink(missing_ok=True)
    simulator_log = run.build / "simulator.log"
    simulator_log.unlink(missing_ok=True)
    stall_at, stall_len = run.stall
    plusargs = [f"+samples={vectors.name}", f"+count={plan_.samples}", f"+transfers={transfers.name}"]
    if run.control:
        plusargs += [f"+stall_at={stall_at}", f"+stall_len={stall_len}"]

    def simulate() -> None:
        runner.build(
            sources=[BENCH_DIR / "trng_throughput_bench.v", run.netlist, *run.cell_models],
            hdl_toplevel=BENCH_TOP,
            build_dir=run.build,
            defines={},
            timescale=gl.TIMESCALE,
            always=True,
            build_args=[f"-P{BENCH_TOP}.SAMPLE_WORDS={plan_.samples}", f"-P{BENCH_TOP}.CLK_HALF_NS={run.period_ns / 2:g}"],
        )
        runner.test(
            test_module=BENCH_MODULE,
            hdl_toplevel=BENCH_TOP,
            test_dir=run.build,
            build_dir=run.build,
            timescale=gl.TIMESCALE,
            plusargs=plusargs,
            extra_env={
                "PYTHONPATH": os.pathsep.join([str(BENCH_DIR), os.environ.get("PYTHONPATH", "")]),
                "TRNG_THROUGHPUT_PERIOD_NS": repr(run.period_ns),
                "TRNG_THROUGHPUT_COUNT": str(plan_.samples),
                "TRNG_THROUGHPUT_OBSERVED": observed.name,
                "TRNG_THROUGHPUT_DETECT": detect.name,
                "TRNG_THROUGHPUT_STALL_AT": str(stall_at),
                "TRNG_THROUGHPUT_STALL_LEN": str(stall_len),
                "TESTCASE": BENCH_CASE,
                "COCOTB_TEST_FILTER": f"({BENCH_CASE})$",
            },
        )

    try:
        gl._logged(simulate, simulator_log)
    except Exception as exc:  # cocotb raises on a failed run; the XML still says why
        if smoke._find_results(run.build) is None:
            return {
                "cases": {},
                "detections": [],
                "log": str(simulator_log),
                "settings": bench_settings(simulator_log),
                "detail": f"cocotb: {type(exc).__name__}: {exc}",
            }
    results_xml = smoke._find_results(run.build)
    results: dict = {"log": str(simulator_log), "settings": bench_settings(simulator_log)}
    if results_xml is None:
        results.update(cases={}, detections=[], detail=f"cocotb wrote no JUnit report into {run.build} (see {simulator_log})")
        return results
    results["cases"] = gl.case_results(results_xml, gl.log_messages(simulator_log))
    results["detections"] = [json.loads(line) for line in detect.read_text().splitlines() if line.strip()] if detect.is_file() else []
    if transfers.is_file():
        try:
            results["transfers"] = parse_transfers(transfers)
        except ValueError as exc:
            results["detail"] = str(exc)
    if observed.is_file():
        results["observed"] = json.loads(observed.read_text(encoding="utf-8"))
    return results


def _run_entry(results: Mapping, check: Mapping, period: Period, plan_: Plan) -> dict:
    case = (results.get("cases") or {}).get(BENCH_CASE) or {}
    observed = results.get("observed") or {}
    startup_ns = plan_.startup_periods * period.period_ns
    return {
        "label": period.label,
        "period_ns": period.period_ns,
        "clock_mhz": period.mhz,
        "condition": "data_ready high on every fed cycle",
        "transfers": len(results["transfers"]) if "transfers" in results else None,
        "accepted_handshakes": observed.get("accepted_handshakes"),
        "accepted": check["accepted"],
        "expected": check["expected"],
        "rate": rate(check["accepted"], plan_.window_periods, period.period_ns),
        "startup": {
            "sample_periods": plan_.startup_periods,
            "ns": startup_ns,
            "us": round(startup_ns / 1000, 3),
        },
        "fed_cycles": observed.get("fed_cycles"),
        "ready_cycles": observed.get("ready_cycles"),
        "data_ready_low_cycles": observed.get("stall_cycles"),
        "period_measured_ns": observed.get("period_measured_ns"),
        "final": observed.get("final"),
        "sim_time_ns": case.get("sim_time_ns"),
        "wall_time_s": case.get("wall_time_s"),
    }


def run_throughput(
    build_dir: Path | None = None,
    *,
    root: Path = REPO_ROOT,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    cocotb: Callable[[], bool] = smoke.cocotb_available,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    run_bench: Callable[[ThroughputRun, Plan], dict] | None = None,
    blocks: int = WINDOW_BLOCKS,
) -> dict:
    """Bind, then count the netlist's accepted words at both clock periods
    and run the stalled control.  ``status`` is ``pass``, ``fail``,
    ``skipped`` or ``refused``; ``run_bench`` replaces the simulator (it
    receives each :class:`ThroughputRun` with the :class:`Plan` and returns
    a result dict)."""
    run_bench = run_bench or _run_cocotb
    started = dt.datetime.now(dt.timezone.utc)
    report: dict = {"schema": SCHEMA, "status": "fail", "exit": EXIT_FAIL, "started_utc": started.isoformat(), "checks": []}
    problems: list[str] = []
    binding = gl.netlist_binding(root, problems)
    report["checks"].append(
        {
            "name": "netlist_bound_to_record",
            "pass": not problems,
            "detail": "; ".join(problems)
            or f"{gl.NETLIST} sha256 {binding['sha256']} is the netlist_sha256 of {gl.SYNTH_REPORT}; {binding['cells']} cells, "
            f"{binding['flops']} flops all reset by rst_n; the RTL defaults are digital_model.DEFAULTS",
        }
    )
    if binding is None or problems:
        report["status"], report["exit"] = "refused", EXIT_REFUSED
        return report
    report["netlist"] = {key: value for key, value in binding.items() if key != "parameters"}
    report["parameters"] = binding["parameters"]

    missing = gl.missing_prerequisites(which, cocotb)
    try:
        variant, pdk = gl.resolve_pdk(env=env, which=which, run=run)
    except gl.GateSkipped as exc:
        missing.append(exc.reason)
    except gl.GateRefused as exc:
        report["checks"].append({"name": "pdk_pinned_release", "pass": False, "detail": exc.reason})
        report["status"], report["exit"] = "refused", EXIT_REFUSED
        return report
    if missing:
        report["status"], report["exit"], report["skip_reason"] = "skipped", EXIT_PASS, "; ".join(missing)
        return report
    report["checks"].append(
        {
            "name": "pdk_pinned_release",
            "pass": True,
            "detail": f"{variant} via {pdk['resolved_via']}, release {pdk['release']} = pinned {pdk['pinned_release']}",
        }
    )
    try:
        models = gl.cell_models(variant)
    except gl.GateRefused as exc:
        report["checks"].append({"name": "cell_models_found", "pass": False, "detail": exc.reason})
        report["status"], report["exit"] = "refused", EXIT_REFUSED
        return report
    report["pdk"] = {"name": gl.PDK_VARIANT, "root": str(variant), **pdk}
    report["cell_models"] = [{"path": f"libs.ref/{gl.CELL_LIBRARY}/verilog/{path.name}", "sha256": gl.sha256_file(path)} for path in models]
    report["bench"] = {
        "top": BENCH_TOP,
        "module": BENCH_MODULE,
        "case": BENCH_CASE,
        "simulation": SIMULATION,
        "sources": [{"path": path, "sha256": gl.sha256_file(root / path)} for path in BENCH_SOURCES],
    }
    report["tools"] = gl.tool_versions(which=which, run=run)

    config = gl.netlist_config()
    plan_ = plan(blocks, config=config)
    report["stream"] = {
        "generator": "digital_model.uniform_samples: SHA-256 counter mode, bit 0 the raw bit, bits 1..N the ring bits, a healthy source",
        "seed": plan_.seed,
        "samples": plan_.samples,
        "vectors_sha256": plan_.vectors_sha256,
    }
    report["window"] = {
        "rule": "the sample periods after the first accepted word: a whole number of 128-sample blocks, at least 10^6 periods",
        "samples_per_block": plan_.block,
        "blocks": plan_.blocks,
        "sample_periods": plan_.window_periods,
        "first_cycle": plan_.window_start,
        "last_cycle": plan_.window_end,
    }
    report["startup"] = {
        "rule": "the sample periods from the first fed sample through the first accepted word, reported apart from the window",
        "first_word_cycle": plan_.first_cycle,
        "sample_periods": plan_.startup_periods,
    }
    report["reading"] = list(READING)
    report["model"] = {
        "transfers": len(plan_.transfers),
        "accepted_in_window": sum(plan_.window_start <= cycle <= plan_.window_end for cycle, _ in plan_.transfers),
        "final": {"fault": int(plan_.model_final[0]), "fault_src": plan_.model_final[1], "trip_count": plan_.model_final[2]},
    }

    report["runs"], logs = {}, {}
    for period in PERIODS:
        results = run_bench(ThroughputRun(root / gl.NETLIST, tuple(models), period.period_ns, (0, 0), _allocate_build_dir(build_dir)), plan_)
        check = words_check(results, plan_, period_ns=period.period_ns)
        logs[f"throughput_{period.key}ns"] = results.get("log", "")
        if results.get("log") and "compiler" not in report:
            report["compiler"] = gl.compiler_notices(Path(results["log"]))
        report["runs"][period.key] = _run_entry(results, check, period, plan_)
        report["checks"].append({"name": f"throughput_{period.key}ns", "pass": check["pass"], "detail": check["detail"]})
    stall = control_stall(plan_)
    results = run_bench(ThroughputRun(root / gl.NETLIST, tuple(models), CONTROL.period_ns, stall, _allocate_build_dir(build_dir)), plan_)
    control = caught(results, plan_, stall)
    logs["throughput_negative_control"] = results.get("log", "")
    report["negative_control"] = {
        "what": f"the consumer withdraws data_ready for {stall[1]} fed cycles from cycle {stall[0]}, about {stall[1] // plan_.block} blocks: "
        "the two-word FIFO and the gathering block fill and the conditioner admits nothing more until the consumer is ready again",
        "period_ns": CONTROL.period_ns,
        "stall_at": stall[0],
        "stall_len": stall[1],
        "caught": control["pass"],
        **{key: control[key] for key in ("missing", "accepted", "expected", "first_cycle", "transfers", "accepted_handshakes") if key in control},
    }
    report["checks"].append({"name": "throughput_negative_control", "pass": control["pass"], "detail": control["detail"]})

    ok = all(check["pass"] for check in report["checks"])
    report["status"], report["exit"] = ("pass", EXIT_PASS) if ok else ("fail", EXIT_FAIL)
    report["wall_time_s"] = round((dt.datetime.now(dt.timezone.utc) - started).total_seconds(), 2)
    report["logs"] = logs
    return report


def record_problems(report: dict, root: Path = REPO_ROOT) -> list[str]:
    """Ways a record is not a passed throughput count of the committed
    netlist over the row's window (empty means clean)."""
    problems = []
    if report.get("schema") != SCHEMA:
        problems.append(f"schema is {report.get('schema')!r}, not {SCHEMA!r}")
    if (report.get("status"), report.get("exit")) != ("pass", EXIT_PASS):
        problems.append(f"status/exit is {report.get('status')!r}/{report.get('exit')!r}")
    netlist = report.get("netlist")
    if not isinstance(netlist, dict):
        return problems + [f"netlist is {netlist!r}, not an object"]
    if netlist.get("sha256") != gl.sha256_file(root / gl.NETLIST):
        problems.append(f"netlist sha256 {netlist.get('sha256')} is not the committed {gl.NETLIST}'s")
    if netlist.get("recorded_sha256") != netlist.get("sha256"):
        problems.append(f"recorded netlist sha256 {netlist.get('recorded_sha256')} differs from the simulated {netlist.get('sha256')}")
    for key in ("cells", "cell_types", "flops"):
        if not isinstance(netlist.get(key), int) or isinstance(netlist.get(key), bool) or netlist[key] < 1:
            problems.append(f"netlist {key} is {netlist.get(key)!r}")
    if netlist.get("flops_reset_by") != "rst_n":
        problems.append(f"netlist flops_reset_by is {netlist.get('flops_reset_by')!r}")
    defaults = dgm.DEFAULTS
    if report.get("parameters") != {
        "N": defaults["n"],
        "W": defaults["w"],
        "C_RCT": defaults["c_rct"],
        "C_APT": defaults["c_apt"],
        "C_LIVE": list(defaults["c_live"]),
        "K": defaults["k"],
        "L": dgm.qualification_length(defaults["w"], defaults["c_rct"], defaults["c_live"]),
    }:
        problems.append(f"parameters are {report.get('parameters')!r}, not digital_model.DEFAULTS")
    models = report.get("cell_models")
    if not isinstance(models, list) or [model.get("path", "").rsplit("/", 1)[-1] for model in models] != list(gl.CELL_MODELS):
        problems.append(f"cell_models are {models!r}, not {list(gl.CELL_MODELS)}")
    else:
        for model in models:
            if not SHA256.fullmatch(str(model.get("sha256"))):
                problems.append(f"cell model {model.get('path')}: sha256 {model.get('sha256')!r}")
    pdk = report.get("pdk") or {}
    if pdk.get("release") != pdk.get("pinned_release") or not pdk.get("release"):
        problems.append(f"pdk release {pdk.get('release')!r} is not the pinned {pdk.get('pinned_release')!r}")
    tools = report.get("tools")
    for name in ("cocotb", "iverilog", "vvp", "python"):
        if not (tools or {}).get(name):
            problems.append(f"tools.{name} is {(tools or {}).get(name)!r}")
    bench = report.get("bench") or {}
    sources = [(source.get("path"), source.get("sha256")) for source in bench.get("sources") or []]
    wanted = [(path, gl.sha256_file(root / path)) for path in BENCH_SOURCES]
    if sources != wanted:
        problems.append(f"bench.sources are {sources}, not the committed {[path for path, _ in wanted]} with their hashes")
    if bench.get("simulation") != SIMULATION or (bench.get("top"), bench.get("module"), bench.get("case")) != (BENCH_TOP, BENCH_MODULE, BENCH_CASE):
        problems.append(f"bench is {bench!r}, not the throughput bench at zero delay")

    block = cm.WORD_BITS * defaults["k"]
    window = report.get("window") or {}
    if (window.get("samples_per_block"), window.get("blocks")) != (block, WINDOW_BLOCKS):
        problems.append(f"window holds {window.get('blocks')} blocks of {window.get('samples_per_block')}, not {WINDOW_BLOCKS} of {block}")
    periods = _count(window.get("sample_periods"))
    if periods is None or periods < MIN_SAMPLE_PERIODS or periods != WINDOW_BLOCKS * block:
        periods = 0
        problems.append(
            f"window sample_periods is {window.get('sample_periods')!r}, not the {WINDOW_BLOCKS * block} of "
            f"{WINDOW_BLOCKS} blocks (at least {MIN_SAMPLE_PERIODS})"
        )
    startup = report.get("startup") or {}
    first = _count(startup.get("first_word_cycle"))
    if first is None or first < 1:
        first = 0
        problems.append(f"startup first_word_cycle is {startup.get('first_word_cycle')!r}")
    if (startup.get("sample_periods"), window.get("first_cycle"), window.get("last_cycle")) != (first + 1, first + 1, first + periods):
        problems.append(
            f"window {window.get('first_cycle')}..{window.get('last_cycle')} and startup {startup.get('sample_periods')} "
            f"do not follow the first word on cycle {first}"
        )
    stream = report.get("stream") or {}
    if stream.get("samples") != first + 1 + periods or not SHA256.fullmatch(str(stream.get("vectors_sha256"))):
        problems.append(f"stream is {stream!r}, not the startup plus the window")
    model = report.get("model") or {}
    model_final = model.get("final") or {}
    if model.get("accepted_in_window") != WINDOW_BLOCKS or model_final.get("fault") != 0 or model_final.get("trip_count") != 0:
        problems.append(f"model is {model!r}: the stream must be healthy and accept one word per block")
    runs = report.get("runs") or {}
    if not isinstance(runs, dict) or set(runs) != {period.key for period in PERIODS}:
        problems.append(f"runs are {sorted(runs) if isinstance(runs, dict) else runs!r}, not {[period.key for period in PERIODS]}")
    else:
        for period in PERIODS:
            entry = runs[period.key]
            for needle in _run_problems(entry, period, block, WINDOW_BLOCKS, first, stream.get("samples")):
                problems.append(f"run {period.key}: {needle}")
    control = report.get("negative_control") or {}
    if control.get("caught") is not True:
        problems.append(f"negative control was not caught: {control.get('caught')!r}")
    stall_at = first + 1 + periods // 2
    if (control.get("stall_len"), control.get("period_ns")) != (STALL_CYCLES, CONTROL.period_ns) or control.get("stall_at") != stall_at:
        problems.append(
            f"negative control is {control!r}, not the {STALL_CYCLES}-cycle stall from the middle of the {CONTROL.period_ns:g} ns run's window"
        )
    if _count(control.get("missing")) is None or control["missing"] < 1:
        problems.append(f"negative control missing words is {control.get('missing')!r}")
    transfers = _count(control.get("transfers"))
    if transfers is None or transfers != _count(control.get("accepted_handshakes")):
        problems.append("negative control transfer log length does not match the accepted handshake count")
    control_stall_at = _count(control.get("stall_at"))
    if _count(control.get("first_cycle")) is None or control_stall_at is None or control["first_cycle"] < control_stall_at:
        problems.append(f"negative control first_cycle is {control.get('first_cycle')!r}, before its stall at {control.get('stall_at')!r}")
    reading = " ".join(report.get("reading") or [])
    for needle in READING_NEEDLES:
        if needle not in reading:
            problems.append(f"reading does not say {needle!r}")
    if not report.get("checks") or any(not check.get("pass") for check in report["checks"]):
        problems.append("a check of the record did not pass")
    return problems


def _count(value) -> int | None:
    """``value`` when it is a non-negative integer that is not a bool, else
    ``None``."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _run_problems(entry: Mapping, period: Period, block: int, blocks: int, first: int, samples) -> list[str]:
    """Ways one period's entry is not the row's count."""
    problems = []
    if (entry.get("period_ns"), entry.get("clock_mhz")) != (period.period_ns, period.mhz):
        problems.append(f"period is {entry.get('period_ns')!r} ns / {entry.get('clock_mhz')!r} MHz, not {period.period_ns:g} ns / {period.mhz:g} MHz")
    if entry.get("period_measured_ns") != period.period_ns:
        problems.append(f"measured period is {entry.get('period_measured_ns')!r} ns, expected {period.period_ns:g} ns")
    accepted, expected = entry.get("accepted"), entry.get("expected")
    if (accepted, expected) != (blocks, blocks) or entry.get("transfers") != blocks + 1:
        problems.append(
            f"accepted {accepted} of {expected} in the window and {entry.get('transfers')} transfers over the run, "
            f"not {blocks} of {blocks} and {blocks + 1}"
        )
    if entry.get("accepted_handshakes") != blocks + 1:
        problems.append(f"bench counted {entry.get('accepted_handshakes')!r} accepted handshakes, expected {blocks + 1}")
    if entry.get("rate") != rate(blocks, blocks * block, period.period_ns):
        problems.append(f"rate is {entry.get('rate')!r}, not the {blocks} accepted words over {blocks * block} periods of {period.period_ns:g} ns")
    if entry.get("final") != {"fault": 0, "fault_src": 0, "trip_count": 0}:
        problems.append(f"final registers are {entry.get('final')!r}, not fault 0, fault_src 0, trip_count 0")
    if (entry.get("fed_cycles"), entry.get("ready_cycles"), entry.get("data_ready_low_cycles")) != (samples, samples, 0):
        problems.append(
            f"data_ready: fed {entry.get('fed_cycles')}, ready {entry.get('ready_cycles')}, low {entry.get('data_ready_low_cycles')}; "
            f"the stream has {samples}"
        )
    startup = entry.get("startup") or {}
    if (startup.get("sample_periods"), startup.get("ns")) != (first + 1, (first + 1) * period.period_ns):
        problems.append(f"startup is {startup!r}, not {first + 1} sample periods of {period.period_ns:g} ns")
    return problems


def format_report(report: dict, logs: Mapping[str, str] | None = None) -> str:
    """The run's report as text; ``logs`` (scratch, never recorded) names
    where each simulator run's output was kept."""
    logs = logs or {}
    lines = ["== sg13g2-trng sustained throughput of flow/trng_digital_synth.v (the RATE row's count) =="]
    netlist = report.get("netlist")
    if netlist:
        parameters = report.get("parameters", {})
        lines.append(
            f"netlist sha256 {netlist.get('sha256', '')[:12]}…: {netlist.get('cells', '?')} cells, {netlist.get('flops', '?')} flops all reset by "
            f"{netlist.get('flops_reset_by')}; parameters " + ", ".join(f"{key} {value}" for key, value in parameters.items())
        )
    if report.get("pdk") and report.get("cell_models"):
        lines.append(
            f"cell models: {report['pdk']['name']} release {report['pdk']['release']} via {report['pdk']['resolved_via']}: "
            + ", ".join(f"{model['path'].rsplit('/', 1)[-1]} sha256 {model['sha256'][:12]}…" for model in report["cell_models"])
        )
    if report.get("tools"):
        lines.append("tools: " + ", ".join(f"{name} {value}" for name, value in report["tools"].items() if name != "host"))
    compiler = report.get("compiler", {})
    if compiler:
        lines.append(
            f"Icarus diagnostics: {compiler.get('ifnone_edge_sensitive_path', 0)} timing-only `ifnone` notices, {compiler.get('other', 0)} other"
        )
    for check in report["checks"]:
        lines.append(f"  {'PASS' if check['pass'] else 'FAIL'}  {check['name']}: {check['detail']}")
    if report.get("skip_reason"):
        lines.append(f"SKIP: {report['skip_reason']}")
    window, startup = report.get("window"), report.get("startup")
    if window and startup:
        model_final = report["model"]["final"]
        lines.append(
            f"stream: {report['stream']['samples']} healthy samples (seed {report['stream']['seed']}); "
            f"start-up {startup['sample_periods']} sample periods through the first accepted word on cycle {startup['first_word_cycle']}; "
            f"window cycles {window['first_cycle']} to {window['last_cycle']}: {window['blocks']} blocks of {window['samples_per_block']} samples, "
            f"{window['sample_periods']} sample periods; the model accepts {report['model']['accepted_in_window']} words in it and ends with "
            f"fault {model_final['fault']}, trip_count {model_final['trip_count']}"
        )
    for entry in (report.get("runs") or {}).values():
        rate_ = entry["rate"]
        rate_text = "throughput unavailable"
        if entry["transfers"] is not None:
            rate_text = (
                f"{entry['accepted']} accepted words, {rate_['words_per_s']:.3f} words/s, "
                f"{rate_['bits_per_s']:,.1f} bit/s = {rate_['mbit_s']:.6f} Mbit/s; "
                f"floor {rate_['floor_mbit_s']} Mbit/s {'met' if rate_['meets_floor'] else 'NOT met'}, "
                f"stretch {rate_['stretch_mbit_s']} Mbit/s {'met' if rate_['meets_stretch'] else 'NOT met'}; "
                f"start-up {entry['startup']['sample_periods']} periods = {entry['startup']['us']} us"
            )
        final = entry["final"]
        final_text = "final registers unavailable" if final is None else f"fault {final['fault']}, trip_count {final['trip_count']}"
        wall = entry["wall_time_s"]
        wall_text = "wall time unavailable" if wall is None else f"{wall:.1f} s wall"
        lines.append(
            f"{entry['period_ns']:g} ns ({entry['clock_mhz']:g} MHz, {entry['label']}): {rate_text}; {final_text}; {wall_text}"
        )
    control = report.get("negative_control")
    if control:
        lines.append(f"negative control: {control['what']}; simulator log: {logs.get('throughput_negative_control', '')}")
    for statement in report.get("reading", []):
        lines.append(f"reading: {statement}")
    lines.append(f"RESULT: {report['status'].upper()}")
    return "\n".join(lines)


def write_record(directory: Path, report: dict) -> Path:
    """Append the run's record to ``directory`` as
    ``<UTC stamp>-<netlist hash prefix>.json``; refuse to overwrite, and
    refuse ``verification/records`` itself (``tests/test_gate_level.py``
    reads the newest ``records/*.json`` as a gate-level record)."""
    directory = Path(directory)
    if directory.resolve() == (HERE / "records").resolve():
        raise ValueError(
            f"{directory} holds gate-level records, read by tests/test_gate_level.py as the newest *.json: "
            f"a throughput record goes in a subdirectory such as {RECORD_DIR}"
        )
    return gl.write_record(directory, report)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 verification/throughput.py",
        description=(
            "sg13g2-trng sustained throughput: the RATE row's count of accepted words over at least 10^6 sample periods "
            f"with data_ready high, on {gl.NETLIST} at 8 MHz and 40 MHz at zero delay."
        ),
    )
    parser.add_argument("--build-dir", default=None, help="parent for build artifacts (default: verification/_build)")
    parser.add_argument(
        "--record",
        nargs="?",
        const=RECORD_DIR,
        default=None,
        metavar="DIR",
        help=f"also append the run's JSON record under DIR (default DIR: {RECORD_DIR})",
    )
    parser.add_argument(
        "--require-tools", action="store_true", help="fail instead of skipping when cocotb, Icarus or the PDK is missing"
    )
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args(argv)
    report = run_throughput(args.build_dir)
    logs = report.pop("logs", {})
    recorded = None
    if args.record and report["status"] in RECORD_STATUSES:
        recorded = write_record(Path(args.record), report)
        report["record"] = recorded.as_posix()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_report(report, logs))
        if recorded:
            print(f"record: {recorded}")
    if args.require_tools and report["status"] == "skipped":
        print(f"FAIL (--require-tools): {report['skip_reason']}", file=sys.stderr)
        return EXIT_FAIL
    return report["exit"]


if __name__ == "__main__":
    sys.exit(main())

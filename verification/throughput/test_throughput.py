"""cocotb bench of the ``RATE`` row's sustained-throughput count on the mapped netlist.

The top is ``trng_throughput_bench`` (``trng_throughput_bench.v`` beside
this file): the netlist ``flow/trng_digital_synth.v`` behind a clock whose
period the runner sets (125 ns for the row's 8.0 MHz baseline, 25 ns for
its 40 MHz stretch), a sample-vector memory loaded from the runner's file,
a consumer that holds ``data_ready`` high and a cycle-stamped transfer log.
The case feeds the whole vector stream at the simulator's clock rate,
``data_ready`` high throughout, reads the final registers and the bench's
ready and handshake counters back, closes the log and writes what it read.

The verdict is the runner's (``verification/throughput.py``): it replays
the normative model (``verification/digital_model.py``) on the same stream
with ``data_ready`` high and compares the log with the model's transfers,
cycle for cycle, over the counting window.  The bench here checks only what
it can see by itself: the vector memory was sized to the stream, the clock
runs at the period the runner asked for, the whole stream was fed, the
registers read back are defined, and a stall, when one was asked for, was
applied for exactly its cycles.

The negative control (``TRNG_THROUGHPUT_STALL_AT`` / ``_STALL_LEN``) is the
same run with the consumer's ``data_ready`` withdrawn by the bench top for
a stretch of the window; the bench passes there as well, and the runner's
comparison is what must fail.

Written for cocotb 1.9 and 2.x alike (only the API both share is used).
Run through ``python3 verification/throughput.py``.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from cocotb.utils import get_sim_time

VERIFICATION_DIR = Path(__file__).resolve().parent.parent
if str(VERIFICATION_DIR) not in sys.path:
    sys.path.insert(0, str(VERIFICATION_DIR))

import throughput as tp  # noqa: E402

#: The simulator precision of the bench top's `` `timescale 1ns/1ps``, in ns
#: per simulation step.
STEP_NS = 1e-3
#: The bench measures the clock period across these many edges and reads the
#: final registers this many edges after the one that follows the last
#: sample (``throughput.py`` records both).
PERIOD_EDGES = tp.PERIOD_EDGES
DRAIN = tp.DRAIN

PERIOD_NS = float(os.environ["TRNG_THROUGHPUT_PERIOD_NS"])
COUNT = int(os.environ["TRNG_THROUGHPUT_COUNT"])
STALL_AT = int(os.environ.get("TRNG_THROUGHPUT_STALL_AT", "0"))
STALL_LEN = int(os.environ.get("TRNG_THROUGHPUT_STALL_LEN", "0"))

_DETECT = os.environ.get("TRNG_THROUGHPUT_DETECT")
_CASE = "test_sustained_throughput"


def _record(check: str, detail) -> None:
    if _DETECT:
        with open(_DETECT, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"case": _CASE, "check": check, "detail": str(detail)[:2000]}) + "\n")


def require(condition, check: str, detail="") -> None:
    """A precondition of the count, named by ``check``."""
    if not condition:
        _record(check, detail)
    assert condition, f"[{check}] {detail}"


def _resolve(handle) -> int:
    value = handle.value
    assert value.is_resolvable, f"{handle._name} is X/Z: {value}"
    return int(value)


def _parameter(handle) -> int:
    value = handle.value
    assert not isinstance(value, (bytes, str)), f"{handle._name} is the string {value!r}, not an integer"
    return int(value)


@cocotb.test()
async def test_sustained_throughput(dut):
    """Feed the whole vector stream with ``data_ready`` high at the given
    clock period; collect the transfers, the final registers and the ready
    and handshake counters for the runner to compare with the model.

    The clock period is measured across ``PERIOD_EDGES`` edges while the
    DUT is held in reset, so the bench top's cycle counter still starts at
    the first fed edge; the stream then starts on the first rising edge
    after the falling edge that releases the reset, so cycle 0 takes the
    first sample."""
    require(
        _parameter(dut.SAMPLE_WORDS) == COUNT,
        "vector_memory_sized",
        f"SAMPLE_WORDS reads {_parameter(dut.SAMPLE_WORDS)}, the vector file holds {COUNT} samples",
    )

    for name in ("enable", "clear_fault", "test_req", "raw_in", "data_ready", "feed", "close_log"):
        getattr(dut, name).value = 0
    dut.ring_in.value = 0
    dut.rst_n.value = 0
    await RisingEdge(dut.clk)
    started = int(get_sim_time())
    for _ in range(PERIOD_EDGES):
        await RisingEdge(dut.clk)
    measured = (int(get_sim_time()) - started) * STEP_NS / PERIOD_EDGES
    require(
        abs(measured - PERIOD_NS) < STEP_NS,
        "clock_period",
        f"the clock runs at {measured} ns, the runner asked for {PERIOD_NS} ns",
    )
    await FallingEdge(dut.clk)
    dut.rst_n.value = 1
    dut.data_ready.value = 1
    dut.feed.value = 1

    await Timer((COUNT + DRAIN) * PERIOD_NS + 1, "ns")
    observed = {
        "period_ns": PERIOD_NS,
        "period_measured_ns": measured,
        "final": {
            "fault": _resolve(dut.fault),
            "fault_src": _resolve(dut.fault_src),
            "trip_count": _resolve(dut.trip_count),
        },
        "fed_cycles": _resolve(dut.fed_cycles),
        "ready_cycles": _resolve(dut.ready_cycles),
        "stall_cycles": _resolve(dut.stall_cycles),
        "accepted_handshakes": _resolve(dut.accepted_handshakes),
        "stall_at": STALL_AT,
        "stall_len": STALL_LEN,
        "sim_time_steps": int(get_sim_time()),
    }
    dut.close_log.value = 1
    await Timer(1, "ns")
    dut.close_log.value = 0
    dut.feed.value = 0
    dut.data_ready.value = 0

    require(observed["fed_cycles"] == COUNT, "stream_fed", f"{observed['fed_cycles']} fed cycles, the stream holds {COUNT} samples")
    require(
        observed["stall_cycles"] == STALL_LEN,
        "stall_applied",
        f"the DUT saw data_ready low on {observed['stall_cycles']} fed cycles, the control asked for {STALL_LEN}",
    )
    Path(os.environ["TRNG_THROUGHPUT_OBSERVED"]).write_text(json.dumps(observed, indent=2, sort_keys=True) + "\n", encoding="utf-8")

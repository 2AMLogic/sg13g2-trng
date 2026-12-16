"""cocotb + Icarus bench for ``rtl/trng_health_test.v``.

Drives the DUT's raw tap with the three reproducible fixture streams of
``verification/health_test_fixture.json`` and requires the sticky
``fault_rct`` / ``fault_apt`` / ``fault`` outputs to match the independent
reference model (``verification/health_model.py``) on every cycle, then
checks the trip timing the fixture configures:

* the healthy stream completes with ``fault`` clear;
* the stuck-at stream trips RCT exactly on sample ``c_rct`` -- the configured
  boundary -- and not one sample earlier;
* the biased stream trips APT on the cutoff-th match to the first bit
  within the configured window while RCT stays clear, since its longest
  run stays below the RCT cutoff;
* a tripped ``fault`` is sticky until reset.

Protocol: inputs are driven on the falling edge and absorbed on the next
rising edge; outputs are observed before each drive, so observation ``i`` is
the DUT's state after samples ``0 .. i-1`` -- exactly what
``health_model.expected_trace`` predicts for the same prefix.

Precondition: before any sample is driven, the DUT's ``C_RCT`` / ``C_APT`` /
``W`` must read back as the fixture's integers.  The runner hands them to the
simulator as ``TRNG_HEALTH_*`` defines, and a define that arrives as a string
literal (``"41"``, which cocotb 2.x's runner produces from a ``str`` value)
makes the RTL's cutoff the packed ASCII constant 13361: no fault case can
then trip, and only the healthy case -- vacuously -- passes.

Written for cocotb 1.9 and 2.x alike (only the API both share is used).
Run through ``python3 verification/smoke.py`` (writes the fixture's cutoffs
in as ``TRNG_HEALTH_*`` defines), which skips with a reason when cocotb or
Icarus is absent.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge

HERE = Path(__file__).resolve().parent
VERIFICATION_DIR = HERE.parent
sys.path.insert(0, str(VERIFICATION_DIR))

import health_model as hm  # noqa: E402

FIXTURE = json.loads((VERIFICATION_DIR / "health_test_fixture.json").read_text())
MONITOR = hm.HealthMonitor(
    c_rct=int(FIXTURE["c_rct"]),
    c_apt=int(FIXTURE["c_apt"]),
    window=int(FIXTURE["window"]),
)
CLK_NS = 10


def _stream(name: str) -> list[int]:
    spec = FIXTURE["streams"][name]
    n_bits = int(spec["n_bits"])
    if spec["kind"] == "uniform":
        return hm.uniform_bits(int(spec["seed"]), n_bits)
    if spec["kind"] == "stuck":
        return hm.stuck_bits(int(spec["value"]), n_bits)
    if spec["kind"] == "periodic":
        return hm.periodic_bits(spec["pattern"], n_bits)
    raise ValueError(f"unknown fixture stream kind {spec['kind']!r}")


def _flag(handle) -> int:
    value = handle.value
    assert value.is_resolvable, f"{handle._name} is X/Z: {value}"
    return int(value)


def _observe(dut) -> tuple[int, int, int]:
    return _flag(dut.fault_rct), _flag(dut.fault_apt), _flag(dut.fault)


def _built_with(dut) -> tuple[int, int, int]:
    """``(C_RCT, C_APT, W)`` the DUT was compiled with, as integers.

    A define that reached the simulator as a string literal (``"41"``) leaves
    the parameter a *string*; the RTL only turns it into the packed ASCII
    constant 13361 where it does arithmetic, while the handle still reads
    ``41`` -- so the type is checked before the value.
    """
    values: list[int] = []
    for name in ("C_RCT", "C_APT", "W"):
        value = getattr(dut, name).value
        assert not isinstance(value, (bytes, str)), (
            f"DUT {name} is the string {value!r}, not an integer: the simulator "
            "was given a string-literal TRNG_HEALTH_* define"
        )
        values.append(int(value))
    return values[0], values[1], values[2]


async def _drive(
    dut, bits: list[int], *, stall_before: int | None = None
) -> list[tuple[int, int, int]]:
    """Reset the DUT, stream ``bits`` into it and return observation ``i``
    for ``i`` in ``0..len(bits)`` (state after ``i`` samples).

    Requires first that the DUT was built with the fixture's cutoffs and
    window: against any other configuration no fault case can trip on the
    fixture's streams, and the healthy case would pass for that reason alone.

    Starts a clock on every call: a task belongs to the test that started
    it and dies with that test on both cocotb 1.9 and 2.x.
    """
    built = _built_with(dut)
    assert built == (MONITOR.c_rct, MONITOR.c_apt, MONITOR.window), (
        f"DUT built with (C_RCT, C_APT, W)={built}, the fixture says "
        f"{(MONITOR.c_rct, MONITOR.c_apt, MONITOR.window)}"
    )
    cocotb.start_soon(Clock(dut.clk, CLK_NS, "ns").start(start_high=False))
    dut.rst_n.value = 0
    dut.raw_bit.value = 0
    dut.raw_valid.value = 0
    await RisingEdge(dut.clk)
    await FallingEdge(dut.clk)
    dut.rst_n.value = 1
    observed: list[tuple[int, int, int]] = []
    for count in range(len(bits) + 1):
        observed.append(_observe(dut))
        if count == len(bits):
            break
        dut.raw_bit.value = int(bits[count])
        if count + 1 == stall_before:
            dut.raw_valid.value = 0
            await FallingEdge(dut.clk)
            assert _observe(dut) == observed[-1], "fault changed on an invalid sample"
        dut.raw_valid.value = 1
        await FallingEdge(dut.clk)
    dut.raw_valid.value = 0
    return observed


def _check_trace(
    dut_name: str, bits: list[int], observed: list[tuple[int, int, int]]
) -> None:
    expected = hm.expected_trace(bits, MONITOR)
    assert len(observed) == len(expected), (
        f"{dut_name}: observed {len(observed)} cycles, model predicts {len(expected)}"
    )
    for cycle, (got, want) in enumerate(zip(observed, expected)):
        assert got[:2] == want and got[2] == int(want[0] or want[1]), (
            f"{dut_name}: cycle {cycle} (after {cycle} samples): DUT (rct, apt, fault)="
            f"{got}, model={(want[0], want[1], int(want[0] or want[1]))}"
        )


@cocotb.test()
async def test_healthy_stream_completes_with_fault_clear(dut):
    """An unbiased stream crosses two full APT windows without any trip."""
    bits = _stream("healthy")
    assert len(bits) >= 2 * MONITOR.window, (
        "healthy stream must span at least two windows"
    )
    observed = await _drive(dut, bits)
    _check_trace("healthy", bits, observed)
    assert all(flag == (0, 0, 0) for flag in observed), (
        f"healthy stream raised fault: {observed[-1]}"
    )


@cocotb.test()
async def test_stuck_at_stream_trips_rct_at_the_configured_boundary(dut):
    """A tap stuck at 1 trips RCT on sample ``c_rct``: not before, not after."""
    bits = _stream("stuck_at")
    assert len(bits) >= MONITOR.c_rct
    observed = await _drive(dut, bits)
    _check_trace("stuck_at", bits, observed)
    rct_at, apt_at = hm.first_trip(bits, MONITOR)
    assert rct_at == MONITOR.c_rct, (
        f"model expects the RCT trip on sample {MONITOR.c_rct}, got {rct_at}"
    )
    first = next(i for i, flags in enumerate(observed) if flags[0])
    assert first == MONITOR.c_rct, (
        f"fault_rct first seen after {first} samples, expected {MONITOR.c_rct}"
    )
    assert observed[MONITOR.c_rct - 1] == (0, 0, 0), (
        "fault must be clear one sample before the boundary"
    )
    assert apt_at is None or apt_at >= rct_at
    assert observed[-1][2] == 1


@cocotb.test()
async def test_biased_stream_trips_apt_inside_the_window_without_rct(dut):
    """APT latches on the cutoff-th match in the first window of the biased stream."""
    bits = _stream("biased")
    window = MONITOR.window
    assert len(bits) >= 2 * window, "biased stream must span at least two windows"
    longest = hm.longest_run(bits)
    assert longest < MONITOR.c_rct, (
        f"fixture stream must stay below the RCT cutoff ({longest})"
    )
    matches = [i for i, bit in enumerate(bits[:window], start=1) if bit == bits[0]]
    assert len(matches) >= MONITOR.c_apt, "first window must reach the APT cutoff"
    cutoff_sample = matches[MONITOR.c_apt - 1]
    observed = await _drive(dut, bits, stall_before=cutoff_sample)
    first_apt = next((i for i, flags in enumerate(observed) if flags[1]), None)
    assert first_apt == cutoff_sample, (
        f"fault_apt first seen after {first_apt} samples, expected {cutoff_sample}"
    )
    assert all(flags[0] == 0 for flags in observed), "RCT tripped on the biased stream"
    _check_trace("biased", bits, observed)


@cocotb.test()
async def test_fault_is_sticky_until_reset(dut):
    """Once tripped, ``fault`` holds through healthy samples until ``rst_n``."""
    stuck = _stream("stuck_at")
    healthy = _stream("healthy")
    assert MONITOR.c_rct <= len(stuck) < len(stuck) + len(healthy)
    tail = healthy[: 3 * MONITOR.window]
    observed = await _drive(dut, stuck + tail)
    _check_trace("stuck_then_healthy", stuck + tail, observed)
    assert observed[-1] == (1, 0, 1), f"fault did not stay latched: {observed[-1]}"
    dut.rst_n.value = 0
    await FallingEdge(dut.clk)
    assert _observe(dut) == (0, 0, 0), f"reset did not clear fault: {_observe(dut)}"

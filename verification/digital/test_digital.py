"""cocotb + Icarus bench for ``rtl/trng_digital.v``.

The top is ``trng_digital_bench`` (``trng_digital_bench.v`` beside this
file): the DUT behind a simulator-generated clock, with a sample-vector
memory, a periodic consumer stall and a transfer log. The bench drives the
DUT and the normative cycle-level model (``verification/digital_model.py``)
with the same stimulus and requires identical pins on every cycle: the raw
tap, ``data_valid`` and ``data``, ``fault``, ``fault_src`` and
``trip_count``, and every transferred word.

Protocol: the inputs for rising edge ``i`` are driven on the falling edge
before it, and the consumer's view of edge ``i`` is read just before it, so
a word transfers on edge ``i`` exactly when that view has ``data_valid = 1``
and ``data_ready`` is high.  ``digital_model.DigitalPartition.cycle`` follows
the same convention.  ``raw_in`` and ``ring_in`` reach the core
through two-flop synchronizers, while host controls are sampled on the
current edge. Directed sample histories pre-load the first two crossing
values with enable low so sample 1 reaches the core on the first enabled
edge. The view on the edge after a sample is the state it left behind.

The cases:

* the [block fault acceptance trace](../spec/target-spec.md#block-fault-acceptance-trace),
  edge for edge: qualification, a full FIFO, the first trip on the raw RCT
  while the consumer stalls, the retrip on a per-ring liveness RCT, the
  latched flags persisting through a disable, the enabled clear and the
  disabled clear;
* the first-trip edge with ``data_ready`` rising on it: ``data_valid = 0``
  and zero transfers, and nothing stale after recovery;
* the retrip on the last (``L``-th) re-run sample, beside a trip one sample
  later, which is a first trip;
* a single transient trip: no latch, and the next word from 128
  post-qualification samples;
* the raw tap in every enabled state and the synchronization of the ``N + 1``
  partition crossings;
* the two host-requested restarts of the spec's second table, ``test_req``
  and an enabled ``clear_fault``, each on an edge with a word queued and
  ``data_ready`` rising;
* directed cutoffs: each ring's liveness RCT at its own ``C_LIVE``, the raw
  RCT at ``C_RCT`` and the APT at the ``C_APT``-th match, ``C - 1`` versus
  ``C``;
* the acceptance rules of ``test_req``, and a trip's priority over a
  coincident ``clear_fault``;
* seeded random stimulus, cycle by cycle;
* a long randomized stream fed from the vector file at the simulator's
  clock rate, replayed through the model: every transferred word and the
  final registers.

Every directed assertion names its check.  On a failure the case appends
``{"case", "check", "detail"}`` to the file named in ``TRNG_DIGITAL_DETECT``
before raising, so the smoke runner can require that a planted fault in the
RTL failed *that* assertion; a compile error or an unrelated failure does
not satisfy it.  The three cases a planted fault is required to fail are
declared ``strict=False``: they read the DUT's own pins and leave the
verdict to those assertions.

Precondition: the DUT is built with the parameters the runner passes as
``-P`` overrides.  Every case builds its model from the DUT's own
parameters, read back from the simulator, and from the per-ring cutoffs in
``TRNG_DIGITAL_C_LIVE`` (Icarus truncates a vector parameter wider than 32
bits in its VPI readback, so those are not read back; the DUT's derived
``L`` and ``LIVE_MAX`` are, and each ring's cutoff is checked by its own
directed case).

The same bench runs on the mapped netlist ``flow/trng_digital_synth.v``
(``verification/gate_level.py``, which sets ``TRNG_DIGITAL_NETLIST`` to the
netlist's SHA-256 and compiles this bench with ``-DTRNG_DUT_NETLIST``).  The
netlist carries no parameters: it was synthesized at the RTL's in-file
defaults, so the model is built from the parameters the runner passed to the
bench top and the derived ``L`` and ``LIVE_MAX`` are not read back.  The
runner asks ``digital_cases.inapplicable`` which cases that parameter set
cannot drive and does not run them, recording each with its reason; on the
RTL the same unmet precondition fails the case.

Written for cocotb 1.9 and 2.x alike (only the API both share is used).
Run through ``python3 verification/smoke.py``.
"""

from __future__ import annotations

import itertools
import json
import os
import random
import sys
from pathlib import Path

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer

HERE = Path(__file__).resolve().parent
VERIFICATION_DIR = HERE.parent
sys.path.insert(0, str(VERIFICATION_DIR))
sys.path.insert(0, str(HERE))

import conditioner_model as cm  # noqa: E402
import digital_model as dm  # noqa: E402
from digital_cases import TAP_RERUN_HEAD  # noqa: E402

#: The bench top's clock period in ns (``CLK_NS`` there, the RATE row's
#: baseline sample clock): the vector-fed case is timed on it, and every
#: driven edge reads its view just before the rising edge it drives.
CLK_NS = 125
RANDOM_SEED = 29
#: Idle edges between the last fed sample and the read of the final registers.
LONG_DRAIN = 8
#: The DUT's synchronizer depth, checked against the inputs it delays.
SYNC_STAGES = dm.SYNC_STAGES
#: The SHA-256 of the mapped netlist this bench is compiled with, set by
#: ``verification/gate_level.py``; empty when the DUT is the RTL.
NETLIST = os.environ.get("TRNG_DIGITAL_NETLIST", "")

_CASE = ""
_DETECT = os.environ.get("TRNG_DIGITAL_DETECT")


def _record(check: str, detail) -> None:
    if _DETECT:
        with open(_DETECT, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"case": _CASE, "check": check, "detail": str(detail)[:2000]}) + "\n")


def require(condition, check: str, detail="") -> None:
    """A directed assertion of the specification, named by ``check``."""
    if not condition:
        _record(check, detail)
    assert condition, f"[{check}] {detail}"


def case(func=None, *, strict: bool = True):
    """Declare a cocotb case that starts from a reset DUT and a fresh model.

    A strict case fails on the first edge whose pins differ from the
    model's.  A case declared ``strict=False`` -- one that a planted fault
    in the RTL is required to fail -- keeps driving past such an edge and
    leaves the verdict to its directed assertions, which read the DUT's own
    pins; if none of them objects, the first differing edge fails it.
    """

    def decorate(func):
        async def wrapper(dut):
            global _CASE
            _CASE = func.__name__
            model = await _start(dut)
            driver = Driver(dut, model, strict=strict)
            await func(dut, driver)
            driver.settle()

        wrapper.__name__ = func.__name__
        wrapper.__qualname__ = func.__name__
        wrapper.__doc__ = func.__doc__
        return cocotb.test()(wrapper)

    return decorate(func) if func is not None else decorate


def _resolve(handle) -> int:
    value = handle.value
    assert value.is_resolvable, f"{handle._name} is X/Z: {value}"
    return int(value)


def _parameter(handle) -> int:
    """A module parameter as an integer (a define or parameter override
    that reached the simulator as a string reads back as ``bytes``)."""
    value = handle.value
    assert not isinstance(value, (bytes, str)), (
        f"{handle._name} is the string {value!r}, not an integer"
    )
    return int(value)


def _period(dut) -> int:
    """The bench clock's period in ns, read back from the bench top and
    checked against this module's ``CLK_NS``: the long stream is timed on
    it, and every driven edge waits for it."""
    period = _parameter(dut.CLK_NS)
    require(period == CLK_NS, "bench_clock", f"the bench clock period is {period} ns, this module's CLK_NS is {CLK_NS}")
    return period


def _pins(dut) -> dm.Pins:
    """The consumer's view of the coming edge."""
    valid = _resolve(dut.data_valid)
    return dm.Pins(
        raw_bit=_resolve(dut.raw_bit),
        raw_valid=_resolve(dut.raw_valid),
        data=_resolve(dut.data) if valid else None,
        data_valid=bool(valid),
        fault=bool(_resolve(dut.fault)),
        fault_src=_resolve(dut.fault_src),
        trip_count=_resolve(dut.trip_count),
    )


def _registers(dut) -> tuple[bool, int, int]:
    return bool(_resolve(dut.fault)), _resolve(dut.fault_src), _resolve(dut.trip_count)


def _config(dut) -> dm.DigitalPartition:
    """The model, built from the DUT's own parameters.

    The per-ring cutoffs come from ``TRNG_DIGITAL_C_LIVE`` (the values the
    runner passed as ``-P`` overrides): Icarus reports a parameter wider than
    32 bits through VPI truncated to its low word, so ``C_LIVE`` is not read
    back.  The DUT's derived ``L`` and ``LIVE_MAX`` are, and must equal the
    model's; each ring's own cutoff is then checked by its directed case.

    A netlist has no parameters to read back: it was synthesized at the
    RTL's in-file defaults, which the runner bound to the values it passed
    before building.  ``L`` and each ring's cutoff are then exercised by the
    directed cases alone.
    """
    values = {name: _parameter(getattr(dut, name)) for name in ("N", "W", "C_RCT", "C_APT", "K")}
    c_live = tuple(int(cutoff) for cutoff in os.environ["TRNG_DIGITAL_C_LIVE"].split(","))
    model = dm.DigitalPartition(
        n=values["N"], w=values["W"], c_rct=values["C_RCT"], c_apt=values["C_APT"], c_live=c_live, k=values["K"]
    )
    if NETLIST:
        return model
    derived = (_parameter(dut.dut.L), _parameter(dut.dut.LIVE_MAX))
    require(
        derived == (model.length, max(model.c_live)),
        "dut_parameters",
        f"DUT derived (L, LIVE_MAX) {derived}, the model's {(model.length, max(model.c_live))} from {values} and C_LIVE {c_live}",
    )
    return model


async def _start(dut) -> dm.DigitalPartition:
    """Reset the DUT across a rising edge and release it on the falling edge
    before its first driven rising edge."""
    model = _config(dut)
    for name in ("enable", "clear_fault", "test_req", "raw_in", "data_ready", "feed", "stall", "close_log"):
        getattr(dut, name).value = 0
    dut.ring_in.value = 0
    dut.rst_n.value = 0
    await RisingEdge(dut.clk)
    await FallingEdge(dut.clk)
    dut.rst_n.value = 1
    return model


def _bus(ring) -> int:
    """Ring bits ``ring_bit[0]`` upward as the integer the ``ring_in`` port takes."""
    return sum(bit << index for index, bit in enumerate(ring))


def _raw_bits(words) -> list[int]:
    return [word & 1 for word in words]


def _word_of(words) -> int:
    """The conditioned word of a 128-sample block of sample words."""
    return cm.crc_word(_raw_bits(words))


def _opposite(word: int, bit: int) -> int:
    """The value opposite to bit ``bit`` of ``word``: held from the next
    sample on, it opens a fresh run on that bit."""
    return 1 - (word >> bit & 1)


def _raw_held(words, value: int) -> list[int]:
    """``words`` with the raw bit held at ``value``; the ring bits untouched."""
    return [word | 1 if value else word & ~1 for word in words]


def _ring_held(words, ring: int, value: int) -> list[int]:
    """``words`` with ring ``ring``'s bit held at ``value``; the rest untouched."""
    mask = 1 << (ring + 1)
    return [word | mask if value else word & ~mask for word in words]


def _biased(words, period) -> list[int]:
    """The raw bit replaced by ``period`` repeated from the first word; the
    ring bits untouched."""
    return [(word & ~1) | period[index % len(period)] for index, word in enumerate(words)]


def _transfer_edges(transfers, since: int = 0, until: int | None = None) -> list[int]:
    """Edges from ``since`` up to ``until`` (exclusive) that transferred a word."""
    return [edge for edge, _ in transfers if edge >= since and (until is None or edge < until)]


def _flags(view: dm.Pins) -> str:
    return (
        f"fault {view.fault}, fault_src {view.fault_src:03b}, trip_count {view.trip_count}, "
        f"data_valid {view.data_valid}"
    )


def _hex(words) -> list[str]:
    return [f"0x{word:08X}" for word in words]


def _h(word) -> str:
    """A data pin as text; ``None`` while no word is presented."""
    return "None" if word is None else f"{word:#010x}"


class Driver:
    """Drives rising edges, checks every one against the model and records
    what was driven and seen.

    ``views[e]`` is what the consumer sees on edge ``e`` (read before it,
    from the DUT's pins); ``after(e)`` is the state edge ``e`` left behind.
    ``v(k)`` is the edge that consumed the ``k``-th valid sample since the
    last initialization, from one.  A strict driver fails on the first edge
    whose pins differ from the model's; otherwise the differences are kept
    for :meth:`settle`.
    """

    def __init__(self, dut, model: dm.DigitalPartition, *, crossings: bool = False, strict: bool = True) -> None:
        self.dut = dut
        self.model = model
        self.crossings = crossings
        self.strict = strict
        #: How long after the falling edge the consumer's view is read: just
        #: before the coming rising edge, past every combinational path from
        #: the host pins once delays are annotated.
        self.settle_ns = _period(dut) / 2 - 1
        self.mismatches: list[str] = []
        self.inputs: list[dm.Inputs] = []
        self.views: list[dm.Pins] = []
        self.reruns: list[bool] = []
        self.transfers: list[tuple[int, int]] = []
        self.valid: list[int] = []
        self.idle = dm.Inputs(enable=0, ring=(0,) * model.n)

    def v(self, sample: int) -> int:
        """The edge index that consumed the ``sample``-th valid sample since
        the last initialization."""
        return self.valid[sample - 1]

    def words(self, words, **pins) -> list[dm.Inputs]:
        """``words`` as back-to-back enabled samples carrying ``pins``."""
        return [dm.Inputs.sample(word, self.model.n, enable=1, **pins) for word in words]

    def words_received(self, since: int = 0, until: int | None = None) -> list[int]:
        """Words transferred on edges from ``since`` up to ``until`` (exclusive)."""
        return [word for edge, word in self.transfers if edge >= since and (until is None or edge < until)]

    def after(self, edge: int) -> dm.Pins:
        """The state edge ``edge`` left behind, as read on the next edge."""
        return self.views[edge + 1]

    def settle(self) -> None:
        """Fail the case on the first edge whose pins differed from the
        model's, if a non-strict case's own assertions let them pass."""
        if self.mismatches:
            _record("model_pins", self.mismatches[0])
            raise AssertionError(self.mismatches[0] + f" ({len(self.mismatches)} differing edges in all)")

    async def edge(self, inputs: dm.Inputs) -> dm.Pins:
        """Drive one rising edge with ``inputs``; check the DUT's view of it
        against the model and apply it to the model."""
        dut = self.dut
        dut.enable.value = inputs.enable
        dut.clear_fault.value = inputs.clear_fault
        dut.test_req.value = inputs.test_req
        dut.raw_in.value = inputs.raw
        dut.ring_in.value = _bus(inputs.ring)
        dut.data_ready.value = inputs.data_ready
        await Timer(self.settle_ns, "ns")  # let the view settle after driving the host pins
        index = len(self.views)
        want, _ = self.model.cycle(inputs)
        got = _pins(dut)
        for field in ("raw_bit", "raw_valid", "data_valid", "data", "fault", "fault_src", "trip_count"):
            if getattr(got, field) != getattr(want, field):
                self.mismatches.append(
                    f"edge {index}: {field} is {getattr(got, field)!r}, model {getattr(want, field)!r}; "
                    f"inputs {inputs}; model state {self.model.state}, rerun {self.model.rerun}, "
                    f"qual_count {self.model.qual_count}"
                )
        if self.mismatches and self.strict:
            raise AssertionError(self.mismatches[0])
        if self.crossings and index >= SYNC_STAGES:
            source = self.inputs[index - SYNC_STAGES]
            synchronized = (
                _resolve(dut.sync_raw),
                tuple(_resolve(dut.sync_ring) >> bit & 1 for bit in range(self.model.n)),
            )
            require(
                synchronized == (source.raw, source.ring),
                "crossings_synchronized",
                f"edge {index}: synchronized crossings {synchronized}; inputs of edge "
                f"{index - SYNC_STAGES} {(source.raw, source.ring)}",
            )
        self.inputs.append(inputs)
        self.views.append(got)
        self.reruns.append(self.model.rerun)
        if got.raw_valid:
            self.valid.append(index)
        # A word transfers on this edge when the consumer's pins say so.
        if got.data_valid and inputs.data_ready:
            self.transfers.append((index, got.data))
        await FallingEdge(dut.clk)
        return got

    async def edges(self, inputs_list) -> list[dm.Pins]:
        return [await self.edge(inputs) for inputs in inputs_list]

    async def start_samples(self, inputs_list) -> list[dm.Pins]:
        """Pre-load the directed sample history while disabled, then enable.

        The first input word reaches the core on the first enabled edge.
        Controls and raw_valid still follow the current edge.
        """
        prefill = [inputs.replaced(enable=0) for inputs in inputs_list[:SYNC_STAGES]]
        return await self.edges(prefill + inputs_list[SYNC_STAGES:])

    async def initialize(self) -> None:
        """The diagnostic initialization: ``enable = 0`` and ``clear_fault =
        1`` across rising edges, then ``clear_fault`` released.  Valid
        samples are numbered from one again after it."""
        await self.edges([self.idle.replaced(clear_fault=1)] * 3 + [self.idle])
        self.valid = []
        view = self.views[-1]
        require(
            view.trip_count == 0
            and not view.fault
            and view.fault_src == 0
            and not view.data_valid
            and not view.raw_valid,
            "diagnostic_initialization",
            f"after the disabled clear: raw_valid {view.raw_valid}, {_flags(view)}",
        )

    async def disable(self, edges: int = 4) -> dm.Pins:
        """Drive ``enable = 0`` for ``edges`` rising edges; return the view
        of the following edge, the state they left behind."""
        await self.edges([self.idle] * (edges + 1))
        return self.views[-1]


@case(strict=False)
async def test_block_fault_acceptance_trace(dut, d):
    """The ``Block fault acceptance trace`` of the spec, edge for edge."""
    m = d.model
    length, c_rct = m.length, m.c_rct
    ring = min(range(m.n), key=lambda index: m.c_live[index])
    require(m.c_live[ring] < length, "trace_setup", f"no ring trips inside the re-run: C_LIVE {m.c_live}, L {length}")
    healthy = dm.uniform_samples(RANDOM_SEED, 2 * length + 512, m.n)
    await d.initialize()
    base = len(d.views)
    # data_ready = 0 throughout qualification and two blocks, and still on
    # the first-trip edge; it rises on the next edge, the first of the re-run.
    k = length + 256 + c_rct
    stream = (
        healthy[: length + 256]
        + _raw_held(healthy[length + 256 : k], _opposite(healthy[length + 255], 0))
        + _ring_held(healthy[k : k + m.c_live[ring]], ring, _opposite(healthy[k - 1], ring + 1))
    )
    await d.start_samples(d.words(stream[: length + 259], data_ready=0))
    queued = stream[: length + 256]
    first, second = _word_of(queued[length : length + 128]), _word_of(queued[length + 128 :])
    require(not d.views[d.v(length)].data_valid, "qualification_edge_valid", "a word was valid on the L-th qualification sample")
    full = d.views[-1]
    both = (_resolve(dut.dut.u_conditioner.head_valid), _resolve(dut.dut.u_conditioner.tail_valid))
    require(
        full.data_valid and full.data == first and both == (1, 1) and first != second,
        "fifo_full",
        f"with both words enqueued: data_valid {full.data_valid}, data {_h(full.data)}, "
        f"expected head {first:#010x}, FIFO valid bits {both}",
    )
    await d.edges(d.words(stream[length + 259 : k + 2], data_ready=0))
    trip = base + k + 1
    await d.edges(d.words(stream[k + 2 :] + healthy[k + m.c_live[ring] : k + m.c_live[ring] + 5], data_ready=1))
    retrip = d.v(k + m.c_live[ring])
    require(d.v(k) == trip, "trip_edge_setup", f"the first trip landed on edge {d.v(k)}, expected {trip}")
    view = d.views[trip]
    require(
        not view.data_valid and not view.fault and view.fault_src == 0 and not d.words_received(),
        "first_trip_edge",
        f"first-trip edge {trip} with two words queued: {_flags(view)}, words received {_hex(d.words_received())}",
    )
    after = d.after(trip)
    require(
        after.trip_count == 1 and not after.fault and after.fault_src == 0 and not after.data_valid,
        "first_trip_counts",
        f"after the first trip: {_flags(after)}",
    )
    for edge in range(trip + 1, retrip + 1):
        before = d.views[edge]
        require(
            not before.data_valid and before.trip_count == 1 and not before.fault and before.fault_src == 0,
            "rerun_gated",
            f"re-run edge {edge} with data_ready high: {_flags(before)}",
        )
    require(not d.words_received(trip), "rerun_no_transfer", f"words transferred from the trip edge on: {_hex(d.words_received(trip))}")
    view = d.views[retrip]
    require(not view.data_valid and not view.fault and view.trip_count == 1, "retrip_edge", f"retrip edge {retrip}: {_flags(view)}")
    latched = d.after(retrip)
    require(
        latched.fault and latched.fault_src == dm.SRC_LIVE and latched.trip_count == 1 and not latched.data_valid,
        "retrip_latches",
        f"after the retrip on re-run sample {m.c_live[ring]} (edge {retrip}): {_flags(latched)}",
    )
    # The raw tap on every enabled valid sample.
    tap = stream + healthy[k + m.c_live[ring] : k + m.c_live[ring] + 5]
    for sample in range(1, len(d.valid) + 1):
        word = tap[sample - 1]
        view = d.views[d.v(sample)]
        require(
            view.raw_valid == 1 and view.raw_bit == word & 1,
            "raw_tap",
            f"valid sample {sample}: raw_valid {view.raw_valid}, raw_bit {view.raw_bit}, input {word & 1}",
        )
    # The very first disabled edge preserves the latched flags and count.
    view = await d.edge(d.idle.replaced(data_ready=1))
    require(
        not view.raw_valid and not view.data_valid and _registers(dut) == (True, dm.SRC_LIVE, 1),
        "latched_flags_persist_disabled",
        f"first disabled edge: {_flags(view)}, raw_valid {view.raw_valid}; registers {_registers(dut)}",
    )
    # Re-enable without a clear: the latch and count must persist.
    view = await d.edge(dm.Inputs.sample(healthy[-1], m.n, enable=1, data_ready=1))
    require(
        view.raw_valid == 1 and not view.data_valid and _registers(dut) == (True, dm.SRC_LIVE, 1),
        "relatch_persists",
        f"first re-enabled edge without a clear: {_flags(view)}, registers {_registers(dut)}",
    )
    await d.disable()
    # Clear on the very first enabled edge, while the sample synchronizers
    # still contain disabled samples. The count must survive the pulse.
    fresh = dm.uniform_samples(RANDOM_SEED + 50, 2 * (length + 256), m.n)
    view = await d.edge(dm.Inputs.sample(fresh[0], m.n, enable=1, clear_fault=1, data_ready=1))
    require(
        view.raw_valid == 1 and not view.data_valid and _registers(dut) == (False, 0, 1)
        and m.state == "qualify" and m.qual_count == 0,
        "enabled_clear",
        f"first enabled edge with clear: {_flags(view)}, raw_valid {view.raw_valid}; registers {_registers(dut)}",
    )
    # Queue a word again, then withdraw enable on the edge that raises ready.
    await d.edges(d.words(fresh[1 : length + 132], data_ready=0))
    require(d.views[-1].data_valid, "disable_ready_setup", "no queued word before disable")
    disable_edge = len(d.views)
    view = await d.edge(d.idle.replaced(data_ready=1))
    require(
        not view.raw_valid and not view.data_valid and not d.words_received(disable_edge)
        and _registers(dut) == (False, 0, 1),
        "disable_ready_edge",
        f"first disabled edge with ready high: {_flags(view)}, raw_valid {view.raw_valid}",
    )
    # Re-enable for four edges, then disable with a one-edge clear. Count one
    # must be zeroed at that first disabled edge even with enabled samples
    # still in the synchronizers.
    view = await d.edge(dm.Inputs.sample(fresh[length + 132], m.n, enable=1, data_ready=1))
    require(
        view.raw_valid == 1 and not view.data_valid and not d.words_received(disable_edge),
        "reenable_empty",
        f"first re-enabled edge: {_flags(view)}, raw_valid {view.raw_valid}",
    )
    await d.edges(d.words(fresh[length + 133 : length + 136], data_ready=0))
    view = await d.edge(d.idle.replaced(clear_fault=1))
    require(
        not view.raw_valid and not view.data_valid and _registers(dut) == (False, 0, 0),
        "disabled_clear",
        f"first disabled edge with clear: {_flags(view)}, registers {_registers(dut)}",
    )


@case(strict=False)
async def test_first_trip_on_a_ready_edge_transfers_nothing(dut, d):
    """From initialization with ``data_ready`` rising on the first-trip edge:
    the consumer reads ``data_valid = 0``, no word transfers, and after
    recovery the first word is a fresh one."""
    m = d.model
    length, c_rct = m.length, m.c_rct
    healthy = dm.uniform_samples(RANDOM_SEED + 1, 3 * length + 512, m.n)
    await d.initialize()
    k = length + 256 + c_rct
    stream = (
        healthy[: length + 256]
        + _raw_held(healthy[length + 256 : k], _opposite(healthy[length + 255], 0))
        + healthy[k : k + length + 134]
    )
    # Raw sample k enters at index k - 1. Raise ready when it reaches the core.
    ready_at = k - 1 + SYNC_STAGES
    await d.start_samples(d.words(stream[:ready_at], data_ready=0))
    await d.edges(d.words(stream[ready_at:], data_ready=1))

    trip = d.v(k)
    ready = (d.inputs[trip - 1].data_ready, d.inputs[trip].data_ready)
    require(ready == (0, 1), "ready_rises_on_trip", f"data_ready before and on first-trip edge {trip}: {ready}")
    before = d.views[trip - 1]
    queued = stream[length : length + 256]
    require(
        before.data_valid and before.data == _word_of(queued[:128]),
        "word_queued",
        f"before the trip edge: data_valid {before.data_valid}, data {_h(before.data)}",
    )
    view = d.views[trip]
    require(
        not view.data_valid and trip not in _transfer_edges(d.transfers),
        "trip_edge_data_valid",
        f"first-trip edge {trip} with data_ready high and two words queued: data_valid {view.data_valid}, "
        f"transfer edges {_transfer_edges(d.transfers)}",
    )
    after = d.after(trip)
    require(
        view.trip_count == 0 and after.trip_count == 1 and not after.fault and after.fault_src == 0 and not after.data_valid,
        "first_trip_counts",
        f"trip_count before the first trip: {view.trip_count}, after the edge: {_flags(after)}",
    )
    fresh_word = _word_of(healthy[k + length : k + length + 128])
    received = d.words_received(trip)
    require(
        received == [fresh_word] and _transfer_edges(d.transfers, trip) == [d.v(k + length + 128) + 1],
        "stale_words_flushed",
        f"words after the trip: {_hex(received)} on edges {_transfer_edges(d.transfers, trip)}, "
        f"expected {[f'{fresh_word:#010x}']} on edge {d.v(k + length + 128) + 1}",
    )
    require(fresh_word not in (_word_of(queued[:128]), _word_of(queued[128:])), "fresh_word_differs", "the fresh block conditioned to a flushed word")


@case(strict=False)
async def test_retrip_on_the_last_rerun_sample_latches_fault(dut, d):
    """A ring stopped from the first re-run sample with ``C_LIVE = L``
    retrips on the last (``L``-th) re-run sample and latches ``fault``; the
    same ring stopped one sample later trips after the re-run has passed,
    which is a first trip."""
    m = d.model
    length, c_rct = m.length, m.c_rct
    ring = next((index for index, cutoff in enumerate(m.c_live) if cutoff == length), None)
    require(ring is not None, "boundary_setup", f"no ring has C_LIVE = L = {length}: C_LIVE {m.c_live}")
    healthy = dm.uniform_samples(RANDOM_SEED + 2, 4 * (length + c_rct) + 64, m.n)
    trip_sample = length + c_rct

    async def attempt(stop_at: int, at: int) -> int:
        """Qualify, trip on a held raw bit, hold ``ring`` from re-run sample
        ``stop_at``; return the valid-sample index of the liveness trip."""
        await d.initialize()
        source = healthy[at:]
        k = trip_sample
        clean = stop_at - 1
        stream = source[:length] + _raw_held(source[length : k], _opposite(source[length - 1], 0))
        stream += source[k : k + clean]
        stream += _ring_held(source[k + clean : k + clean + m.c_live[ring]], ring, _opposite(stream[-1], ring + 1))
        stream += source[k + clean + m.c_live[ring] : k + clean + m.c_live[ring] + 4]
        await d.start_samples(d.words(stream, data_ready=1))
        return k + m.c_live[ring] + clean

    sample = await attempt(1, 0)
    edge = d.v(sample)
    view = d.after(edge)
    require(
        view.fault and view.fault_src == dm.SRC_LIVE and view.trip_count == 1 and not view.data_valid,
        "retrip_last_sample",
        f"retrip on re-run sample {m.c_live[ring]} = L (edge {edge}): {_flags(view)}",
    )
    require(
        not d.views[edge].data_valid and not d.words_received(edge),
        "retrip_edge",
        f"the retrip edge {edge}: data_valid {d.views[edge].data_valid}, words received {_hex(d.words_received(edge))}",
    )

    sample = await attempt(2, 2 * (length + c_rct) + 16)
    edge = d.v(sample)
    view = d.after(edge)
    require(
        not view.fault and view.fault_src == 0 and view.trip_count == 2 and not view.data_valid,
        "trip_after_the_rerun_is_first",
        f"trip on re-run sample {m.c_live[ring] + 1} (edge {edge}), after the re-run passed: {_flags(view)}",
    )


@case
async def test_single_transient_trip_recovers_into_a_fresh_word(dut, d):
    """One transient trip followed by ``L`` clean samples: no latch, and
    the next word is conditioned from the 128 samples after requalification."""
    m = d.model
    length, c_rct = m.length, m.c_rct
    healthy = dm.uniform_samples(RANDOM_SEED + 3, 2 * length + 512, m.n)
    await d.initialize()
    k = length + 128 + c_rct
    stream = (
        healthy[: length + 128]
        + _raw_held(healthy[length + 128 : k], _opposite(healthy[length + 127], 0))
        + healthy[k : k + length + 132]
    )
    await d.start_samples(d.words(stream, data_ready=1))
    trip = d.v(k)
    earlier = _word_of(healthy[length : length + 128])
    require(
        _transfer_edges(d.transfers, 0, trip) == [d.v(length + 128) + 1] and d.words_received(0, trip) == [earlier],
        "word_before_trip",
        f"words before the trip: {_hex(d.words_received())} on edges {_transfer_edges(d.transfers)}",
    )
    for edge in range(trip, d.v(k + length) + 1):
        require(not d.views[edge].data_valid, "transient_gates", f"data_valid on re-run edge {edge}")
    fresh_word = _word_of(healthy[k + length : k + length + 128])
    received = d.words_received(trip)
    require(
        received == [fresh_word] and _transfer_edges(d.transfers, trip) == [d.v(k + length + 128) + 1],
        "fresh_word",
        f"words after the trip: {_hex(received)} on edges {_transfer_edges(d.transfers, trip)}, expected "
        f"{fresh_word:#010x} on edge {d.v(k + length + 128) + 1}",
    )
    require(fresh_word != earlier, "fresh_word_differs", "the fresh block conditioned to the earlier word")
    straddling = _raw_held(healthy[k - 1 : k], 1) + healthy[k : k + 127]
    require(cm.crc_word(_raw_bits(straddling)) != fresh_word, "no_straddling_block", "the word includes samples from before the trip")
    require(not d.views[-1].fault and d.views[-1].trip_count == 1, "no_latch", f"after recovery: {_flags(d.views[-1])}")


@case
async def test_raw_tap_is_never_gated(dut, d):
    """``raw_valid`` is high and ``raw_bit`` is the synchronized input on
    every enabled edge, through start-up, a re-run, backpressure and a
    latched fault, and low when disabled; each partition crossing is two
    clocks deep."""
    m = d.model
    length, c_rct = m.length, m.c_rct
    ring = min(range(m.n), key=lambda index: m.c_live[index])
    healthy = dm.uniform_samples(RANDOM_SEED + 4, 2 * length + 512, m.n)
    d.crossings = True
    await d.initialize()
    k = length + c_rct
    head = TAP_RERUN_HEAD
    require(
        m.c_live[ring] + head <= length,
        "tap_setup",
        f"ring {ring} held from re-run sample {head + 1} trips on re-run sample {head + m.c_live[ring]}, "
        f"past the re-run of L = {length} samples: a first trip, so nothing latches",
    )
    stream = (
        healthy[:k]
        + _raw_held(healthy[k : k + c_rct], _opposite(healthy[k - 1], 0))
        + healthy[k + c_rct : k + c_rct + head]
        + _ring_held(
            healthy[k + c_rct + head : k + c_rct + head + m.c_live[ring] + 8], ring, _opposite(healthy[k + c_rct + head - 1], ring + 1)
        )
    )
    await d.start_samples(d.words(stream, data_ready=0))
    retrip = k + c_rct + head + m.c_live[ring]
    require(d.after(d.v(retrip)).fault, "tap_setup", f"the scenario did not latch: {_flags(d.after(d.v(retrip)))}")
    enabled = [view for view, inputs in zip(d.views, d.inputs) if inputs.enable]
    require(enabled and all(view.raw_valid == 1 for view in enabled), "raw_valid_enabled", "raw_valid dropped while enabled")
    require(any(view.fault for view in enabled), "raw_valid_in_fault", "no enabled edge with fault latched")
    require(any(d.reruns[edge] for edge in d.valid), "raw_valid_in_rerun", "no enabled edge inside a re-run")
    require(all(not d.inputs[edge].data_ready for edge in d.valid), "raw_valid_in_backpressure", "no enabled edge with data_ready low")
    for edge in range(SYNC_STAGES, len(d.views)):
        source = d.inputs[edge - SYNC_STAGES]
        require(
            (d.views[edge].raw_valid, d.views[edge].raw_bit) == (d.inputs[edge].enable, source.raw),
            "raw_tap_synchronized",
            f"edge {edge}: raw_valid {d.views[edge].raw_valid}, raw_bit {d.views[edge].raw_bit}; "
            f"enable {d.inputs[edge].enable} on this edge, raw {source.raw} on edge {edge - SYNC_STAGES}",
        )
    view = await d.disable()
    require(not view.raw_valid and not view.data_valid, "raw_valid_disabled", f"disabled: raw_valid {view.raw_valid}, data_valid {view.data_valid}")


async def _host_restart(d, control: str, check: str, seed: int) -> None:
    """The spec's second table: enabled, qualified and healthy with
    ``data_ready = 0`` and one known word queued; ``data_ready`` rises on the
    edge that samples ``control`` alone."""
    m = d.model
    length = m.length
    healthy = dm.uniform_samples(seed, 2 * length + 512, m.n)
    await d.initialize()
    queued_at = length + 128
    await d.start_samples(d.words(healthy[: queued_at + 3], data_ready=0))
    queued = _word_of(healthy[length:queued_at])
    view = d.views[-1]
    require(view.data_valid and view.data == queued, f"{check}_setup", f"before the control edge: data_valid {view.data_valid}, data {_h(view.data)}, expected {queued:#010x}")
    control_edge = len(d.views)
    await d.edge(dm.Inputs.sample(healthy[queued_at + 3], m.n, enable=1, data_ready=1, **{control: 1}))
    view = d.views[control_edge]
    require(
        not view.data_valid and not d.words_received(control_edge) and len(d.transfers) == len(d.words_received()),
        f"{check}_edge",
        f"the {control} edge with data_ready high and a word queued: data_valid {view.data_valid}, "
        f"words received {_hex(d.words_received())}",
    )
    view = _pins(d.dut)
    require(
        not m.cond.words
        and not m.cond.reserved
        and not view.data_valid
        and view.trip_count == 0
        and not view.fault
        and m.state == "qualify"
        and m.qual_count == 0,
        f"{check}_fifo",
        f"after the {control} edge: model FIFO {m.cond.words}, reserved {m.cond.reserved}, {_flags(view)}, "
        f"model state {m.state}, qual_count {m.qual_count}",
    )
    # The control edge consumes valid sample c - 1; its own input is valid
    # sample c, the first of the new qualification, which passes on valid
    # sample c + L - 1. The fresh block is valid samples c + L .. c + L + 127.
    c = queued_at + 3
    await d.edges(d.words(healthy[c + 1 : c + length + 131], data_ready=1))
    fresh_word = _word_of(healthy[c + length - 1 : c + length + 127])
    received = d.words_received(control_edge)
    require(
        received == [fresh_word] and _transfer_edges(d.transfers, control_edge) == [d.v(c + length + 127) + 1],
        f"{check}_fresh_word",
        f"words after the control edge: {_hex(received)} on edges {_transfer_edges(d.transfers, control_edge)}, expected "
        f"{fresh_word:#010x} on edge {d.v(c + length + 127) + 1}",
    )
    require(
        _transfer_edges(d.transfers, control_edge)[0] > d.v(c + length - 1),
        f"{check}_qualification_pending",
        f"a word left before L qualification samples: edges {_transfer_edges(d.transfers, control_edge)}, "
        f"the qualification passed on edge {d.v(c + length - 1)}",
    )
    require(fresh_word != queued, f"{check}_fresh_differs", "the fresh block conditioned to the flushed word")
    require(d.views[-1].trip_count == 0 and not d.views[-1].fault, f"{check}_count", f"after the control: {_flags(d.views[-1])}")


@case
async def test_test_req_on_a_ready_edge_transfers_nothing(dut, d):
    """An accepted ``test_req`` on an edge with a word queued and
    ``data_ready`` rising: ``data_valid = 0``, zero transfers, the FIFO and
    CRC cleared, qualification pending, the count unchanged; the first word
    after it is a fresh 128-sample block."""
    await _host_restart(d, "test_req", "test_req", RANDOM_SEED + 5)


@case
async def test_enabled_clear_fault_on_a_ready_edge_transfers_nothing(dut, d):
    """An enabled ``clear_fault`` on an edge with a word queued and
    ``data_ready`` rising: ``data_valid = 0``, zero transfers, the FIFO and
    CRC cleared, qualification pending, the count unchanged; the first word
    after it is a fresh 128-sample block."""
    await _host_restart(d, "clear_fault", "enabled_clear", RANDOM_SEED + 6)


@case
async def test_each_ring_liveness_rct_trips_at_its_own_cutoff(dut, d):
    """Every ring's liveness RCT trips on exactly the ``C_LIVE[i]``-th
    consecutive equal sample of its own bit, ``C - 1`` versus ``C``, while
    the raw bit and the other rings keep toggling."""
    m = d.model
    length = m.length
    healthy = dm.uniform_samples(RANDOM_SEED + 7, (m.n + 1) * length + sum(m.c_live) + 64, m.n)
    await d.initialize()
    stream = healthy[:length]
    trips, cursor = [], length
    for ring in range(m.n):
        if ring:
            stream += healthy[len(stream) : len(stream) + length]
            cursor += length
        start = cursor + 1
        held = _opposite(stream[-1], ring + 1)
        stream += _ring_held(healthy[len(stream) : len(stream) + m.c_live[ring] + 1], ring, held)
        cursor += m.c_live[ring] + 1
        trips.append((ring, start + m.c_live[ring] - 1))
    stream += healthy[len(stream) : len(stream) + 4]
    await d.start_samples(d.words(stream, data_ready=1))
    for count, (ring, sample) in enumerate(trips, start=1):
        before = d.after(d.v(sample - 1))
        require(
            before.trip_count == count - 1 and not before.fault,
            f"ring_{ring}_c_minus_1",
            f"ring {ring} tripped before C_LIVE = {m.c_live[ring]}: {_flags(before)}",
        )
        after = d.after(d.v(sample))
        require(
            after.trip_count == count and not after.fault and after.fault_src == 0 and not after.data_valid,
            f"ring_{ring}_cutoff",
            f"ring {ring} on valid sample {sample}, C_LIVE {m.c_live[ring]}: {_flags(after)}",
        )


@case
async def test_rct_and_apt_trip_at_their_cutoffs(dut, d):
    """The raw RCT trips on the ``C_RCT``-th equal raw sample and the APT on
    the ``C_APT``-th reference match, ``C - 1`` versus ``C``; neither trips
    the other test first."""
    m = d.model
    await d.initialize()
    healthy = dm.uniform_samples(RANDOM_SEED + 8, m.c_rct + 8, m.n)
    await d.start_samples(d.words(_raw_held(healthy, 1), data_ready=1))
    before, after = d.after(d.v(m.c_rct - 1)), d.after(d.v(m.c_rct))
    require(before.trip_count == 0, "rct_c_minus_1", f"the RCT tripped before C_RCT = {m.c_rct}: {_flags(before)}")
    require(
        after.trip_count == 1 and not after.fault and after.fault_src == 0 and not after.data_valid,
        "rct_cutoff",
        f"on the C_RCT-th stuck sample: {_flags(after)}",
    )

    period = (1, 1, 1, 1, 1, 1, 1, 0)
    longest = max(len(list(run)) for _, run in itertools.groupby(period + period[:1]))
    ones, apt_sample = 0, None
    for sample, bit in enumerate(period * (m.w // len(period) + 2), start=1):
        ones += bit
        if ones == m.c_apt:
            apt_sample = sample
            break
    require(
        apt_sample is not None and apt_sample <= m.w and longest < m.c_rct,
        "apt_setup",
        f"the pattern cannot reach C_APT = {m.c_apt} inside W = {m.w} without an RCT trip: sample {apt_sample}, longest run {longest}",
    )
    healthy = dm.uniform_samples(RANDOM_SEED + 9, m.w + 8, m.n)
    await d.initialize()
    await d.start_samples(d.words(_biased(healthy[: apt_sample + 4], period), data_ready=1))
    before, after = d.after(d.v(apt_sample - 1)), d.after(d.v(apt_sample))
    require(before.trip_count == 0, "apt_c_minus_1", f"a test tripped before the C_APT-th match: {_flags(before)}")
    require(
        after.trip_count == 1 and not after.fault and after.fault_src == 0 and not after.data_valid,
        "apt_cutoff",
        f"on the C_APT-th match (valid sample {apt_sample}): {_flags(after)}",
    )


@case
async def test_test_req_acceptance_rules(dut, d):
    """``test_req`` restarts qualification only while enabled, not latched
    and not inside a trip-triggered re-run: refused, it changes nothing
    visible; during a plain start-up qualification it is accepted and
    restarts the qualification from the next valid sample."""
    m = d.model
    length, c_rct = m.length, m.c_rct
    healthy = dm.uniform_samples(RANDOM_SEED + 10, 4 * length + 512, m.n)
    t1 = length + c_rct
    # Qualify, trip on the raw RCT, pulse test_req on re-run sample 5. It is
    # refused: the recovery is exactly where it would be without the pulse.
    await d.initialize()
    base = len(d.views)
    stream = healthy[:length] + _raw_held(healthy[length : t1], _opposite(healthy[length - 1], 0)) + healthy[t1 : t1 + length + 132]
    inputs = d.words(stream, data_ready=1)
    inputs[t1 + 6] = inputs[t1 + 6].replaced(test_req=1)
    await d.start_samples(inputs)
    block = _word_of(healthy[t1 + length : t1 + length + 128])
    require(
        d.v(t1 + 5) == base + t1 + 6
        and d.words_received() == [block]
        and _transfer_edges(d.transfers) == [d.v(t1 + length + 128) + 1],
        "test_req_refused_in_rerun",
        f"a test_req inside the re-run moved the recovery: words {_hex(d.words_received())} on edges "
        f"{_transfer_edges(d.transfers)}, expected {block:#010x} on edge {d.v(t1 + length + 128) + 1}",
    )
    require(d.views[-1].trip_count == 1 and not d.views[-1].fault, "test_req_rerun_count", f"after the re-run: {_flags(d.views[-1])}")
    # Latched: a first trip, then a retrip on the RCT. The raw bit stays held,
    # so the RCT trips again every C_RCT valid samples.
    held = _opposite(healthy[length - 1], 0)
    await d.initialize()
    base = len(d.views)
    first, retrip, next_trip = t1, t1 + c_rct, t1 + 2 * c_rct
    clear_at = next_trip + 3  # a quiet edge: consumed on the edge fed with input clear_at + 1
    inputs = d.words(healthy[:length] + _raw_held(healthy[length : length + 4 * c_rct + 24], held), data_ready=1)
    inputs[retrip + 4] = inputs[retrip + 4].replaced(test_req=1)
    inputs[clear_at + 1] = inputs[clear_at + 1].replaced(clear_fault=1)
    await d.start_samples(inputs)
    require(d.v(first) == base + first + 1, "latch_setup", "the first trip landed elsewhere")
    latched = d.after(d.v(retrip))
    require(latched.fault and latched.fault_src == dm.SRC_RCT and latched.trip_count == 1, "latch_setup", f"the scenario did not latch on the RCT: {_flags(latched)}")
    after = d.after(d.v(next_trip))
    require(
        after.trip_count == 1 and after.fault and after.fault_src == dm.SRC_RCT,
        "test_req_refused_latched",
        f"after a test_req inside the latched re-run and the following trip: {_flags(after)}",
    )
    # While latched an enabled clear_fault is accepted on a quiet edge: the
    # flags clear, the count is kept, and the next trip is a first trip.
    after = d.after(d.v(clear_at))
    require(not after.fault and after.fault_src == 0 and after.trip_count == 1 and not after.data_valid, "clear_while_latched", f"after the enabled clear: {_flags(after)}")
    after = d.after(d.v(clear_at + c_rct))
    require(not after.fault and after.trip_count == 2 and not after.data_valid, "first_trip_after_clear", f"the trip after the cleared qualification restarted: {_flags(after)}")
    # A plain start-up qualification: test_req on valid sample 10 is accepted
    # and restarts the qualification from the next valid sample.
    await d.initialize()
    since = len(d.views)
    inputs = d.words(healthy[: 12 + length + 132], data_ready=1)
    inputs[11] = inputs[11].replaced(test_req=1)
    await d.start_samples(inputs)
    block = _word_of(healthy[10 + length : 10 + length + 128])
    require(
        d.words_received(since) == [block] and _transfer_edges(d.transfers, since) == [d.v(10 + length + 128) + 1],
        "test_req_accepted_in_qualification",
        f"words {_hex(d.words_received(since))} on edges {_transfer_edges(d.transfers, since)}, expected "
        f"{block:#010x} on edge {d.v(10 + length + 128) + 1}",
    )


@case
async def test_a_trip_takes_priority_over_a_coincident_clear(dut, d):
    """A ``clear_fault`` sampled on the same edge as a trip is not accepted:
    the latched flags stay and the trip does not count. One edge later the
    clear is accepted: the flags clear, the count is kept and qualification
    restarts, so the next trip is a first trip."""
    m = d.model
    length, c_rct = m.length, m.c_rct
    healthy = dm.uniform_samples(RANDOM_SEED + 11, 2 * length + 512, m.n)
    t1 = length + c_rct
    held = _opposite(healthy[length - 1], 0)
    stream = healthy[:length] + _raw_held(healthy[length : t1 + 4 * c_rct + 16], held)
    await d.initialize()
    base = len(d.views)
    inputs = d.words(stream, data_ready=1)
    coincident, quiet = t1 + 2 * c_rct, t1 + 2 * c_rct + 1
    inputs[coincident + 1] = inputs[coincident + 1].replaced(clear_fault=1)
    inputs[quiet + 1] = inputs[quiet + 1].replaced(clear_fault=1)
    await d.start_samples(inputs)
    require(d.v(t1) == base + t1 + 1, "priority_setup", "the first trip landed elsewhere")
    latched = d.after(d.v(t1 + c_rct))
    require(latched.fault and latched.fault_src == dm.SRC_RCT and latched.trip_count == 1, "priority_setup", f"the scenario did not latch: {_flags(latched)}")
    view = d.views[d.v(coincident)]
    require(not view.data_valid, "coincident_edge_valid", f"the trip edge carrying clear_fault: data_valid {view.data_valid}")
    after = d.after(d.v(coincident))
    require(after.fault and after.fault_src == dm.SRC_RCT and after.trip_count == 1, "trip_over_clear", f"a clear coincident with a trip: {_flags(after)}")
    after = d.after(d.v(quiet))
    require(not after.fault and after.fault_src == 0 and after.trip_count == 1 and not after.data_valid, "clear_after_trip", f"the clear one edge later: {_flags(after)}")
    after = d.after(d.v(quiet + c_rct))
    require(not after.fault and after.trip_count == 2 and not after.data_valid, "first_trip_after_clear", f"the trip after the cleared qualification restarted: {_flags(after)}")


def _random_inputs(model: dm.DigitalPartition, seed: int, cycles: int, skip: int = 0):
    """Seeded random stimulus: fair samples with degraded stretches (the raw
    bit held, the raw bit biased, one ring held, or both a biased raw bit
    and a held ring), a consumer that stalls at random, and short bursts of
    ``clear_fault`` / ``test_req`` pulses and disable edges between long
    quiet stretches.  Healthy stretches are mostly a little longer than the
    qualification length, so a degraded stretch usually lands as a first
    trip, and the bursts come a few qualification-plus-block lengths apart.
    ``skip`` resumes the stream after ``skip`` cycles."""
    rng = random.Random(seed)
    words = dm.uniform_samples(seed + 1, cycles + skip, model.n)
    enable, ready = 1, 1
    mode, left, ring, burst = "healthy", 0, 0, 0
    for index in range(cycles + skip):
        if not left:
            mode = rng.choice(["healthy", "healthy", "raw_held", "biased", "ring_held", "mixed"])
            # A long healthy stretch requalifies and delivers words; a short
            # one leaves the next degraded stretch inside a re-run.
            left = (rng.randrange(60, 500) if rng.random() < 0.3 else rng.randrange(model.length + 200, model.length + 600)) if mode == "healthy" else rng.randrange(40, 500)
            ring = rng.randrange(model.n)
        word = words[index]
        if mode in ("ring_held", "mixed"):
            word &= ~(1 << (ring + 1))
        if mode in ("biased", "mixed"):
            word = (word & ~1) | (0 if index % 8 == 7 else 1)
        elif mode == "raw_held":
            word |= 1
        left -= 1
        if not burst and rng.random() < 1 / (3 * (model.length + 128)):
            burst = rng.randrange(20, 80)
        in_burst = bool(burst)
        if burst:
            burst -= 1
        if rng.random() < (0.01 if in_burst else 0.00005):
            enable ^= 1
        if rng.random() < 0.012:
            ready ^= 1
        inputs = dm.Inputs.sample(
            word,
            model.n,
            enable=enable,
            clear_fault=int(in_burst and rng.random() < 0.03),
            test_req=int(in_burst and rng.random() < 0.03),
            data_ready=ready,
        )
        if index >= skip:
            yield inputs


#: Coverage the random case requires before it stops; it keeps feeding
#: chunks of stimulus up to ``RANDOM_CAP`` cycles until all are met.
RANDOM_CHUNK = 10_000
RANDOM_CAP = 50_000
COVERAGE = {"first trips": 5, "latches": 3, "recoveries": 2, "words": 8}


def _coverage(d) -> dict[str, int]:
    views, inputs = d.views, d.inputs
    counts = [view.trip_count for view in views]
    faults = [view.fault for view in views]
    return {
        "first trips": sum(b > a for a, b in zip(counts, counts[1:])),
        "latches": sum(not a and b for a, b in zip(faults, faults[1:])),
        "recoveries": sum(a and not b for a, b in zip(faults, faults[1:])),
        "words": len(d.transfers),
    }


@case
async def test_random_stimulus_matches_the_model_cycle_by_cycle(dut, d):
    """Seeded random streams and control pins: every pin and every transfer
    equals the model's on every cycle, across every state.  The stimulus
    continues in chunks until it has raised enough first trips, latches,
    recoveries and words, up to ``RANDOM_CAP`` cycles."""
    d.crossings = True
    await d.initialize()
    fed = 0
    while True:
        await d.edges(_random_inputs(d.model, RANDOM_SEED, RANDOM_CHUNK, skip=fed))
        fed += RANDOM_CHUNK
        coverage = _coverage(d)
        if all(coverage[name] >= need for name, need in COVERAGE.items()) or fed >= RANDOM_CAP:
            break
    views, inputs = d.views, d.inputs
    cocotb.log.info(
        "%d cycles: %d first trips, %d latches, %d recoveries, %d words, %d edges inside a re-run",
        len(views), coverage["first trips"], coverage["latches"], coverage["recoveries"], len(d.transfers), sum(d.reruns),
    )
    for name, need in COVERAGE.items():
        require(coverage[name] >= need, f"coverage_{name.replace(' ', '_')}", f"only {coverage[name]} {name} in {fed} cycles")
    require(sum(d.reruns) >= 300, "coverage_rerun", f"only {sum(d.reruns)} edges inside a re-run")
    require(sum(not inputs_.enable for inputs_ in inputs) >= 3, "coverage_disable", "too few disabled edges")
    require(sum(view.raw_valid and not inputs_.data_ready for view, inputs_ in zip(views, inputs)) >= 200, "coverage_stall", "too few stalled edges")
    require(
        sum(inputs_.test_req for inputs_ in inputs) >= 3 and sum(inputs_.clear_fault for inputs_ in inputs) >= 3,
        "coverage_controls",
        "too few control pulses",
    )


@case
async def test_long_random_stream_matches_the_model(dut, d):
    """A long randomized stream fed from the vector file at the simulator's
    clock rate, with the consumer stalled every eighth clock: every
    transferred word and the final registers equal the model's replay."""
    m = d.model
    words = dm.bench_stream(dm.BENCH_STREAM_SEED, m.n, m.c_rct, m.c_live)
    count = int(os.environ["TRNG_DIGITAL_COUNT"])
    require(count == len(words), "long_stream_setup", f"the vector file holds {count} samples, the stream {len(words)}")
    period = _period(dut)
    log = Path(os.environ["TRNG_DIGITAL_TRANSFERS"])
    dut.stall.value = 1
    dut.data_ready.value = 1
    dut.feed.value = 1  # the next rising edge is cycle 0 and takes the first sample
    await Timer((count + LONG_DRAIN) * period + 1, "ns")
    got = _registers(dut)
    dut.close_log.value = 1
    await FallingEdge(dut.clk)
    dut.close_log.value = 0
    dut.feed.value = 0
    dut.stall.value = 0
    received = [int(line, 16) for line in log.read_text().split()]
    model = dm.DigitalPartition(m.n, m.w, m.c_rct, m.c_apt, m.c_live, m.k)
    trailing = dm.Inputs(enable=0, ring=dm.unpack(words[-1], m.n)[1], raw=words[-1] & 1)
    expected = []
    for cycle in range(count + LONG_DRAIN):
        ready = int(cycle % 8 != 4)
        if cycle < count:
            inputs = dm.Inputs.sample(words[cycle], m.n, enable=1, data_ready=ready)
        else:
            inputs = trailing.replaced(data_ready=ready)
        view, transferred = model.cycle(inputs)
        if transferred:
            expected.append(view.data)
    require(len(received) == len(expected), "long_stream_transfers", f"{len(received)} words transferred, the model {len(expected)}")
    require(received == expected, "long_stream_words", "a transferred word differs from the model's")
    require(
        got == (model.fault, model.fault_src, model.trip_count),
        "long_stream_registers",
        f"registers (fault, fault_src, trip_count) {got}, model {(model.fault, model.fault_src, model.trip_count)}",
    )
    require(
        len(expected) >= 400 and model.trip_count == 2 and not model.fault,
        "long_stream_coverage",
        f"{len(expected)} words, trip_count {model.trip_count}, fault {model.fault}",
    )

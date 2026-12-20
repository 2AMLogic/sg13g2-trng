"""Normative cycle-level model of the TRNG's digital partition: rows ``IF``
and ``HT`` of ``spec/target-spec.md``.

Written from the specification's port table, "Diagnostic initialization",
"Conditioned-stream handshake" and "Start-up and failure policy" (and its
"Block fault acceptance trace"), sharing no structure with
``rtl/trng_digital.v``.  The RTL keeps its controller in a set of register
decisions inside one clocked block and its tests in counters; here the block
is a procedure that, for each rising ``clk`` edge, evaluates the tests on the
synchronized sample, derives what the consumer sees on that edge, and then
applies the conditioned path and the control state in a fixed order.  The
cocotb bench (``verification/digital/test_digital.py``) drives the RTL and
this model with the same stimulus and requires identical pins on every cycle.

Structure
---------

* **Synchronizer.**  The partition crossings -- the XOR-combined raw bit
  and each ring's sampled bit -- each pass through a two-flop synchronizer.
  The core and ``raw_bit`` see the last stage. The host controls are sampled
  together on each rising edge; ``raw_valid`` follows the current
  ``enable`` pin in every state.
* **Health tests.**  A raw RCT, a reference-inclusive APT on non-overlapping
  ``w``-sample windows and one RCT per ring, from :mod:`health_model`.
* **Controller** (the failure policy, SP 800-90B section 4.3 items 2 and 6):

  - qualification needs ``L = max(w, c_rct, max(c_live))`` consecutive
    trip-free valid samples with all tests active and their histories cleared
    at its start;
  - a **first trip** (one that lands while the block is not inside a
    trip-triggered re-run) gates the conditioned output on its own edge,
    flushes it, counts once and re-runs start-up from the next valid sample
    with fresh counters;
  - a trip on any of the ``L`` re-run samples, the last included, is a
    **retrip**: it latches ``fault`` and the ``fault_src`` bits of every test
    that tripped on that sample;
  - the latched path reopens only after an accepted ``clear_fault`` and a
    passing start-up test;
  - a trip takes priority over a coincident ``clear_fault`` or ``test_req``;
  - ``clear_fault`` on an edge with ``enable = 0`` initializes
    ``trip_count``, ``fault`` and ``fault_src`` to zero. An accepted clear
    with ``enable = 1`` clears the flags and preserves the count.

* **Conditioned path.**  :class:`conditioner_model.Conditioner` (row ``COND``)
  behind the block's admission rule: a sample is admitted only while
  qualified, not latched and on an edge that is not a restart.  A restart --
  a trip, an accepted ``test_req``, an accepted ``clear_fault`` or a disable
  -- makes ``data_valid`` read low on its own edge, so that edge transfers
  nothing and admits nothing, and empties the FIFO, the reservation and the
  CRC state.

Reading choices the specification leaves open, fixed here so that the RTL,
the bench and the model agree
-------------------------------------------------------------

* ``fault`` and ``fault_src`` are cleared together and set together, so
  ``fault`` is set exactly when ``fault_src`` is non-zero.
* A trip is a first trip or a retrip by *where it lands* only: a trip
  landing while ``rerun`` is set (inside the ``L`` samples of a trip-triggered
  re-run) is a retrip, whatever ``fault``; any other trip is a first trip and
  counts.  A re-run that passes clears ``rerun``, latched or not.
* ``test_req`` is accepted while enabled, not latched and not inside a
  trip-triggered re-run; accepted, it restarts qualification like a clear
  that preserves the flags.  An enabled ``clear_fault`` subsumes a coincident
  ``test_req``.
* Every trip, latched or not, restarts the test histories with fresh
  counters, so a source that keeps failing keeps showing in ``fault_src``.
"""

from __future__ import annotations

import hashlib
from collections import deque
from dataclasses import dataclass, replace

import conditioner_model as cm
import health_model as hm

#: ``fault_src`` bit of each trip source, least-significant bit first.
SRC_RCT, SRC_APT, SRC_LIVE = 0b001, 0b010, 0b100
#: The trip sources in ``fault_src`` bit order.
SOURCES = ("rct", "apt", "liveness")
#: ``trip_count`` is 16 bits and saturates here.
TRIP_COUNT_MAX = 0xFFFF
#: Flops per partition crossing.
SYNC_STAGES = 2
#: Rings, APT window and cutoffs of the committed RTL's parameter defaults.
#: Bench values, not ratified numbers: the spec's own design points
#: (``health_model.c_rct`` / ``c_apt`` at H = 0.5 and alpha = 2**-43, and
#: ``c_live`` at H_ring = 0.04).
DEFAULTS = dict(n=3, w=1024, c_rct=87, c_apt=828, c_live=(1076, 1076, 1076), k=4)


def c_live(h_ring, alpha) -> int:
    """Per-ring liveness cutoff ``1 + ceil(-log2(alpha_test) / H_ring)``."""
    return hm.c_rct(h_ring, alpha)


def qualification_length(w: int, c_rct: int, c_live) -> int:
    """``L = max(W, C_RCT, max_i C_LIVE[i])``, the start-up qualification length."""
    return max(w, c_rct, max(c_live))


def trip_sources(fault_src: int) -> tuple[str, ...]:
    """Names of the tests whose ``fault_src`` bits are set."""
    return tuple(name for bit, name in enumerate(SOURCES) if fault_src >> bit & 1)


def uniform_samples(seed: int, count: int, n: int, domain: str = "sg13g2-trng/digital") -> list[int]:
    """``count`` reproducible samples of ``n`` rings and a raw bit.

    SHA-256 counter-mode bits (the construction of
    ``health_model.uniform_bits``), packed one sample per word: bit 0 is the
    raw bit, bits 1..``n`` the ring bits ``ring_bit[0]`` upward.  A healthy
    source: every bit fair and independent.
    """
    width = n + 1
    prefix = f"{domain}|uniform|{seed}|{n}|".encode()
    stream = bytearray()
    counter = 0
    while len(stream) * 8 < count * width:
        stream += hashlib.sha256(prefix + str(counter).encode()).digest()
        counter += 1
    bits = [(octet >> index) & 1 for octet in stream for index in range(8)]
    return [
        sum(bit << index for index, bit in enumerate(bits[at : at + width]))
        for at in range(0, count * width, width)
    ]


#: Seed of the digital bench's long randomized stream (``bench_stream``).
BENCH_STREAM_SEED = 29_029


def pack_c_live(c_live) -> int:
    """Per-ring cutoffs as the packed ``C_LIVE`` parameter of ``rtl/trng_digital.v``."""
    return sum(_live_cutoff(index, cutoff) << (16 * index) for index, cutoff in enumerate(c_live))


def bench_stream(seed: int, n: int, c_rct: int, c_live) -> list[int]:
    """The long randomized stream of the digital bench, as sample words.

    A healthy stretch, the raw bit held for ``c_rct`` samples, a healthy
    stretch, ring 0 held for ``c_live[0]`` samples and a healthy stretch.
    Each held stretch is one first trip; the healthy stretches after them
    are long enough to requalify and deliver words.
    """
    plan = ((None, 40_000), ("raw", c_rct), (None, 40_000), ("ring", c_live[0]), (None, 20_000))
    words = uniform_samples(seed, sum(length for _, length in plan), n)
    stream, at = [], 0
    for kind, length in plan:
        chunk = words[at : at + length]
        at += length
        if kind == "raw":
            chunk = [word | 1 for word in chunk]
        elif kind == "ring":
            chunk = [word & ~2 for word in chunk]
        stream.extend(chunk)
    return stream


def unpack(word: int, n: int) -> tuple[int, tuple[int, ...]]:
    """A sample word as ``(raw_bit, ring_bit[0..n-1])``."""
    return word & 1, tuple(word >> index & 1 for index in range(1, n + 1))


def pack(raw: int, ring) -> int:
    """The sample word of a raw bit and the ring bits, inverse of :func:`unpack`."""
    return (raw & 1) | sum((bit & 1) << (index + 1) for index, bit in enumerate(ring))


@dataclass(frozen=True)
class Inputs:
    """The host pins and partition crossings sampled on one rising edge."""

    enable: int = 0
    clear_fault: int = 0
    test_req: int = 0
    raw: int = 0
    ring: tuple[int, ...] = ()
    data_ready: int = 0

    @classmethod
    def sample(cls, word: int, n: int, **pins) -> Inputs:
        """Inputs whose crossing is the sample ``word`` of ``n`` rings."""
        raw, ring = unpack(word, n)
        return cls(raw=raw, ring=ring, **pins)

    def replaced(self, **pins) -> Inputs:
        return replace(self, **pins)


@dataclass(frozen=True)
class Pins:
    """What the consumer sees on one rising ``clk`` edge, read before it.

    ``data`` is the head word and is meaningful only while ``data_valid``.
    A word transfers on the edge exactly when ``data_valid`` and the
    ``data_ready`` of :class:`Inputs` are both high."""

    raw_bit: int
    raw_valid: int
    data: int | None
    data_valid: bool
    fault: bool
    fault_src: int
    trip_count: int


def _positive(name: str, value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be an integer >= 1, got {value!r}")
    return value


def _live_cutoff(index: int, value) -> int:
    name = f"C_LIVE[{index}]"
    value = _positive(name, value)
    if value > 0xFFFF:
        raise ValueError(f"{name} exceeds its 16-bit field: {value}")
    return value


class DigitalPartition:
    """Cycle-level model of the digital partition.

    :meth:`cycle` applies one rising ``clk`` edge: it returns the
    :class:`Pins` of that edge (as read just before it) and whether a word
    transferred on it.  The attributes ``qualified``, ``rerun``, ``fault``,
    ``fault_src``, ``trip_count`` and ``cond`` are the state the previous
    edge left behind.
    """

    def __init__(
        self,
        n: int = DEFAULTS["n"],
        w: int = DEFAULTS["w"],
        c_rct: int = DEFAULTS["c_rct"],
        c_apt: int = DEFAULTS["c_apt"],
        c_live=None,
        k: int = DEFAULTS["k"],
        sync_stages: int = SYNC_STAGES,
    ) -> None:
        self.n = _positive("N", n)
        self.w = _positive("W", w)
        self.c_rct = _positive("C_RCT", c_rct)
        self.c_apt = _positive("C_APT", c_apt)
        if c_live is None:
            c_live = (DEFAULTS["c_live"][0],) * self.n
        self.c_live = tuple(_live_cutoff(index, c) for index, c in enumerate(c_live))
        if len(self.c_live) != self.n:
            raise ValueError(f"C_LIVE needs one cutoff per ring: {len(self.c_live)} for N={self.n}")
        if self.c_apt > self.w:
            raise ValueError("C_APT exceeds the window (the APT degeneracy floor)")
        self.sync_stages = _positive("sync_stages", sync_stages)
        # K is validated by the conditioner model.
        self.length = qualification_length(self.w, self.c_rct, self.c_live)
        self.k = k
        self._tests = None
        self.reset()

    def reset(self) -> None:
        """Power-up state: everything cleared, nothing synchronized."""
        self.rct = hm.RepetitionCountTest(self.c_rct)
        self.apt = hm.AdaptiveProportionTest(self.w, self.c_apt)
        self.live = [hm.RepetitionCountTest(cutoff) for cutoff in self.c_live]
        self.cond = cm.Conditioner(self.k)
        self.qualified = False
        self.rerun = False
        self.fault = False
        self.fault_src = 0
        self.trip_count = 0
        self.qual_count = 0
        self.enabled = False
        idle = (0, (0,) * self.n)
        self._pipe: deque = deque([idle] * self.sync_stages, maxlen=self.sync_stages)

    # -- state helpers ---------------------------------------------------

    def _clear_histories(self) -> None:
        """Clear the raw RCT, APT and per-ring RCT histories."""
        self.rct.reset()
        self.apt.reset()
        for test in self.live:
            test.reset()

    @property
    def state(self) -> str:
        """``idle`` while disabled, ``qualify`` until ``L`` trip-free samples, ``run`` after."""
        if not self.enabled:
            return "idle"
        return "run" if self.qualified else "qualify"

    # -- the edge ----------------------------------------------------------

    def cycle(self, inputs: Inputs) -> tuple[Pins, bool]:
        """Apply one rising ``clk`` edge; return its pins and whether a word
        transferred on it."""
        if len(inputs.ring) != self.n:
            raise ValueError(f"ring needs {self.n} bits, got {len(inputs.ring)}")
        # Sample bits come from the last synchronizer stage. Host controls
        # apply on the current rising edge.
        raw, ring = self._pipe[0]
        enable = inputs.enable & 1

        # 1. Every valid sample runs through every test, on the histories the
        #    previous edge left behind.
        trip = 0
        if enable:
            if self.rct.update(raw):
                trip |= SRC_RCT
            if self.apt.update(raw):
                trip |= SRC_APT
            if any(test.update(bit) for test, bit in zip(self.live, ring, strict=True)):
                trip |= SRC_LIVE

        # 2. The control events of this edge, a trip first.
        clear_fault = bool(inputs.clear_fault)
        init_clear = clear_fault and not enable
        enabled_clear = clear_fault and bool(enable) and not trip
        test_accepted = (
            bool(inputs.test_req)
            and bool(enable)
            and not self.fault
            and not self.rerun
            and not trip
        )
        restart = bool(enable) and bool(trip or enabled_clear or test_accepted)
        flush = not enable or self.fault or restart

        # 3. What the consumer sees on this edge.
        data_valid = bool(self.cond.words) and not flush
        pins = Pins(
            raw_bit=raw,
            raw_valid=enable,
            data=self.cond.words[0] if data_valid else None,
            data_valid=data_valid,
            fault=self.fault,
            fault_src=self.fault_src,
            trip_count=self.trip_count,
        )
        transferred = data_valid and bool(inputs.data_ready)
        conditioner_transfer = self.cond.edge(raw, not flush and self.qualified, inputs.data_ready, flush)
        if transferred != conditioner_transfer:
            raise AssertionError("the conditioner model disagrees with the block's view of the edge")

        # 4. The failure policy.
        if not enable:
            # Disable flushes the conditioned path and preserves the count and
            # the sticky flags; the disabled clear is the initialization.
            self.qualified = False
            self.rerun = False
            self.qual_count = 0
            self._clear_histories()
            if init_clear:
                self.trip_count = 0
                self.fault = False
                self.fault_src = 0
        elif trip:
            if self.rerun:
                self.fault = True
                self.fault_src |= trip
            else:
                self.trip_count = min(self.trip_count + 1, TRIP_COUNT_MAX)
            self.rerun = True
            self.qualified = False
            self.qual_count = 0
            self._clear_histories()
        elif enabled_clear:
            self.fault = False
            self.fault_src = 0
            self.rerun = False
            self.qualified = False
            self.qual_count = 0
            self._clear_histories()
        elif test_accepted:
            self.rerun = False
            self.qualified = False
            self.qual_count = 0
            self._clear_histories()
        else:
            # A trip-free valid sample: the tests have absorbed it above.
            if not self.qualified:
                self.qual_count += 1
                if self.qual_count == self.length:
                    self.qualified = True
                    self.rerun = False

        # 5. The partition crossings advance one stage.
        self.enabled = bool(enable)
        self._pipe.append((inputs.raw & 1, tuple(bit & 1 for bit in inputs.ring)))
        return pins, transferred


def run(model: DigitalPartition, inputs_list) -> tuple[list[Pins], list[bool]]:
    """Apply ``inputs_list`` edge by edge; return the pins and the transfers."""
    pins, transfers = [], []
    for inputs in inputs_list:
        view, transferred = model.cycle(inputs)
        pins.append(view)
        transfers.append(transferred)
    return pins, transfers

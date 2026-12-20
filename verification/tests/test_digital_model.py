#!/usr/bin/env python3
"""Hermetic unit tests for ``verification/digital_model.py``, the normative
cycle-level model of the digital partition (rows ``IF`` and ``HT`` of the
spec).

Standard library only: no simulator, no cocotb.  Each test is stated in
terms of ``spec/target-spec.md`` -- its port table, "Diagnostic
initialization", "Conditioned-stream handshake" and "Start-up and failure
policy" -- not in terms of the RTL.  A small parameter set keeps the cases
short; the design-point set is used where the spec states a number.

Timing is asserted relative to observed events.  ``views[e]`` is what the
consumer sees on edge ``e``, read before it, so ``views[e]`` is the state
edge ``e - 1`` left behind; ``edge_to(condition)`` is the first edge whose
after-state meets ``condition``. The sample bits reach the core through
two synchronizer flops, so a sample driven on edge ``x`` is consumed on
edge ``x + 2`` if enabled. Host
controls apply on the current edge. The edge that consumes valid sample
``s`` is ``valid[s - 1]``.
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

VERIFICATION_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(VERIFICATION_DIR))

import conditioner_model as cm  # noqa: E402
import digital_model as dm  # noqa: E402
import health_model as hm  # noqa: E402

ALPHA = 2.0**-43
#: The spec's design point: ``L = 1076``.
DESIGN = dict(n=3, w=1024, c_rct=87, c_apt=828, c_live=(1076, 1076, 1076), k=4)
#: A small parameter set whose cutoffs fair bits essentially never reach:
#: ``L = 64 = W = C_LIVE[0]``, and one shorter ring cutoff.
SMALL = dict(n=2, w=64, c_rct=20, c_apt=51, c_live=(64, 24), k=4)
L, C, RING = 64, 20, 1
PERIOD = (1, 1, 1, 1, 1, 1, 1, 0)
IDLE_EDGES = 6


def held(word: int, bit: int, value: int) -> int:
    """``word`` with bit ``bit`` (0 the raw bit, ``i + 1`` ring ``i``) held at ``value``."""
    return word | (1 << bit) if value else word & ~(1 << bit)


def opposite(word: int, bit: int) -> int:
    """The value opposite to bit ``bit`` of ``word``: a fresh run starts with it."""
    return 1 - (word >> bit & 1)


def biased(word: int, index: int) -> int:
    """``word`` with its raw bit replaced by ``PERIOD`` from ``index``."""
    return held(word, 0, PERIOD[index % len(PERIOD)])


def word_of(words) -> int:
    """The conditioned word of a 128-sample block."""
    return cm.crc_word([word & 1 for word in words])


def edges_of(transfers, since: int = 0) -> list[int]:
    return [edge for edge, _ in transfers if edge >= since]


class Harness:
    """Drives the model edge by edge and records what was driven and seen."""

    def __init__(self, **config) -> None:
        self.m = dm.DigitalPartition(**config)
        self.n = self.m.n
        self.views: list[dm.Pins] = []
        self.stream: list[int] = []
        self.transfers: list[tuple[int, int]] = []
        self.valid: list[int] = []

    def edge(self, word: int = 0, enable: int = 1, **pins) -> dm.Pins:
        view, transferred = self.m.cycle(dm.Inputs.sample(word, self.n, enable=enable, **pins))
        self.views.append(view)
        self.stream.append(word)
        if transferred:
            self.transfers.append((len(self.views) - 1, view.data))
        if view.raw_valid:
            self.valid.append(len(self.views) - 1)
        return view

    def run(self, words, **pins) -> list[dm.Pins]:
        return [self.edge(word, **pins) for word in words]

    def start_samples(self, words, **pins) -> None:
        """Fill the synchronizer while disabled, then consume sample 1 on
        the first enabled edge of a directed sample history."""
        for word in words[:dm.SYNC_STAGES]:
            self.edge(word, enable=0, **pins)
        self.run(words[dm.SYNC_STAGES:], **pins)

    def idle(self, count: int = 1, clear_fault: int = 0) -> None:
        for _ in range(count):
            view, _ = self.m.cycle(dm.Inputs(enable=0, clear_fault=clear_fault, ring=(0,) * self.n))
            self.views.append(view)
            self.stream.append(0)

    def initialize(self) -> None:
        """The diagnostic initialization, then idle edges for the
        synchronizer to drain; valid samples are numbered from one again."""
        self.idle(3, clear_fault=1)
        self.idle(3)
        self.valid = []

    def healthy(self, seed: int, count: int) -> list[int]:
        return dm.uniform_samples(seed, count, self.n)

    def edge_to(self, condition) -> int:
        """The first edge whose after-state, ``views[e + 1]``, meets ``condition``."""
        return next(e for e in range(len(self.views) - 1) if condition(self.views[e + 1]))

    def words(self) -> list[int]:
        return [word for _, word in self.transfers]

    def flags(self) -> tuple[int, bool, int]:
        return self.m.trip_count, self.m.fault, self.m.fault_src

    def qualified(self, seed: int, extra: int, ready: int) -> list[int]:
        """Initialize, then feed healthy samples with ``data_ready`` at
        ``ready`` until ``L + extra`` of them have been driven; return the
        stream.  ``extra = 130`` with ``ready = 0`` leaves the first word
        queued; ``extra = 131`` with ``ready = 1`` has delivered it."""
        words = self.healthy(seed, 900)
        self.initialize()
        self.start_samples(words[: L + extra], data_ready=ready)
        return words

    def trip_on_held_raw(self, seed: int, ready: int = 1) -> int:
        """Hold the raw bit for ``C_RCT`` samples from the current state and
        return the edge of the first trip, whose own input was a healthy
        sample, the re-run's first."""
        # An edge consumes the input driven two edges before it, so of the
        # two inputs driven after the run the first is re-run sample 1 and
        # the second is driven on the trip edge itself.
        words = self.healthy(seed, C + 3)
        value = opposite(self.stream[-1], 0)
        self.run([held(w, 0, value) for w in words[:C]], data_ready=ready)
        self.edge(words[C], data_ready=ready)
        trip = len(self.views)
        self.edge(words[C + 1], data_ready=ready)
        self.edge(words[C + 2], data_ready=ready)
        assert self.edge_to(lambda view: view.trip_count == 1) == trip, "the trip did not land where expected"
        return trip

    def block_after(self, trip: int) -> list[int]:
        """The inputs of the 128 samples that follow the ``L`` requalification
        samples after the trip on edge ``trip``."""
        return self.stream[trip + L - 1 : trip + L + 127]


class ParameterTests(unittest.TestCase):
    def test_the_spec_states_its_cutoffs_and_the_qualification_length(self):
        self.assertEqual((hm.c_rct(0.5, ALPHA), hm.c_apt(0.5, ALPHA, 1024), dm.c_live(0.04, ALPHA)), (87, 828, 1076))
        self.assertEqual(dm.DigitalPartition(**DESIGN).length, 1076)
        self.assertEqual(dm.qualification_length(1024, 87, (1076, 639, 87)), 1076)
        self.assertEqual(dm.qualification_length(64, 20, (64, 24)), 64)
        self.assertEqual(dm.qualification_length(8, 40, (3,)), 40)

    def test_parameters_are_validated(self):
        for bad in (
            dict(n=0), dict(n=True), dict(w=0), dict(c_rct=2.5), dict(c_apt=0), dict(c_live=()),
            dict(c_apt=1025), dict(c_live=(0, 1, 1)), dict(c_live=(65536, 1, 1)), dict(c_live=(4, 2)), dict(k=0), dict(sync_stages=0),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                dm.DigitalPartition(**{**DESIGN, **bad})
        self.assertEqual(dm.DigitalPartition(n=5).c_live, (1076,) * 5)
        self.assertEqual(dm.DigitalPartition(**{**DESIGN, "c_apt": 1024}).c_apt, 1024)

    def test_fault_sources_map_to_their_bits(self):
        self.assertEqual((dm.SRC_RCT, dm.SRC_APT, dm.SRC_LIVE), (0b001, 0b010, 0b100))
        self.assertEqual(dm.trip_sources(0b101), ("rct", "liveness"))
        self.assertEqual(dm.trip_sources(0), ())

    def test_sample_words_pack_a_raw_bit_and_the_ring_bits(self):
        words = dm.uniform_samples(5, 50, 3)
        self.assertEqual(words, dm.uniform_samples(5, 50, 3))
        self.assertNotEqual(words, dm.uniform_samples(6, 50, 3))
        for word in words:
            raw, ring = dm.unpack(word, 3)
            self.assertEqual((dm.pack(raw, ring), raw, ring[2]), (word, word & 1, word >> 3 & 1))
        self.assertEqual(dm.unpack(0xD, 3), (1, (0, 1, 1)))
        for bit in range(4):
            self.assertEqual({word >> bit & 1 for word in words}, {0, 1})

    def test_pack_c_live_is_little_endian_in_16_bit_fields(self):
        self.assertEqual(dm.pack_c_live((1076, 639, 87)), 1076 | 639 << 16 | 87 << 32)
        self.assertEqual(dm.pack_c_live((1,)), 1)
        self.assertEqual(dm.pack_c_live((65535, 1)), 0x1FFFF)
        for cutoff in (0, -1, 65536, 1.5, True):
            with self.subTest(cutoff=cutoff), self.assertRaises(ValueError):
                dm.pack_c_live((cutoff, 1))

    def test_the_bench_stream_is_reproducible_and_made_of_five_stretches(self):
        words = dm.bench_stream(dm.BENCH_STREAM_SEED, 3, 87, (1076, 639, 87))
        self.assertEqual(words, dm.bench_stream(dm.BENCH_STREAM_SEED, 3, 87, (1076, 639, 87)))
        self.assertNotEqual(words, dm.bench_stream(dm.BENCH_STREAM_SEED + 1, 3, 87, (1076, 639, 87)))
        self.assertEqual(len(words), 40_000 + 87 + 40_000 + 1076 + 20_000)
        self.assertTrue(all(word & 1 for word in words[40_000 : 40_087]))
        ring_held = words[40_087 + 40_000 : 40_087 + 40_000 + 1076]
        self.assertTrue(all(not word >> 1 & 1 for word in ring_held))
        for bit in range(4):
            self.assertEqual({word >> bit & 1 for word in words[:40_000]}, {0, 1})


class SynchronizerTests(unittest.TestCase):
    def test_the_crossings_are_two_clocks_deep_and_the_tap_is_the_last_stage(self):
        h = Harness(**SMALL)
        words = h.healthy(1, 12)
        h.initialize()
        h.run(words[:6])
        h.idle(4)
        # Raw bits reach the tap two edges later, even across disable.
        # Valid follows the host pin on the current edge.
        for k, word in enumerate(words[:6], start=1):
            view = h.views[IDLE_EDGES + k + 1]
            self.assertEqual(view.raw_bit, word & 1)
        self.assertEqual([view.raw_valid for view in h.views[IDLE_EDGES : IDLE_EDGES + 6]], [1] * 6)
        self.assertEqual([view.raw_bit for view in h.views[IDLE_EDGES : IDLE_EDGES + 2]], [0, 0])
        self.assertEqual([view.raw_valid for view in h.views[IDLE_EDGES + 6 :]], [0] * 4)

    def test_reset_clears_everything(self):
        h = Harness(**SMALL)
        h.initialize()
        h.run(h.healthy(2, 40)[:30])
        h.m.reset()
        view = h.edge(0xF, enable=0)
        self.assertEqual((view.raw_valid, view.raw_bit, view.fault, view.trip_count), (0, 0, False, 0))
        self.assertEqual(h.m.state, "idle")


class InitializationTests(unittest.TestCase):
    def test_the_disabled_clear_zeroes_the_count_and_the_flags(self):
        h = Harness(**SMALL)
        h.initialize()
        h.m.trip_count, h.m.fault, h.m.fault_src = 7, True, 0b011
        h.run([1, 2, 3])
        self.assertEqual(h.flags(), (7, True, 0b011))
        h.idle(1, clear_fault=1)
        self.assertEqual(h.flags(), (0, False, 0))
        self.assertEqual((h.views[-1].data_valid, h.views[-1].raw_valid), (False, False))

    def test_disable_alone_preserves_the_count_and_the_sticky_flags(self):
        h = Harness(**SMALL)
        h.qualified(3, 131, 1)
        h.trip_on_held_raw(4)
        h.run([held(w, 0, 1) for w in h.healthy(5, 3 * C)], data_ready=1)
        self.assertEqual(h.flags(), (1, True, dm.SRC_RCT))
        h.idle(6)
        self.assertEqual(h.flags(), (1, True, dm.SRC_RCT))
        self.assertEqual((h.m.qualified, h.m.cond.words, h.m.state), (False, [], "idle"))

    def test_clear_on_first_enabled_edge_preserves_count(self):
        h = Harness(**SMALL)
        h.initialize()
        h.m.trip_count, h.m.fault, h.m.fault_src = 7, True, 0b011
        view = h.edge(1, enable=1, clear_fault=1, data_ready=1)
        self.assertEqual((view.raw_valid, view.data_valid), (1, False))
        self.assertEqual(h.flags(), (7, False, 0))
        self.assertEqual((h.m.qualified, h.m.qual_count, h.words()), (False, 0, []))

    def test_first_disabled_edge_flushes_without_transfer(self):
        h = Harness(**SMALL)
        h.qualified(25, 131, 0)
        h.m.trip_count = 1
        self.assertEqual(len(h.m.cond.words), 1)
        view = h.edge(0, enable=0, data_ready=1)
        self.assertEqual((view.raw_valid, view.data_valid), (0, False))
        self.assertEqual((h.flags(), h.words(), h.m.cond.words), ((1, False, 0), [], []))
        self.assertEqual((h.m.qualified, h.m.qual_count, h.m.cond.reserved), (False, 0, False))


class QualificationTests(unittest.TestCase):
    def test_qualification_needs_l_trip_free_samples_and_the_next_block_starts_after_it(self):
        h = Harness(**SMALL)
        words = h.healthy(6, L + 128 + 1)
        h.initialize()
        # Count the first enabled edge even with the sample pipeline still
        # holding its disabled values.
        h.run(words, data_ready=1)
        self.assertEqual(h.m.length, L)
        enqueued = h.edge_to(lambda view: view.data_valid)
        # The word is queued on the edge that consumed the 128th sample
        # after the L qualification samples, and leaves on the next edge.
        self.assertEqual(enqueued, h.valid[L + 128 - 1])
        expected = word_of(words[L - dm.SYNC_STAGES : L + 128 - dm.SYNC_STAGES])
        self.assertEqual((h.views[enqueued + 1].data, h.words()), (expected, [expected]))
        self.assertEqual(edges_of(h.transfers), [enqueued + 1])
        self.assertEqual((h.views[h.valid[L - 1]].data_valid, h.views[h.valid[L - 1]].raw_valid), (False, 1))
        self.assertTrue(all(view.raw_valid for view in h.views[IDLE_EDGES:]))

    def test_conditioner_advances_under_python_optimization(self):
        result = subprocess.run(
            [
                sys.executable, "-O", str(Path(__file__).resolve()),
                "QualificationTests.test_qualification_needs_l_trip_free_samples_and_the_next_block_starts_after_it",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class FailurePolicyTests(unittest.TestCase):
    def test_a_first_trip_gates_its_own_edge_flushes_and_counts_once(self):
        h = Harness(**SMALL)
        words = h.qualified(7, 130, 0)
        queued = word_of(words[L : L + 128])
        view = h.edge(words[L + 130], data_ready=0)
        self.assertEqual((h.m.cond.words, view.data_valid, view.data), ([queued], True, queued))
        # The raw bit is held; the consumer stalls up to the edge that
        # consumes the C_RCT-th held sample and rises on that very edge.
        at = L + 131
        value = opposite(words[at - 1], 0)
        h.run([held(w, 0, value) for w in words[at : at + C]], data_ready=0)
        self.assertEqual(h.flags(), (0, False, 0))
        h.edge(words[at + C], data_ready=0)
        trip = len(h.views)
        view = h.edge(words[at + C + 1], data_ready=1)
        h.edge(words[at + C + 2], data_ready=1)
        self.assertEqual(h.edge_to(lambda v: v.trip_count == 1), trip)
        self.assertEqual((view.raw_valid, view.data_valid), (1, False))
        self.assertEqual((h.words(), h.flags(), h.m.cond.words), ([], (1, False, 0), []))
        self.assertEqual((h.m.qualified, h.m.rerun), (False, True))

    def test_a_retrip_within_the_l_rerun_samples_latches_with_the_source_bits(self):
        def liveness(words, at, first_sample):
            return [held(w, RING + 1, opposite(first_sample, RING + 1)) for w in words[at : at + 26]]

        def rct(words, at):
            return [held(w, 0, 1) for w in words[at : at + C + 2]]

        def apt(words, at):
            return [biased(w, index) for index, w in enumerate(words[at : at + 60])]

        for name, source, degrade in (("rct", dm.SRC_RCT, rct), ("liveness", dm.SRC_LIVE, liveness), ("apt", dm.SRC_APT, apt)):
            with self.subTest(source=name):
                h = Harness(**SMALL)
                words = h.qualified(8, 131, 1)
                at = L + 131
                # First trip on the raw RCT. Re-run sample 1 is a raw 1, so
                # the APT window's reference is a 1.
                value = opposite(words[at - 1], 0)
                h.run([held(w, 0, value) for w in words[at : at + C]], data_ready=1)
                first_sample = held(words[at + C], 0, 1)
                h.edge(first_sample, data_ready=1)
                trip = len(h.views)
                h.edge(words[at + C + 1], data_ready=1)
                # Re-run sample 3 on, the stream degrades again.
                if name == "liveness":
                    h.run(liveness(words, at + C + 2, first_sample), data_ready=1)
                else:
                    h.run(degrade(words, at + C + 2), data_ready=1)
                h.edge(words[-1], data_ready=1)
                first = h.edge_to(lambda view: view.trip_count == 1)
                self.assertEqual(first, trip)
                retrip = h.edge_to(lambda view: view.fault)
                self.assertLess(retrip - first, L)
                self.assertEqual(h.flags(), (1, True, source))
                self.assertEqual((h.m.qualified, h.m.rerun, h.m.cond.words), (False, True, []))
                self.assertEqual(h.words(), [word_of(words[L : L + 128])])

    def test_a_retrip_on_the_last_rerun_sample_latches_and_one_later_is_a_first_trip(self):
        at = L + 131
        config = dict(SMALL, c_live=(64, 24))
        # Ring 0 stopped from re-run sample 1: C_LIVE[0] = L, so the liveness
        # trip is on the last re-run sample and latches.
        h = Harness(**config)
        words = h.qualified(9, 131, 1)
        value = opposite(words[at - 1], 0)
        h.run([held(w, 0, value) for w in words[at : at + C]], data_ready=1)
        stop = opposite(words[at + C - 1], 1)
        h.edge(held(words[at + C], 1, stop), data_ready=1)
        trip = len(h.views)
        h.edge(held(words[at + C + 1], 1, stop), data_ready=1)
        h.run([held(w, 1, stop) for w in words[at + C + 2 : at + C + L + 3]], data_ready=1)
        first = h.edge_to(lambda view: view.trip_count == 1)
        self.assertEqual(first, trip)
        retrip = h.edge_to(lambda view: view.fault)
        self.assertEqual(retrip - first, L)
        self.assertEqual(h.flags(), (1, True, dm.SRC_LIVE))
        self.assertEqual((h.views[retrip].data_valid, h.views[retrip].fault, h.words()[1:]), (False, False, []))

        # Stopped from re-run sample 2: the trip lands one sample after the
        # re-run passed, so it is a first trip.
        h = Harness(**config)
        words = h.qualified(10, 131, 1)
        value = opposite(words[at - 1], 0)
        h.run([held(w, 0, value) for w in words[at : at + C]], data_ready=1)
        h.edge(words[at + C], data_ready=1)
        trip = len(h.views)
        stop = opposite(words[at + C], 1)
        h.edge(held(words[at + C + 1], 1, stop), data_ready=1)
        h.run([held(w, 1, stop) for w in words[at + C + 2 : at + C + L + 4]], data_ready=1)
        first = h.edge_to(lambda view: view.trip_count == 1)
        self.assertEqual(first, trip)
        again = h.edge_to(lambda view: view.trip_count == 2)
        self.assertEqual(again - first, L + 1)
        self.assertEqual(h.flags(), (2, False, 0))
        self.assertFalse(any(view.fault for view in h.views))

    def test_simultaneous_trips_or_their_source_bits(self):
        h = Harness(**dict(SMALL, c_live=(64, 20)))
        words = h.qualified(11, 131, 1)
        at = L + 131

        # Raw and ring 1 trip together on their twentieth equal sample.
        value = opposite(words[at - 1], 0)
        ring_value = opposite(words[at - 1], RING + 1)

        def both(w):
            return held(held(w, 0, value), RING + 1, ring_value)

        h.run([both(w) for w in words[at : at + C + 1]], data_ready=1)
        h.edge(both(words[at + C + 1]))
        self.assertEqual(h.flags(), (1, False, 0))
        h.run([both(w) for w in words[at + C + 2 : at + 3 * C + 3]], data_ready=1)
        self.assertEqual(h.flags(), (1, True, dm.SRC_RCT | dm.SRC_LIVE))

    def test_the_trip_count_saturates_and_holds(self):
        # L = 2 and C_RCT = 2: the pattern 1 1 0 1 1 0 .. trips on every
        # second 1 and passes a two-sample re-run between trips, so every
        # trip is a first trip.  The ring bit alternates throughout.
        h = Harness(n=1, w=2, c_rct=2, c_apt=2, c_live=(2,), k=4)
        h.initialize()
        h.m.trip_count = dm.TRIP_COUNT_MAX - 3
        raw = [1] + [1, 0, 1] * 8
        stream = [raw[index % len(raw)] | ((index & 1) << 1) for index in range(2 * len(raw))]
        h.start_samples(stream, data_ready=1)
        self.assertEqual(h.flags(), (dm.TRIP_COUNT_MAX, False, 0))
        self.assertEqual(max(view.trip_count for view in h.views), dm.TRIP_COUNT_MAX)


class HostControlTests(unittest.TestCase):
    def latched(self, seed: int) -> Harness:
        """Qualified, then latched by a first trip on the raw RCT and a
        retrip; the edge after the retrip has been driven."""
        h = Harness(**SMALL)
        h.qualified(seed, 131, 1)
        h.trip_on_held_raw(seed + 50)
        h.run([held(w, 0, 1) for w in h.healthy(seed + 100, 3 * C)], data_ready=1)
        self.assertEqual(h.flags(), (1, True, dm.SRC_RCT))
        return h

    def test_an_enabled_clear_clears_the_flags_keeps_the_count_and_restarts_qualification(self):
        h = self.latched(12)
        tail = h.healthy(212, 400)
        # The edge after the retrip is quiet: the next trip is 20 samples on.
        view = h.edge(tail[0], data_ready=1, clear_fault=1)
        self.assertEqual((view.data_valid, h.flags()), (False, (1, False, 0)))
        self.assertEqual((h.m.qualified, h.m.rerun, h.m.qual_count), (False, False, 0))
        # The input driven on the edge before the clear is the first
        # qualification sample: the fresh block is the 128 samples after
        # its L samples.
        h.run(tail[1 : L + 130], data_ready=1)
        self.assertEqual(h.words()[1:], [word_of(tail[L - 1 : L + 127])])
        self.assertEqual(h.flags(), (1, False, 0))

    def test_an_enabled_clear_flushes_a_queued_word_on_its_own_edge(self):
        h = Harness(**SMALL)
        h.qualified(13, 130, 0)
        self.assertEqual(len(h.m.cond.words), 1)
        view = h.edge(h.healthy(113, 1)[0], data_ready=1, clear_fault=1)
        self.assertEqual((view.data_valid, h.words(), h.m.cond.words), (False, [], []))
        self.assertEqual(h.flags(), (0, False, 0))
        self.assertFalse(h.m.qualified)

    def test_a_trip_takes_priority_over_a_coincident_clear(self):
        h = Harness(**SMALL)
        h.qualified(14, 131, 1)
        first = h.trip_on_held_raw(64)
        # Raw held from the next sample on: a trip every C valid samples
        # after the first re-run sample. The second trip is the retrip.
        stuck = [held(w, 0, 1) for w in h.healthy(114, 6 * C)]
        cursor = 0
        while len(h.views) <= first + 2 * C:
            h.edge(stuck[cursor], data_ready=1)
            cursor += 1
        retrip = h.edge_to(lambda view: view.fault)
        self.assertLess(first, retrip)
        self.assertLessEqual(retrip - first, 2 * C)
        self.assertEqual(h.flags(), (1, True, dm.SRC_RCT))
        # The re-run after the retrip starts with the retrip edge's own
        # input, so the next trip is on edge retrip + C. clear_fault
        # coincides with it and is not accepted.
        while len(h.views) < retrip + C:
            h.edge(stuck[cursor], data_ready=1)
            cursor += 1
        view = h.edge(stuck[cursor], data_ready=1, clear_fault=1)
        cursor += 1
        self.assertEqual((view.data_valid, h.flags()), (False, (1, True, dm.SRC_RCT)))
        # One edge later, on a quiet edge, the clear is accepted: the flags
        # clear, the count is kept.
        h.edge(stuck[cursor], data_ready=1, clear_fault=1)
        cursor += 1
        self.assertEqual(h.flags(), (1, False, 0))
        # The input of the accepted clear is the first re-run sample; raw is
        # still held, so the trip C samples on is a first trip, not a retrip.
        cleared = len(h.views) - 1
        h.run(stuck[cursor:], data_ready=1)
        again = h.edge_to(lambda view: view.trip_count == 2)
        after = h.views[again + 1]
        self.assertGreater(again, cleared)
        self.assertEqual((after.trip_count, after.fault, after.fault_src), (2, False, 0))

    def test_test_req_restarts_qualification_only_while_enabled_unlatched_and_outside_a_rerun(self):
        h = Harness(**SMALL)
        words = h.healthy(15, 900)
        h.initialize()
        h.edge(0, enable=0, test_req=1)
        self.assertEqual((h.m.trip_count, h.m.qualified, h.m.state), (0, False, "idle"))
        # Eight qualification samples so far; test_req on the next edge
        # restarts from that edge's input, the first sample of the new
        # qualification, so the fresh block is the 128 samples after its L.
        h.start_samples(words[:10], data_ready=1)
        self.assertEqual(h.m.qual_count, 8)
        h.edge(words[10], data_ready=1, test_req=1)
        self.assertEqual((h.m.qual_count, h.m.qualified, h.m.trip_count), (0, False, 0))
        h.run(words[11 : L + 140], data_ready=1)
        self.assertEqual(h.words(), [word_of(words[9 + L : 9 + L + 128])])
        self.assertEqual(edges_of(h.transfers), [h.edge_to(lambda view: view.data_valid) + 1])
        # Inside a trip-triggered re-run it is refused: the qualification
        # samples gathered so far are kept and the recovery is where it
        # would be without the pulse.
        first = h.trip_on_held_raw(65)
        h.run(words[500 : 503], data_ready=1)
        h.edge(words[503], data_ready=1, test_req=1)
        self.assertEqual((h.m.qual_count, h.m.rerun, h.m.trip_count), (5, True, 1))
        h.run(words[504 : 900], data_ready=1)
        self.assertEqual(edges_of(h.transfers)[1], first + L + 129)
        self.assertEqual(h.words()[1], word_of(h.block_after(first)))
        # While latched it is refused as well.
        h2 = self.latched(16)
        before = (h2.flags(), h2.m.qual_count, h2.m.rerun)
        self.assertTrue(before[2])
        h2.edge(h2.healthy(116, 1)[0], data_ready=1, test_req=1)
        self.assertEqual((h2.flags(), h2.m.qual_count, h2.m.rerun), (before[0], before[1] + 1, True))


class RecoveryTests(unittest.TestCase):
    def test_a_single_transient_trip_recovers_into_a_fresh_word(self):
        h = Harness(**SMALL)
        h.qualified(17, 131, 1)
        earlier = h.words()[0]
        first = h.trip_on_held_raw(66)
        h.run(h.healthy(117, L + 140), data_ready=1)
        self.assertEqual(h.flags(), (1, False, 0))
        self.assertEqual(edges_of(h.transfers)[1], first + L + 129)
        self.assertFalse(any(view.data_valid for view in h.views[first : first + L + 129]))
        # The fresh word is conditioned from the 128 samples that follow the
        # L requalification samples, and from nothing gathered before the trip.
        fresh = h.words()[1]
        self.assertEqual(fresh, word_of(h.block_after(first)))
        self.assertNotIn(fresh, {earlier, word_of(h.stream[first - 1 : first + 127])})

    def test_the_latched_path_reopens_only_after_a_clear_and_a_passing_start_up_test(self):
        h = Harness(**SMALL)
        h.qualified(18, 131, 1)
        h.trip_on_held_raw(67)
        h.run([held(w, 0, 1) for w in h.healthy(118, 3 * C)], data_ready=1)
        retrip = h.edge_to(lambda view: view.fault)
        self.assertEqual(h.flags(), (1, True, dm.SRC_RCT))
        # Healthy samples pass the re-run, but the latched path stays closed.
        h.run(h.healthy(119, L + 140), data_ready=1)
        self.assertEqual((len(h.words()), h.m.cond.words, h.m.qualified, h.m.fault), (1, [], True, True))
        self.assertFalse(any(view.data_valid for view in h.views[retrip:]))
        # Neither does a disable and a re-enable.
        h.idle(6)
        h.run(h.healthy(120, L + 140), data_ready=1)
        self.assertEqual((len(h.words()), h.m.fault, h.m.trip_count, h.m.qualified), (1, True, 1, True))
        # A clear, then a passing start-up test, does.
        tail = h.healthy(121, 400)
        h.edge(tail[0], data_ready=1, clear_fault=1)
        self.assertEqual(h.flags(), (1, False, 0))
        h.run(tail[1 : L + 130], data_ready=1)
        self.assertEqual(h.words()[1:], [word_of(tail[L - 1 : L + 127])])


class BackpressureTests(unittest.TestCase):
    def test_a_stalled_consumer_sees_a_stable_head_and_a_trip_flushes_both_words(self):
        h = Harness(**SMALL)
        words = h.healthy(19, 900)
        h.initialize()
        h.start_samples(words[: L + 258], data_ready=0)
        first, second = word_of(words[L : L + 128]), word_of(words[L + 128 : L + 256])
        self.assertEqual((h.m.cond.words, h.words()), ([first, second], []))
        for view in h.views[-16:]:
            self.assertTrue(view.data_valid and view.data == first)
        # The health tests keep running under backpressure.
        trip = h.trip_on_held_raw(20, ready=0)
        self.assertEqual(h.flags(), (1, False, 0))
        self.assertEqual((h.m.cond.words, h.views[-1].data_valid), ([], False))
        # With data_ready high again, the first word received is a fresh block.
        h.run(h.healthy(21, L + 140), data_ready=1)
        self.assertEqual(h.words(), [word_of(h.block_after(trip))])

    def test_two_queued_words_leave_oldest_first(self):
        h = Harness(**SMALL)
        words = h.healthy(22, 900)
        h.initialize()
        h.start_samples(words[: L + 258], data_ready=0)
        h.run(words[L + 258 : L + 261], data_ready=1)
        self.assertEqual(h.words(), [word_of(words[L : L + 128]), word_of(words[L + 128 : L + 256])])
        self.assertEqual(edges_of(h.transfers), [len(h.views) - 3, len(h.views) - 2])


class StuckSourceTests(unittest.TestCase):
    def test_a_stuck_source_trips_at_its_cutoff_from_a_fresh_start(self):
        # The spec's stuck-source first-trip bounds, in valid samples from a
        # fresh start: the RCT at C_RCT, the APT at its C_APT-th match, the
        # liveness RCT at C_LIVE.
        for name, degrade, cutoff in (
            ("rct", lambda w, index: held(w, 0, 1), 87),
            ("apt", lambda w, index: biased(w, index), 946),
            ("liveness", lambda w, index: held(w, 1, 0), 1076),
        ):
            with self.subTest(test=name):
                h = Harness(**DESIGN)
                words = h.healthy(23, 1200)
                h.initialize()
                h.start_samples([degrade(w, index) for index, w in enumerate(words)], data_ready=1)
                trip = h.edge_to(lambda view: view.trip_count == 1)
                self.assertEqual(trip, h.valid[cutoff - 1])
                after = h.views[trip + 1]
                self.assertEqual((h.views[trip].data_valid, after.trip_count, after.fault, after.fault_src), (False, 1, False, 0))


if __name__ == "__main__":
    unittest.main()

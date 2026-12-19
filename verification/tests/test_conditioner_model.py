#!/usr/bin/env python3
"""Hermetic unit tests for ``verification/conditioner_model.py``, the
normative behavioural model of the conditioner (row ``COND``), and for the
RTL surface the cocotb bench relies on.

Standard library only: no simulator, no cocotb.  Each test is stated in
terms of DR-0001 section 5 and the spec's "Conditioned-stream handshake",
not in terms of the RTL.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

VERIFICATION_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = VERIFICATION_DIR.parent
sys.path.insert(0, str(VERIFICATION_DIR))

import conditioner_model as cm  # noqa: E402

POLY = 0xEDB88320


def dr0001_serial(bits) -> int:
    """The recurrence of DR-0001 section 5, transcribed from its
    Reproduction script (``crc32_word``): what the model is graded against."""
    state = 0
    for bit in bits:
        feedback = (state & 1) ^ bit
        state = (state >> 1) ^ (POLY if feedback else 0)
    return state


def stream(model: cm.Conditioner, bits, ready: int = 1) -> list[int]:
    """Feed ``bits`` to ``model`` as back-to-back qualified samples, then one
    edge with no sample, and return the words transferred."""
    words = []
    for bit, valid in [(bit, 1) for bit in bits] + [(0, 0)]:
        word, _ = model.pins()
        if model.edge(bit, valid, ready):
            words.append(word)
    return words


def bits_of(*blocks: list[int]) -> list[int]:
    return [bit for block in blocks for bit in block]


class KnownAnswerTests(unittest.TestCase):
    def test_the_known_answer_block_returns_the_ratified_word(self):
        bits = cm.octet_bits(cm.KNOWN_ANSWER_BLOCK)
        self.assertEqual(bits[:16], [0] * 8 + [1] + [0] * 7)
        self.assertEqual(cm.crc_word(bits), 0x2275A9DD)
        self.assertEqual(
            (cm.KNOWN_ANSWER_BLOCK, cm.KNOWN_ANSWER_WORD),
            (bytes(range(16)), 0x2275A9DD),
        )

    def test_octets_are_presented_least_significant_bit_first(self):
        self.assertEqual(cm.octet_bits(b"\x01"), [1, 0, 0, 0, 0, 0, 0, 0])
        self.assertEqual(cm.octet_bits(b"\x80\x03"), [0] * 7 + [1, 1, 1] + [0] * 6)
        self.assertEqual(cm.octet_bits(b""), [])

    def test_bits_pack_into_least_significant_first_words(self):
        self.assertEqual(
            cm.pack_words(cm.octet_bits(bytes(range(16)))),
            [0x03020100, 0x07060504, 0x0B0A0908, 0x0F0E0D0C],
        )
        self.assertEqual(cm.pack_words([1] + [0] * 31 + [1] + [0] * 31), [1, 1])
        self.assertEqual(cm.pack_words([0] * 31 + [1] + [0] * 32), [0x80000000, 0])
        with self.assertRaises(ValueError):
            cm.pack_words([0] * 33)

    def test_the_model_agrees_with_the_dr0001_recurrence(self):
        blocks = cm.uniform_blocks(7, 500)
        self.assertEqual(len(blocks), 500)
        for block in blocks:
            self.assertEqual(cm.crc_word(block), dr0001_serial(block))

    def test_there_is_no_final_xor_or_bit_reversal(self):
        self.assertEqual(cm.crc_word([0] * 128), 0)
        # The last sample alone leaves the bare polynomial in the state.
        self.assertEqual(cm.crc_word([0] * 127 + [1]), POLY)
        # Oldest first: the first sample alone is shifted out 127 more times.
        self.assertNotEqual(cm.crc_word([1] + [0] * 127), POLY)
        self.assertEqual(cm.crc_word([1] + [0] * 127), dr0001_serial([1] + [0] * 127))

    def test_the_word_is_linear_in_the_block(self):
        """A zero initial state and no final XOR make the word a linear
        function of the block, so superposing two blocks superposes their words."""
        first, second = cm.uniform_blocks(11, 2)
        mixed = [a ^ b for a, b in zip(first, second, strict=True)]
        self.assertEqual(cm.crc_word(mixed), cm.crc_word(first) ^ cm.crc_word(second))

    def test_the_word_length_follows_k(self):
        block = cm.uniform_blocks(13, 1, k=8)[0]
        self.assertEqual(len(block), 256)
        self.assertEqual(cm.crc_word(block), dr0001_serial(block))

    def test_a_block_must_be_a_non_empty_multiple_of_octets_of_bits(self):
        for bad in ([], [0] * 127, [0, 1, 2] + [0] * 13, [0] * 15 + ["1"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cm.crc_word(bad)


class RandomBlockTests(unittest.TestCase):
    def test_blocks_are_reproducible_and_their_length_is_32_k(self):
        self.assertEqual(cm.uniform_blocks(23, 40), cm.uniform_blocks(23, 40))
        self.assertNotEqual(cm.uniform_blocks(23, 40), cm.uniform_blocks(24, 40))
        blocks = cm.uniform_blocks(23, 40)
        self.assertEqual({len(block) for block in blocks}, {128})
        self.assertEqual(sorted({bit for block in blocks for bit in block}), [0, 1])
        self.assertEqual(len(set(tuple(block) for block in blocks)), 40)
        self.assertEqual(len(cm.uniform_blocks(23, 5, k=8)[0]), 256)
        self.assertEqual(cm.uniform_blocks(23, 0), [])


class ConditionerTests(unittest.TestCase):
    def test_k_must_be_a_positive_integer(self):
        for bad in (0, -4, 2.5, True):
            with self.subTest(k=bad), self.assertRaises(ValueError):
                cm.Conditioner(k=bad)
        self.assertEqual(cm.Conditioner().block_bits, 128)
        self.assertEqual(cm.Conditioner(k=8).block_bits, 256)

    def test_one_word_per_block_oldest_first_with_ready_high(self):
        blocks = cm.uniform_blocks(31, 3)
        model = cm.Conditioner()
        self.assertEqual(
            stream(model, bits_of(*blocks)), [cm.crc_word(b) for b in blocks]
        )
        self.assertEqual((model.words, model.reserved), ([], False))

    def test_a_stalled_consumer_sees_one_stable_head_and_two_queued_words(self):
        blocks = cm.uniform_blocks(37, 4)
        model = cm.Conditioner()
        self.assertEqual(stream(model, bits_of(*blocks), ready=0), [])
        self.assertEqual(model.words, [cm.crc_word(b) for b in blocks[:2]])
        self.assertEqual(model.pins(), (cm.crc_word(blocks[0]), True))
        self.assertEqual(model.pins(), model.pins())

    def test_no_sample_is_taken_while_both_slots_are_queued(self):
        queued = cm.uniform_blocks(41, 2)
        stalled = cm.uniform_blocks(43, 3)
        model = cm.Conditioner()
        stream(model, bits_of(*queued), ready=0)
        stream(model, bits_of(*stalled), ready=0)
        self.assertEqual(model.words, [cm.crc_word(b) for b in queued])
        self.assertFalse(model.reserved)
        # The sample on the dequeue edge is not taken; the next one starts a block.
        late = bits_of(*cm.uniform_blocks(47, 3))
        words = stream(model, late[:1], ready=1)
        self.assertEqual(words, [cm.crc_word(b) for b in queued])
        words += stream(model, late[1:])
        self.assertNotEqual(cm.crc_word(late[0:128]), cm.crc_word(late[1:129]))
        self.assertEqual(
            words[2:], [cm.crc_word(late[1:129]), cm.crc_word(late[129:257])]
        )
        self.assertEqual(len(model.gathering or []), 127)

    def test_a_reservation_counts_as_an_occupied_slot(self):
        """A block gathering behind one queued word holds the second slot;
        once both words are queued, no further sample is taken."""
        blocks = cm.uniform_blocks(53, 4)
        model = cm.Conditioner()
        for bit in bits_of(blocks[0], blocks[1][:10]):
            model.edge(bit, 1, 0)
        self.assertTrue(model.reserved)
        self.assertEqual(model.words, [cm.crc_word(blocks[0])])
        for bit in bits_of(blocks[1][10:], blocks[2], blocks[3][:50]):
            model.edge(bit, 1, 0)
        self.assertEqual(model.words, [cm.crc_word(blocks[0]), cm.crc_word(blocks[1])])
        self.assertFalse(model.reserved)

    def test_flush_transfers_nothing_and_restarts_from_a_fresh_block(self):
        queued, fresh = cm.uniform_blocks(59, 2)
        model = cm.Conditioner()
        stream(model, queued, ready=0)
        self.assertEqual(model.pins(flush=True), (cm.crc_word(queued), False))
        self.assertFalse(model.edge(fresh[0], 1, 1, flush=True))
        self.assertEqual(
            (model.words, model.reserved, model.pins()), ([], False, (None, False))
        )
        self.assertEqual(stream(model, fresh), [cm.crc_word(fresh)])

    def test_flush_discards_a_partial_block(self):
        partial, fresh = cm.uniform_blocks(61, 1)[0][:100], cm.uniform_blocks(67, 1)[0]
        model = cm.Conditioner()
        for bit in partial:
            model.edge(bit, 1, 0)
        self.assertTrue(model.reserved)
        model.edge(0, 0, 0, flush=True)
        self.assertFalse(model.reserved)
        self.assertEqual(stream(model, fresh), [cm.crc_word(fresh)])

    def test_reset_empties_the_queue_and_the_reservation(self):
        model = cm.Conditioner()
        for bit in bits_of(
            *cm.uniform_blocks(71, 2)[:1], cm.uniform_blocks(73, 1)[0][:72]
        ):
            model.edge(bit, 1, 0)
        model.reset()
        self.assertEqual(
            (model.words, model.reserved, model.pins()), ([], False, (None, False))
        )


class RtlSurfaceTests(unittest.TestCase):
    """What the cocotb bench assumes of ``rtl/trng_conditioner.v``."""

    def setUp(self) -> None:
        self.text = (REPO_ROOT / "rtl" / "trng_conditioner.v").read_text()

    def test_rtl_exposes_the_conditioner_ports(self):
        ports = re.search(
            r"module\s+trng_conditioner[^)]*\)\s*\((.*?)\);", self.text, re.S
        )
        self.assertIsNotNone(ports)
        names = {
            line.strip().split()[-1].rstrip(",")
            for line in ports.group(1).strip().splitlines()
            if line.strip()
        }
        self.assertEqual(
            names,
            {
                "clk",
                "rst_n",
                "sample_bit",
                "sample_valid",
                "data",
                "data_valid",
                "data_ready",
                "flush",
            },
        )

    def test_rtl_default_k_is_the_ratified_4(self):
        match = re.search(r"parameter\s+integer\s+K\s*=\s*(\d+)", self.text)
        self.assertIsNotNone(
            match, "no `parameter integer K` in rtl/trng_conditioner.v"
        )
        self.assertEqual(int(match.group(1)), 4)

    def test_rtl_carries_the_dr0001_polynomial(self):
        self.assertEqual(self.text.count("32'hEDB88320"), 1)


if __name__ == "__main__":
    unittest.main()

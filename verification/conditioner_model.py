"""Normative behavioural model of the conditioner: row ``COND`` of
``spec/target-spec.md``, as DR-0001 section 5 defines it.

Written from that record and from the spec's "Conditioned-stream handshake"
paragraph, and sharing no structure with ``rtl/trng_conditioner.v``.  The
RTL shifts one raw sample at a time through a Galois LFSR register and
keeps its queue in two slot registers; here a block is folded into the
32-bit state one octet at a time through a table derived from the
polynomial (the byte-wise form of the same function), and the queue is a
plain list of words beside the list of samples of the block being gathered.
The cocotb bench (``verification/conditioner/test_conditioner.py``) drives
the RTL and this model with the same stimulus and requires identical words
and handshake timing on every cycle.

- :func:`crc_word` is the normative serial function of DR-0001 section 5:
  state ``s = 0`` at the start of every block; for each admitted raw bit
  ``b``, oldest first, ``feedback = (s & 1) ^ b`` and
  ``s = (s >> 1) ^ (0xEDB88320 if feedback else 0)``; after the last sample
  the word is ``s``, with no final XOR and no bit reversal.
- :class:`Conditioner` is the cycle-level model of the conditioned path:
  which samples a block takes, the two-word FIFO, the ``data_valid`` /
  ``data_ready`` handshake and the restart (flush) rule.
"""

from __future__ import annotations

import hashlib

#: The reflected CRC-32 polynomial of DR-0001 section 5.
POLY = 0xEDB88320
#: Bits per conditioned word.
WORD_BITS = 32
#: The known-answer block of DR-0001 section 5: octets ``00 01 ... 0F``.
KNOWN_ANSWER_BLOCK = bytes(range(16))
#: Its word, which the record's reproduction script derives.
KNOWN_ANSWER_WORD = 0x2275A9DD
#: Queued or reserved words the conditioned path can hold.
FIFO_WORDS = 2


def _reduce_octet(value: int) -> int:
    """State left after the polynomial's register is clocked eight times
    with no input, from the state ``value`` (one table entry)."""
    for _ in range(8):
        value = (value >> 1) ^ (POLY if value & 1 else 0)
    return value


_TABLE = tuple(_reduce_octet(value) for value in range(256))


def octet_bits(data: bytes) -> list[int]:
    """``data`` as the raw bits the conditioner admits: octets in order,
    each least-significant bit first."""
    return [(octet >> index) & 1 for octet in data for index in range(8)]


def pack_words(bits) -> list[int]:
    """``bits`` as 32-bit words, least-significant bit first: the layout of
    the conditioner bench's sample vector file."""
    bits = list(bits)
    if len(bits) % WORD_BITS:
        raise ValueError(f"a multiple of {WORD_BITS} bits is needed, got {len(bits)}")
    return [
        sum(bit << index for index, bit in enumerate(bits[at : at + WORD_BITS]))
        for at in range(0, len(bits), WORD_BITS)
    ]


def crc_word(bits) -> int:
    """The normative 32-bit word of one block.

    ``bits`` are the block's raw samples in acquisition order, oldest
    first: a non-empty multiple of eight bits, each 0 or 1.  The state
    starts at zero for every call, so the word is a function of exactly
    these bits.
    """
    bits = list(bits)
    if not bits or len(bits) % 8:
        raise ValueError(f"a block is a non-empty multiple of 8 bits, got {len(bits)}")
    if any(bit not in (0, 1) for bit in bits):
        raise ValueError("raw samples are 0 or 1")
    state = 0
    for at in range(0, len(bits), 8):
        octet = sum(bit << index for index, bit in enumerate(bits[at : at + 8]))
        state = (state >> 8) ^ _TABLE[(state ^ octet) & 0xFF]
    return state


def uniform_blocks(
    seed: int, count: int, k: int = 4, domain: str = "sg13g2-trng/conditioner"
) -> list[list[int]]:
    """``count`` reproducible 32 * ``k``-bit blocks from a SHA-256
    counter-mode stream.

    The generator depends only on ``(domain, seed, k)``, never on a Python
    version's ``random``, so the randomized bench vectors are the same
    everywhere (the construction of ``health_model.uniform_bits``).
    """
    octets_per_block = WORD_BITS // 8 * k
    prefix = f"{domain}|uniform|{seed}|{k}|".encode()
    stream = bytearray()
    counter = 0
    while len(stream) < count * octets_per_block:
        stream += hashlib.sha256(prefix + str(counter).encode()).digest()
        counter += 1
    return [
        octet_bits(stream[at : at + octets_per_block])
        for at in range(0, count * octets_per_block, octets_per_block)
    ]


class Conditioner:
    """Cycle-level model of the conditioned path behind row ``COND``.

    ``words`` holds the queued words, oldest first; a block is *gathering*
    while it accumulates its ``32 * k`` samples and holds a reservation on a
    FIFO slot.  A sample is admitted when a block is gathering, or when a
    slot is free *at the start of the edge*; a flush (a conditioned-path
    restart) transfers nothing, admits nothing and empties everything.

    :meth:`pins` and :meth:`edge` follow the bench's convention: the
    consumer's view of a rising edge is read before the edge from the state
    the previous edge left behind.
    """

    def __init__(self, k: int = 4) -> None:
        if isinstance(k, bool) or not isinstance(k, int) or k < 1:
            raise ValueError(f"K must be an integer >= 1, got {k!r}")
        self.k = k
        self.block_bits = WORD_BITS * k
        self.reset()

    def reset(self) -> None:
        self.words: list[int] = []
        self.gathering: list[int] | None = None

    @property
    def reserved(self) -> bool:
        """Is a slot held by a block that is still gathering its samples?"""
        return self.gathering is not None

    def pins(self, flush: bool = False) -> tuple[int | None, bool]:
        """``(data, data_valid)`` at the consumer pins on an edge whose
        ``flush`` input is the given one: the oldest queued word, valid
        unless a restart is in force; ``(None, False)`` with nothing queued."""
        if not self.words:
            return None, False
        return self.words[0], not flush

    def edge(self, sample_bit, sample_valid, data_ready, flush=False) -> bool:
        """Apply one rising ``clk`` edge and return whether a word transferred."""
        if flush:
            self.reset()
            return False
        occupied_at_start = len(self.words) + int(self.reserved)
        transferred = bool(self.words) and bool(data_ready)
        if transferred:
            self.words.pop(0)
        if sample_valid and (self.reserved or occupied_at_start < FIFO_WORDS):
            if self.gathering is None:
                self.gathering = []
            self.gathering.append(sample_bit & 1)
            if len(self.gathering) == self.block_bits:
                self.words.append(crc_word(self.gathering))
                self.gathering = None
        return transferred

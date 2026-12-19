"""cocotb + Icarus bench for ``rtl/trng_conditioner.v``.

The top is ``trng_conditioner_bench`` (``trng_conditioner_bench.v`` beside
this file): the DUT behind a 10 ns clock and a sample-vector memory, both
generated in the simulator so that the 10**4-block case does not pay for a
Python-side toggle on each of its 1.28 million edges.  The bench drives the
DUT and the normative behavioural model
(``verification/conditioner_model.py``) with the same stimulus and requires
identical words and handshake timing on every cycle:

* the DR-0001 known-answer block (octets ``00 01 ... 0F``, each
  least-significant bit first) comes out as ``0x2275A9DD`` on ``data``;
* no fewer than 10**4 randomized 128-bit blocks, read from the sample
  vector file the runner names in ``TRNG_COND_SAMPLES``: every RTL word
  equals the model's word for the same samples, so each word is a function
  of exactly its own 128 samples (state cleared at every block boundary);
* a word is unchanged by the block gathered before it;
* backpressure: with ``data_ready`` low the head word and ``data_valid``
  hold, with both slots queued no new block takes a sample, and after a
  dequeue a new block starts on the next eligible sample;
* a flush on an edge with a word queued and ``data_ready`` high transfers
  nothing, and the next valid word comes from a block started after the
  flush -- with a whole word queued or a partial block in progress;
* random ``sample_valid`` / ``data_ready`` / ``flush`` stimulus matches the
  model on every cycle.

Protocol: the inputs for rising edge ``i`` are driven on the falling edge
before it, and the consumer's view of edge ``i`` (``data_valid``, ``data``)
is read just before the edge, so a word transfers on edge ``i`` exactly
when that view has ``data_valid = 1`` and ``data_ready`` is high.
:class:`conditioner_model.Conditioner` follows the same convention.

Precondition: the DUT must be built with ``K = 4``, the ratified scope of
row ``COND``; every case fails naming the parameter otherwise.

Written for cocotb 1.9 and 2.x alike (only the API both share is used).
Run through ``python3 verification/smoke.py``, which writes the vector file
and skips with a reason when cocotb or Icarus is absent.
"""

from __future__ import annotations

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

import conditioner_model as cm  # noqa: E402

CLK_NS = 10
K = 4
#: The randomized case reads at least this many blocks (the COND row's test
#: condition asks for no fewer than 10**4).
RANDOM_BLOCKS = 10_000
RANDOM_SEED = 23
HANDSHAKE_CYCLES = 20_000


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


def _pins(dut) -> tuple[int, int | None]:
    """The consumer's view of the coming edge: ``(data_valid, data)``, with
    ``data`` only read while a word is presented."""
    valid = _resolve(dut.data_valid)
    return valid, _resolve(dut.data) if valid else None


def _words(views) -> list[int]:
    return [word for transferred, _, word in views if transferred]


def _blocks(seed: int, count: int = 4) -> list[list[int]]:
    return cm.uniform_blocks(RANDOM_SEED + seed, count, K)


def _vectors(dut) -> list[list[int]]:
    """The randomized blocks: the sample vector file's words, bit by bit."""
    path = Path(os.environ["TRNG_COND_SAMPLES"])
    words = [int(line, 16) for line in path.read_text().split()]
    capacity = _parameter(dut.SAMPLE_WORDS)
    assert len(words) <= capacity, (
        f"{path} holds {len(words)} sample words, the bench memory has {capacity}"
    )
    bits = [(word >> index) & 1 for word in words for index in range(32)]
    return [bits[at : at + 32 * K] for at in range(0, len(bits), 32 * K)]


async def _reset(dut) -> None:
    """Reset the DUT into the idle conditioned path, on the falling edge
    before its first driven rising edge."""
    built = _parameter(dut.K)
    assert built == K, f"DUT built with K={built}, the bench needs K={K}"
    dut.sample_bit.value = 0
    dut.sample_valid.value = 0
    dut.feed.value = 0
    dut.data_ready.value = 0
    dut.flush.value = 0
    dut.rst_n.value = 0
    await RisingEdge(dut.clk)
    await FallingEdge(dut.clk)
    dut.rst_n.value = 1
    assert _pins(dut) == (0, None), f"reset left {_pins(dut)} on the pins"


async def _clear(dut) -> None:
    """Reset the DUT across one rising edge while its clock keeps running."""
    dut.rst_n.value = 0
    await FallingEdge(dut.clk)
    dut.rst_n.value = 1
    assert _pins(dut) == (0, None), f"reset left {_pins(dut)} on the pins"


async def _stream(dut, bits, *, ready: int = 1) -> list[int]:
    """Drive ``bits`` as back-to-back qualified samples on ``sample_bit``,
    one per rising edge, with ``data_ready`` held at ``ready``, then one
    edge without a sample; return the words transferred."""
    dut.sample_valid.value = 1
    dut.data_ready.value = ready
    words: list[int] = []
    valid, word = _pins(dut)
    for bit in bits:
        if valid and ready:
            words.append(word)
        dut.sample_bit.value = bit
        await FallingEdge(dut.clk)
        valid, word = _pins(dut)
    dut.sample_valid.value = 0
    if valid and ready:
        words.append(word)
    await FallingEdge(dut.clk)
    dut.data_ready.value = 0
    return words


async def _edge(
    dut,
    model: cm.Conditioner,
    bit: int = 0,
    *,
    valid: int = 0,
    ready: int = 0,
    flush: int = 0,
) -> tuple[bool, int, int | None]:
    """Drive one rising edge with the given inputs, having first checked
    the consumer's view of that edge against ``model``; return that view as
    ``(transferred, data_valid, data)``."""
    dut.sample_bit.value = bit
    dut.sample_valid.value = valid
    dut.data_ready.value = ready
    dut.flush.value = flush
    await Timer(1, "ns")  # data_valid follows flush; let it settle before the edge
    want_word, want_valid = model.pins(flush)
    got_valid, got_word = _pins(dut)
    assert got_valid == want_valid, (
        f"edge with sample_valid={valid}, data_ready={ready}, flush={flush}: "
        f"data_valid {got_valid}, model {want_valid}"
    )
    if want_valid:
        assert got_word == want_word, f"data 0x{got_word:08X}, model 0x{want_word:08X}"
    transferred = bool(got_valid and ready)
    assert model.edge(bit, valid, ready, flush) == transferred, (
        f"transfer {transferred}, model disagrees"
    )
    await FallingEdge(dut.clk)
    return transferred, got_valid, got_word


async def _edges(dut, model, bits, **stimulus) -> list[tuple[bool, int, int | None]]:
    return [await _edge(dut, model, bit, **stimulus) for bit in bits]


@cocotb.test()
async def test_known_answer_block(dut):
    """The DR-0001 known-answer block reads back as 0x2275A9DD on data."""
    await _reset(dut)
    words = await _stream(dut, cm.octet_bits(cm.KNOWN_ANSWER_BLOCK))
    assert words == [cm.KNOWN_ANSWER_WORD], (
        f"known-answer block gave {[f'0x{w:08X}' for w in words]}, "
        f"expected [0x{cm.KNOWN_ANSWER_WORD:08X}]"
    )


@cocotb.test()
async def test_random_blocks_match_the_model(dut):
    """No fewer than 10**4 randomized 128-bit blocks: every RTL word is the
    model's word for its own 128 samples."""
    blocks = _vectors(dut)
    assert len(blocks) >= RANDOM_BLOCKS, (
        f"the vector file holds {len(blocks)} blocks, fewer than {RANDOM_BLOCKS}"
    )
    expected = [cm.crc_word(block) for block in blocks]
    await _reset(dut)
    dut.sample_valid.value = 1
    dut.data_ready.value = 1
    dut.feed.value = 1
    # The first rising edge takes the first sample. Block k's word is
    # presented from its 128th sample edge, half a period plus 1280k ns
    # on, until the next rising edge transfers it: one read per block, 3 ns
    # into that window and off every clock edge.
    await Timer((32 * K - 1) * CLK_NS + CLK_NS // 2 + 3, "ns")
    for index, want in enumerate(expected):
        valid, got = _pins(dut)
        assert valid == 1, f"block {index}: data_valid {valid}, expected 1"
        if got != want:
            # cocotb 1.9 reports any test exception as a JUnit failure.
            # Record the comparison separately for the negative control.
            mismatch_path = os.environ.get("TRNG_COND_MISMATCH")
            if mismatch_path:
                Path(mismatch_path).write_text(
                    json.dumps({"block": index, "actual": got, "expected": want})
                )
            raise AssertionError(
                f"block {index}: RTL word 0x{got:08X}, model 0x{want:08X}"
            )
        if index + 1 < len(expected):
            await Timer(32 * K * CLK_NS, "ns")
    dut.feed.value = 0
    dut.sample_valid.value = 0
    await FallingEdge(dut.clk)
    await FallingEdge(dut.clk)
    assert _pins(dut) == (0, None), "a word was presented beyond the vector file"


@cocotb.test()
async def test_a_word_depends_only_on_its_own_block(dut):
    """A block reads the same whichever block is gathered before it."""
    first, second, other = _blocks(1)[:3]
    await _reset(dut)
    assert await _stream(dut, first + second) == [
        cm.crc_word(first),
        cm.crc_word(second),
    ]
    await _clear(dut)
    assert await _stream(dut, other + second) == [
        cm.crc_word(other),
        cm.crc_word(second),
    ]


@cocotb.test()
async def test_backpressure_holds_the_head_word_and_valid(dut):
    """With data_ready low, data and data_valid hold until the transfer."""
    blocks = _blocks(2, 3)
    model = cm.Conditioner(K)
    await _reset(dut)
    views = [
        await _edge(dut, model, bit, valid=1, ready=0)
        for bit in [bit for block in blocks for bit in block]
    ]
    assert not _words(views), "a word left the FIFO while data_ready was low"
    head = cm.crc_word(blocks[0])
    assert views[:128] == [(False, 0, None)] * 128, (
        "data_valid rose before a word was queued"
    )
    assert {(valid, word) for _, valid, word in views[128:]} == {(1, head)}, (
        "the head word or data_valid moved while data_ready was low"
    )
    drained = [await _edge(dut, model, valid=0, ready=1) for _ in range(3)]
    assert [(t, w) for t, _, w in drained] == [
        (True, head),
        (True, cm.crc_word(blocks[1])),
        (False, None),
    ], "the two queued words did not leave oldest first"


@cocotb.test()
async def test_a_full_fifo_takes_no_sample_until_a_slot_frees(dut):
    """With both slots queued no new block takes a sample; after a dequeue,
    a new block starts on the next eligible sample."""
    queued = _blocks(3, 2)
    stalled = [bit for block in _blocks(4) for bit in block]
    model = cm.Conditioner(K)
    await _reset(dut)
    await _edges(
        dut, model, [bit for block in queued for bit in block], valid=1, ready=0
    )
    await _edges(dut, model, stalled[:300], valid=1, ready=0)
    assert model.words == [cm.crc_word(block) for block in queued], (
        "a queued word was lost"
    )
    assert not model.reserved, "a block started with both slots queued"
    # The consumer rises on an edge that carries a sample: that sample is not taken.
    views = [await _edge(dut, model, stalled[300], valid=1, ready=1)]
    views += await _edges(dut, model, stalled[301:], valid=1, ready=1)
    fresh = cm.crc_word(stalled[301:429])
    assert cm.crc_word(stalled[300:428]) != fresh
    assert _words(views) == [cm.crc_word(queued[0]), cm.crc_word(queued[1]), fresh], (
        "the block after the dequeue did not start with the next eligible sample"
    )


@cocotb.test()
async def test_flush_on_a_ready_edge_transfers_no_word(dut):
    """A flush on an edge with a word queued and data_ready high transfers
    nothing; the next valid word comes from a block started after the flush."""
    queued, fresh = _blocks(5, 2)
    model = cm.Conditioner(K)
    await _reset(dut)
    await _edges(dut, model, queued, valid=1, ready=0)
    assert _pins(dut) == (1, cm.crc_word(queued))
    # The consumer rises on the same edge as the flush; its sample is not admitted.
    transferred, valid, _ = await _edge(dut, model, 1, valid=1, ready=1, flush=1)
    assert valid == 0, "data_valid stayed high on the flush edge"
    assert not transferred, "a word transferred on the flush edge"
    assert _pins(dut) == (0, None), "the flushed word is still presented"
    assert not model.words and not model.reserved
    views = await _edges(dut, model, fresh, valid=1, ready=1)
    views.append(await _edge(dut, model, valid=0, ready=1))
    assert cm.crc_word(fresh) != cm.crc_word([1] + fresh[:127])
    assert cm.crc_word(fresh) != cm.crc_word(queued)
    assert _words(views) == [cm.crc_word(fresh)], (
        "the next word did not come from a block started after the flush"
    )


@cocotb.test()
async def test_flush_clears_a_partial_block(dut):
    """A flush in the middle of a block discards it: the next word is a full
    block started after the flush."""
    partial, fresh = _blocks(7, 2)
    model = cm.Conditioner(K)
    await _reset(dut)
    await _edges(dut, model, partial[:100], valid=1, ready=1)
    assert model.reserved and _pins(dut) == (0, None)
    transferred, valid, _ = await _edge(dut, model, 0, valid=1, ready=1, flush=1)
    assert valid == 0 and not transferred and not model.reserved
    views = await _edges(dut, model, fresh, valid=1, ready=1)
    views.append(await _edge(dut, model, valid=0, ready=1))
    assert cm.crc_word(fresh) != cm.crc_word(partial[:100] + [0] + fresh[:99])
    assert _words(views) == [cm.crc_word(fresh)], (
        "the partial block leaked into the next word"
    )


@cocotb.test()
async def test_random_handshake_matches_the_model_cycle_by_cycle(dut):
    """Random sample_valid / data_ready / flush stimulus: pins and transfers
    equal the model's on every cycle."""
    rng = random.Random(RANDOM_SEED)
    model = cm.Conditioner(K)
    await _reset(dut)
    # Samples flow on nearly every edge, with short gaps; data_ready holds
    # for long runs, so the FIFO fills and drains; flushes are rare.
    gap, ready = 0, 1
    transfers = full = flushing = 0
    for _ in range(HANDSHAKE_CYCLES):
        if gap:
            gap -= 1
        elif rng.random() < 0.01:
            gap = rng.randrange(1, 9)
        ready = int(rng.random() < 0.5) if rng.random() < 0.005 else ready
        flush = int(rng.random() < 0.002)
        occupied = len(model.words) + int(model.reserved)
        full += int(occupied == cm.FIFO_WORDS)
        flushing += int(flush and occupied > 0)
        transferred, _, _ = await _edge(
            dut, model, rng.randrange(2), valid=int(gap == 0), ready=ready, flush=flush
        )
        transfers += transferred
    cocotb.log.info(
        "%d cycles: %d words transferred, %d edges with both slots occupied, "
        "%d flushes that discarded a word or a partial block",
        HANDSHAKE_CYCLES,
        transfers,
        full,
        flushing,
    )
    assert transfers >= 50, (
        f"only {transfers} words transferred: the stimulus is too thin"
    )
    assert full >= 500, f"both slots were occupied on only {full} edges"
    assert flushing >= 5, "too few flushes landed on a non-empty conditioned path"

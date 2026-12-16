"""Reference models for the NIST SP 800-90B section 4.4 health tests.

Independent, bit-exact behavioural models of the two continuous health tests
the TRNG runs on the raw tap, written from the standard's description rather
than from ``rtl/trng_health_test.v``: the cocotb bench
(``verification/health_test/test_health_test.py``) drives the RTL and this
model with the same stream and compares the fixture's ``fault`` timing.
Both sibling canaries use this model-versus-RTL split (sky130-trng
``digital/model/health.py``, gf180-trng ``design/health_test/rct_apt.py``).

- **Repetition Count Test (RCT, section 4.4.1).**  Fails when the same raw
  sample value repeats ``cutoff`` times in a row.
- **Adaptive Proportion Test (APT, section 4.4.2).**  Splits the stream into
  non-overlapping windows of ``window`` samples; the first sample of a
  window is its reference and counts as the first match. The test trips
  on the sample that brings the match count to ``cutoff``.

Cutoffs are derived from the min-entropy the source is assumed to deliver,
``H``, and the false-positive probability ``alpha``:

    C_RCT = 1 + ceil(-log2(alpha) / H)
    C_APT = smallest reachable C with Pr(X >= C) <= alpha
    X = 1 + Binomial(window - 1, 2**-H)

The APT formula bounds the match count for an IID source with maximum
symbol probability ``2**-H``, conditional on the reference. The smoke
validates its fixture's cutoffs against these formulas.
"""

from __future__ import annotations

import hashlib
import math
import struct
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, getcontext

#: Enough precision for alpha = 2**-40 binomial tails at window = 1024.
getcontext().prec = 120

_LN2 = Decimal(2).ln()
_UINT32 = 1 << 32


def _dec(value) -> Decimal:
    """``value`` as a Decimal: a float exactly (its binary value, so a power
    of two such as ``2**-40`` stays exact), anything else through ``str``.
    A non-numeric string is a :class:`ValueError`, as the callers promise."""
    try:
        return Decimal(value) if isinstance(value, float) else Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"not a number: {value!r}") from exc


def c_rct(h, alpha) -> int:
    """RCT cutoff ``1 + ceil(-log2(alpha) / H)`` (SP 800-90B section 4.4.1)."""
    h, alpha = _dec(h), _dec(alpha)
    if h <= 0:
        raise ValueError(f"H must be > 0 bit/sample, got {h}")
    if not 0 < alpha < 1:
        raise ValueError(f"alpha must be in (0, 1), got {alpha}")
    return 1 + int((-_log2(alpha) / h).to_integral_value(rounding="ROUND_CEILING"))


def _log2(x: Decimal) -> Decimal:
    return x.ln() / _LN2


def apt_tail_probability(c: int, h, window: int) -> Decimal:
    """Upper-tail bound for the reference-inclusive APT match count."""
    if not 0 <= c <= window:
        raise ValueError(f"c must lie in [0, window={window}], got {c}")
    h = _dec(h)
    if c <= 1:
        return Decimal(1)
    return next(tail for cutoff, tail in _apt_upper_tails(h, window) if cutoff == c)


def _apt_upper_tails(h: Decimal, window: int) -> Iterator[tuple[int, Decimal]]:
    """Yield (cutoff, probability bound) for cutoffs from window down to 2."""
    if window == 1:
        return
    trials = window - 1
    p = Decimal(2) ** (-h)
    q = 1 - p
    tail = p**trials
    yield window, tail
    for matches in range(trials - 1, 0, -1):
        tail += Decimal(math.comb(trials, matches)) * p**matches * q ** (trials - matches)
        yield matches + 1, tail


def c_apt(h, alpha, window: int) -> int:
    """Smallest reachable APT cutoff with a tail bound at most ``alpha``.

    Raises :class:`ValueError` when no ``C`` in ``[1, window]`` satisfies the
    criterion (the APT degeneracy floor: the assumed ``H`` is too low for
    the chosen ``alpha`` and window) rather than returning a cutoff that
    cannot fail.
    """
    h, alpha = _dec(h), _dec(alpha)
    if h <= 0:
        raise ValueError(f"H must be > 0 bit/sample, got {h}")
    if not 0 < alpha < 1:
        raise ValueError(f"alpha must be in (0, 1), got {alpha}")
    if window < 1:
        raise ValueError("window must be >= 1")
    best: int | None = None
    # The reference always matches, so cutoff 1 cannot meet alpha < 1.
    for cutoff, tail in _apt_upper_tails(h, window):
        if tail > alpha:
            break
        best = cutoff
    if best is None:
        raise ValueError(
            f"APT degeneracy: no cutoff in [1, {window}] has tail <= alpha={alpha} at H={h}"
        )
    return best


class RepetitionCountTest:
    """SP 800-90B section 4.4.1: fail on ``cutoff`` consecutive identical samples."""

    def __init__(self, cutoff: int) -> None:
        if cutoff < 1:
            raise ValueError("cutoff must be >= 1")
        self.cutoff = cutoff
        self.reset()

    def reset(self) -> None:
        self.run = 0
        self.ref: int | None = None

    def update(self, bit: int) -> bool:
        """Absorb one raw sample; True exactly on the sample that trips."""
        bit &= 1
        if self.run and bit == self.ref:
            self.run += 1
        else:
            self.ref = bit
            self.run = 1
        return self.run == self.cutoff


class AdaptiveProportionTest:
    """SP 800-90B section 4.4.2: fail when a window's reference recurs too often."""

    def __init__(self, window: int, cutoff: int) -> None:
        if window < 1 or not 1 <= cutoff <= window:
            raise ValueError("need window >= 1 and 1 <= cutoff <= window")
        self.window = window
        self.cutoff = cutoff
        self.reset()

    def reset(self) -> None:
        self.index = 0
        self.matches = 0
        self.ref: int | None = None

    def update(self, bit: int) -> bool:
        """Return True on the cutoff-th reference match in each window."""
        bit &= 1
        if self.index == 0:
            self.ref = bit
        matches_ref = bit == self.ref
        if matches_ref:
            self.matches += 1
        trip = matches_ref and self.matches == self.cutoff
        self.index += 1
        if self.index == self.window:
            self.reset()
        return trip


@dataclass
class HealthMonitor:
    """RCT and APT on one raw tap with the smoke fixture's sticky flags.

    ``fault_rct`` / ``fault_apt`` latch on the first trip and clear only on
    :meth:`reset`. Their OR, ``fault``, is the fixture's first-trip flag.
    The TRNG block's FIFO flush, requalification and retrip latch are
    specified in ``spec/target-spec.md``. :meth:`update` returns the per-sample
    trip pulses so a bench can check a trip's exact sample.
    """

    c_rct: int
    c_apt: int
    window: int
    fault_rct: bool = False
    fault_apt: bool = False

    def __post_init__(self) -> None:
        self.rct = RepetitionCountTest(self.c_rct)
        self.apt = AdaptiveProportionTest(self.window, self.c_apt)

    @property
    def fault(self) -> bool:
        """Whether the smoke fixture has seen an RCT or APT trip since reset."""
        return self.fault_rct or self.fault_apt

    def reset(self) -> None:
        self.rct.reset()
        self.apt.reset()
        self.fault_rct = False
        self.fault_apt = False

    def update(self, bit: int) -> tuple[bool, bool]:
        """Absorb one raw sample; returns ``(rct_trip, apt_trip)``."""
        rct_trip = self.rct.update(bit)
        apt_trip = self.apt.update(bit)
        self.fault_rct = self.fault_rct or rct_trip
        self.fault_apt = self.fault_apt or apt_trip
        return rct_trip, apt_trip

    @classmethod
    def from_h(cls, h, alpha, window: int) -> "HealthMonitor":
        return cls(c_rct=c_rct(h, alpha), c_apt=c_apt(h, alpha, window), window=window)


def expected_trace(bits, monitor: HealthMonitor) -> list[tuple[bool, bool]]:
    """Sticky ``(fault_rct, fault_apt)`` after each prefix of ``bits``.

    Element ``i`` is the state after ``i`` samples, so a bench compares it
    with the flags it observes while sample ``i`` is being driven.
    """
    monitor.reset()
    out = [(monitor.fault_rct, monitor.fault_apt)]
    for bit in bits:
        monitor.update(bit)
        out.append((monitor.fault_rct, monitor.fault_apt))
    return out


def first_trip(bits, monitor: HealthMonitor) -> tuple[int | None, int | None]:
    """1-based sample index of the first RCT and first APT trip (``None``: never)."""
    monitor.reset()
    rct_at: int | None = None
    apt_at: int | None = None
    for index, bit in enumerate(bits, start=1):
        rct_trip, apt_trip = monitor.update(bit)
        if rct_trip and rct_at is None:
            rct_at = index
        if apt_trip and apt_at is None:
            apt_at = index
    return rct_at, apt_at


def uniform_bits(
    seed: int, n_bits: int, domain: str = "sg13g2-trng/health"
) -> list[int]:
    """``n_bits`` unbiased IID bits from a SHA-256 counter-mode stream.

    The generator depends only on ``(domain, seed)`` -- never on a Python
    version's ``random`` -- so the healthy fixture stream is reproducible
    everywhere (gf180-trng ``sim/harness/bits.py``'s construction).
    """
    counter = 0
    prefix = f"{domain}|uniform|{seed}|".encode()
    out: list[int] = []
    while len(out) < n_bits:
        digest = hashlib.sha256(prefix + str(counter).encode()).digest()
        out.extend(
            bit for word in struct.unpack("<8I", digest) for bit in ((word >> 31) & 1,)
        )
        counter += 1
    return out[:n_bits]


def periodic_bits(pattern, n_bits: int) -> list[int]:
    """``pattern`` repeated to ``n_bits``: a deterministic, locked source."""
    pattern = [int(b) & 1 for b in pattern]
    if not pattern:
        raise ValueError("pattern must not be empty")
    return [pattern[i % len(pattern)] for i in range(n_bits)]


def stuck_bits(value: int, n_bits: int) -> list[int]:
    """A raw tap stuck at ``value``."""
    return [value & 1] * n_bits


def longest_run(bits) -> int:
    """Length of the longest run of identical samples."""
    longest = current = 0
    previous: int | None = None
    for bit in bits:
        current = current + 1 if bit == previous else 1
        previous = bit
        longest = max(longest, current)
    return longest


def ones_fraction(bits) -> float:
    return sum(bits) / len(bits) if bits else 0.0

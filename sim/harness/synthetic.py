"""Deterministic synthetic traces for the estimator tests and self-check.

BLOCK-SPECIFIC test support, kept in the harness package because the analog
smoke's PDK-free estimator stage (harness.smoke) runs the same traces the
unit tests do.

Every trace here is generated from a closed-form model with a fixed seed, so
a test states its expected value or range independently of the estimator
under test: a white-period-jitter ring whose edge-time variance grows
linearly in the number of periods, a zero-noise ring, an injection-locked
ring whose edges sit exactly on the injection grid, a flicker-dominated ring
whose variance grows faster than linearly, and biased / stuck bitstreams.
No PDK and no simulator is involved.
"""

from __future__ import annotations

import hashlib
import math
import random
import struct

_UINT32 = 1 << 32


def ring_edges(
    n_edges: int,
    period_s: float,
    sigma_1_s: float = 0.0,
    seed: int = 1,
    flicker_s: float = 0.0,
) -> list[float]:
    """Rising-edge times of a ring with white period jitter.

    Each period is ``period_s + N(0, sigma_1_s**2)``. ``flicker_s`` adds a
    slowly varying period offset ``flicker_s * sin(2*pi*k/n_edges)`` that
    makes the edge-time variance grow faster than the number of periods.
    """
    if n_edges < 1:
        raise ValueError("n_edges must be >= 1")
    rng = random.Random(seed)
    edges = [0.0]
    for k in range(n_edges - 1):
        offset = flicker_s * math.sin(2.0 * math.pi * k / n_edges)
        edges.append(edges[-1] + period_s + offset + rng.gauss(0.0, sigma_1_s))
    return edges


def locked_edges(
    n_edges: int, injection_period_s: float, ratio: int = 8
) -> list[float]:
    """Edges of an injection-locked ring: exactly ``ratio`` injection periods
    apart, so every edge sits on the injection grid and no jitter exists."""
    if ratio < 1:
        raise ValueError("ratio must be >= 1")
    step = ratio * injection_period_s
    return [k * step for k in range(n_edges)]


def ramp_waveform(
    time_s: list[float], low_v: float, high_v: float, period_s: float
) -> list[float]:
    """A sawtooth ``low_v -> high_v`` restarting every ``period_s``."""
    return [low_v + (high_v - low_v) * ((t % period_s) / period_s) for t in time_s]


def uniform_words(domain: str, label: str, seed: int):
    """Endless uniform 32-bit words from SHA-256 counter mode, as a lazy
    generator (same construction as gf180-trng's ``sim/harness/bits.py``)."""
    counter = 0
    prefix = f"{domain}|{label}|{seed}|".encode()
    while True:
        digest = hashlib.sha256(prefix + str(counter).encode()).digest()
        for word in struct.unpack("<8I", digest):
            yield word
        counter += 1


def biased_bits(
    n_bits: int, p_one: float, seed: int = 7, domain: str = "sg13g2-trng"
) -> list[int]:
    """``n_bits`` IID bits with ``P(1) = p_one`` from a SHA-256 counter stream."""
    if not 0.0 <= p_one <= 1.0:
        raise ValueError("p_one must be in [0, 1]")
    threshold = int(p_one * _UINT32)
    stream = uniform_words(domain, "biased", seed)
    return [1 if next(stream) < threshold else 0 for _ in range(n_bits)]


def stuck_bits(n_bits: int, value: int = 1) -> list[int]:
    """A raw tap stuck at ``value``."""
    return [value & 1] * n_bits


def periodic_bits(pattern: list[int], n_bits: int) -> list[int]:
    """``pattern`` repeated to ``n_bits`` (a deterministic, locked source)."""
    if not pattern:
        raise ValueError("pattern must not be empty")
    return [pattern[i % len(pattern)] & 1 for i in range(n_bits)]

#!/usr/bin/env python3
"""Compile and run the study cores against published NIST vectors (issue #82).

    python3 run_bench.py              # RTL: both cores, both S-boxes, controls
    python3 run_bench.py --gate       # the committed netlists, with PDK cell models

Exit 0 only if every good core matches and every planted fault is caught.
Needs ``iverilog`` and ``vvp``; standard library only.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

STUDY = Path(__file__).resolve().parent
RTL = STUDY / "rtl"
BENCH = STUDY / "bench" / "tb_aes_cbcmac.v"
CORES = ("aes_cbcmac_w8", "aes_cbcmac_w32")
SBOXES = ("table", "composite")

# FIPS 197 Appendix B and C.1: with one block and a zero IV, CBC-MAC is the
# AES-128 cipher itself. (key, message blocks, tag)
FIPS197 = (
    (
        "2b7e151628aed2a6abf7158809cf4f3c",
        ["3243f6a8885a308d313198a2e0370734"],
        "3925841d02dc09fbdc118597196a0b32",
    ),
    (
        "000102030405060708090a0b0c0d0e0f",
        ["00112233445566778899aabbccddeeff"],
        "69c4e0d86a7b0430d8cdb78070b4c55a",
    ),
)

# SP 800-38A F.2.1, CBC-AES128.Encrypt. CBC there starts from IV, CBC-MAC from
# zero, so the IV is folded into the first block: CBC-MAC over
# (P1 ^ IV, P2, P3, P4) is the published last ciphertext block C4.
KEY_38A = "2b7e151628aed2a6abf7158809cf4f3c"
IV_38A = "000102030405060708090a0b0c0d0e0f"
PLAIN_38A = [
    "6bc1bee22e409f96e93d7e117393172a",
    "ae2d8a571e03ac9c9eb76fac45af8e51",
    "30c81c46a35ce411e5fbc1191a0a52ef",
    "f69f2445df4f9b17ad2b417be66c3710",
]
CIPHER_38A = [
    "7649abac8119b246cee98e9b12e9197d",
    "5086cb9b507219ee95db113a917678b2",
    "73bed6b8e3c1743b7116e69e22229516",
    "3ff1caa1681fac09120eca307586e1a7",
]
MESSAGE_38A = [f"{int(PLAIN_38A[0], 16) ^ int(IV_38A, 16):032x}", *PLAIN_38A[1:]]

# Cycles from one tag to the next with BLOCKS = 4, samples offered on every
# cycle and data_ready high: the rate figures of the study note (8 MHz x 128 /
# spacing). FSM derivation: w8 is 4 x (128 gather + 236 encrypt) + 4 out; w32 is
# input-limited at 4 x 128.
SPACING = {"aes_cbcmac_w8": 1460, "aes_cbcmac_w32": 512}

# Planted faults: (file, correct text, faulty text). The S-box entry is one the
# FIPS 197 Appendix B vector is documented to look up in round 1 (0x19 -> 0xd4);
# a corrupted entry that no vector reads would pass, and proves nothing.
FAULTS = {
    "sbox_entry": ("aes_sbox_table.v", "8'h19: sub = 8'hd4;", "8'h19: sub = 8'hd5;"),
    "round_constant": ("{core}.v", "<= 8'h01;", "<= 8'h03;"),
}


def cases(blocks: int) -> list[tuple[str, str, list[str], list[str]]]:
    """(name, key, message blocks, expected tags) for a ``blocks``-block core."""
    if blocks == 1:
        out = [(f"fips197_{i}", k, m, [t]) for i, (k, m, t) in enumerate(FIPS197)]
        out.append(("sp800_38a_block1", KEY_38A, MESSAGE_38A[:1], CIPHER_38A[:1]))
        return out
    # Twice over, so the second tag shows the chaining value was cleared.
    return [("sp800_38a_cbc4", KEY_38A, MESSAGE_38A * 2, [CIPHER_38A[3]] * 2)]


def compile_bench(out: Path, core: str, sources: list[Path], blocks: int, gate: bool) -> None:
    command = [
        "iverilog", "-g2012", "-o", str(out), f"-DCORE={core}", f"-DBLOCKS={blocks}",
        "-s", "tb_aes_cbcmac", *(["-DGATE"] if gate else []), str(BENCH), *map(str, sources),
    ]
    subprocess.run(command, check=True, capture_output=True, text=True)


def simulate(binary: Path, key: str, message: list[str], *plusargs: str) -> list[tuple[str, int]]:
    """(tag, completion cycle) for each tag the core put out."""
    vectors = binary.with_suffix(".hex")
    vectors.write_text("\n".join([key, *message]) + "\n")
    done = subprocess.run(
        ["vvp", "-n", str(binary), f"+vectors={vectors}", f"+blocks={len(message)}", *plusargs],
        check=True, capture_output=True, text=True,
    ).stdout
    return [(w[1], int(w[2])) for w in (line.split() for line in done.splitlines()) if w[:1] == ["TAG"]]


def rtl_sources(core: str, sbox: str, directory: Path = RTL) -> list[Path]:
    return [directory / n for n in (f"{core}.v", "aes_common.v", f"aes_sbox_{sbox}.v")]


def matches(work: Path, core: str, sources: list[Path], blocks: int, gate: bool = False) -> dict[str, bool]:
    binary = work / f"{core}_{blocks}.vvp"
    compile_bench(binary, core, sources, blocks, gate)
    results = {}
    for name, key, message, expected in cases(blocks):
        for mode in ([], ["+stall"], ["+flush_at=300"]):
            tags = [t for t, _ in simulate(binary, key, message, *mode)]
            results[name + "".join(mode)] = tags == expected
    if blocks == 4:
        # Three messages back to back: two intervals, both at the stated spacing.
        cycles = [c for _, c in simulate(binary, KEY_38A, MESSAGE_38A * 3)]
        spacing = [later - earlier for earlier, later in zip(cycles, cycles[1:])]
        print(f"tag spacing {core}: {spacing} cycles, expected {SPACING[core]}")
        results["tag_spacing"] = spacing == [SPACING[core]] * 2
    return results


def planted(work: Path, core: str, fault: str) -> list[Path]:
    """A copy of the table-S-box sources of ``core`` carrying one fault."""
    directory = work / f"{core}_{fault}"
    shutil.copytree(RTL, directory)
    name, good, bad = FAULTS[fault]
    path = directory / name.format(core=core)
    text = path.read_text()
    if good not in text:
        raise RuntimeError(f"fault anchor {good!r} not in {path.name}")
    path.write_text(text.replace(good, bad))
    return rtl_sources(core, "table", directory)


def cell_models() -> list[Path]:
    root = Path(os.environ.get("PDK_ROOT", Path.home() / "share" / "pdk"))
    verilog = root / "ihp-sg13g2" / "libs.ref" / "sg13g2_stdcell" / "verilog"
    return [verilog / "sg13g2_stdcell.v", verilog / "sg13g2_udp.v"]


def main() -> int:
    gate = "--gate" in sys.argv[1:]
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for core in CORES:
            if gate:
                for sbox in SBOXES:
                    netlist = STUDY / "netlists" / f"{core}_{sbox}_synth.v"
                    results = matches(work, core, [netlist, *cell_models()], 4, gate=True)
                    print(f"gate {core} sbox={sbox}: {results}")
                    failures += not all(results.values())
                continue
            for sbox in SBOXES:
                for blocks in (1, 4):
                    results = matches(work, core, rtl_sources(core, sbox), blocks)
                    print(f"good {core} sbox={sbox} blocks={blocks}: {results}")
                    failures += not all(results.values())
            for fault in FAULTS:
                results = matches(work, core, planted(work, core, fault), 1)
                # Appendix B (the one vector known to read the bad entry) must
                # fail; a bad round constant must fail every vector.
                if fault == "sbox_entry":
                    caught = not results["fips197_0"]
                else:
                    caught = not any(results.values())
                print(f"control {core} {fault}: {'caught' if caught else 'MISSED'} {results}")
                failures += not caught
    print("FAIL" if failures else "PASS")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

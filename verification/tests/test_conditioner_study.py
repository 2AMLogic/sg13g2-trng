#!/usr/bin/env python3
"""The vetted-conditioner study (``flow/conditioner-study/``, issue #82).

Cold checks that the committed reports still describe the committed sources and
netlists and that the note's area table matches them; then, where Icarus
Verilog is installed, the vector run with its negative controls.

Standard library only. Run from ``verification/``::

    python3 -m unittest discover -s tests -t tests
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from test_flow_evidence import combined_content_hash, sha256_file

REPO = Path(__file__).resolve().parents[2]
STUDY = REPO / "flow" / "conditioner-study"
NAMES = (
    "trng_conditioner",
    "aes_cbcmac_w8_composite",
    "aes_cbcmac_w8_table",
    "aes_cbcmac_w32_composite",
    "aes_cbcmac_w32_table",
)


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class StudyEvidence(unittest.TestCase):
    def test_reports_bind_sources_and_netlists(self) -> None:
        for name in NAMES:
            with self.subTest(name=name):
                request = STUDY / "requests" / f"{name}.synthesize.json"
                report = load(STUDY / "reports" / f"{name}.synthesize.json")
                timing = load(STUDY / "reports" / f"{name}.sta.json")
                netlist = STUDY / "netlists" / f"{name}_synth.v"
                sources = [(request.parent / s).resolve() for s in load(request)["sources"]]
                self.assertEqual(
                    report["provenance"]["input"]["content_hash"],
                    # One source is recorded as its own digest.
                    f"sha256:{sha256_file(sources[0])}"
                    if len(sources) == 1
                    else combined_content_hash(sources),
                )
                self.assertEqual(report["netlist_sha256"], sha256_file(netlist))
                self.assertEqual(
                    timing["provenance"]["input"]["content_hash"],
                    f"sha256:{sha256_file(netlist)}",
                )

    def test_note_matches_reported_areas(self) -> None:
        rows = [
            line.split("|")
            for line in (STUDY / "README.md").read_text(encoding="utf-8").splitlines()
            if line.startswith("| `")
        ]
        stated = [row[2].strip() for row in rows if len(row) == 9]
        reported = [
            f"{load(STUDY / 'reports' / f'{name}.synthesize.json')['area_um2']:,.0f}"
            for name in NAMES
        ]
        self.assertEqual(stated, reported)

    def test_note_matches_derived_areas(self) -> None:
        """GE and placed-area shares follow from the reported cell areas."""
        rows = [
            [cell.strip() for cell in line.split("|")[2:-1]]
            for line in (STUDY / "README.md").read_text(encoding="utf-8").splitlines()
            if line.startswith("| `") and line.endswith("% |")
        ]
        stated = [row for row in rows if len(row) == 4]
        areas = [load(STUDY / "reports" / f"{n}.synthesize.json")["area_um2"] for n in NAMES]
        self.assertEqual(
            stated,
            [
                [f"{a / 7.2576:,.0f}", *(f"{a / u / 40_000:.0%}".replace("%", " %") for u in (0.70, 0.85, 0.60))]
                for a in areas
            ],
        )

    def test_note_matches_partition_swap(self) -> None:
        """The swapped digital partitions follow from the reported cell areas."""
        rows = [
            [cell.strip() for cell in line.split("|")[2:-1]]
            for line in (STUDY / "README.md").read_text(encoding="utf-8").splitlines()
            if line.startswith(("| present,", "| with the "))
        ]
        present = load(REPO / "flow" / "synthesize-report.json")["area_um2"]
        crc, w8, w32 = (
            load(STUDY / "reports" / f"{NAMES[i]}.synthesize.json")["area_um2"]
            for i in (0, 1, 3)
        )
        self.assertEqual(
            rows,
            [
                [
                    f"{a:,.0f}",
                    f"{a / 0.70:,.0f}",
                    f"{a / 0.70 / 40_000:.0%}".replace("%", " %"),
                    f"{a / 0.70 / 20_000:.1f}",
                ]
                for a in (present, present - crc + w8, present - crc + w32)
            ],
        )

    def test_note_matches_hash_state_floors(self) -> None:
        """The unbuilt hashes' flip-flop floors, and where they sit."""
        note = " ".join((STUDY / "README.md").read_text(encoding="utf-8").split())
        flop = 48.9888  # sg13g2_dfrbpq_1
        for bits in (1600, 1024):  # Keccak-f[1600]; SHA-256 multi-block
            area = bits * flop
            self.assertIn(
                f"{area:,.0f} µm², {area / 40_000:.0%}".replace("%", " %"), note
            )
        w8, w32 = (
            load(STUDY / "reports" / f"{NAMES[i]}.synthesize.json")["area_um2"]
            for i in (1, 3)
        )
        self.assertTrue(w8 < 1024 * flop < w32 < 1600 * flop)

    def test_note_names_routed_die(self) -> None:
        """The partition table is read beside the die actually routed."""
        route = load(REPO / "flow" / "par" / "par.json")
        note = " ".join((STUDY / "README.md").read_text(encoding="utf-8").split())
        die, core = route["die_area_um2"], route["core_area_um2"]
        self.assertIn(f"{die:,.0f} µm² die, {die / 40_000:.0%}".replace("%", " %"), note)
        self.assertIn(
            f"{core:,.0f} µm² core at {route['utilization_pct']:.1f} % utilization", note
        )

    def test_generated_sboxes_are_current(self) -> None:
        subprocess.run([sys.executable, str(STUDY / "gen_sbox.py"), "--check"], check=True)


@unittest.skipUnless(shutil.which("iverilog") and shutil.which("vvp"), "needs Icarus Verilog")
class StudyVectors(unittest.TestCase):
    def test_vectors_and_planted_faults(self) -> None:
        done = subprocess.run(
            [sys.executable, str(STUDY / "run_bench.py")], capture_output=True, text=True
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()

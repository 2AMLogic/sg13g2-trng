#!/usr/bin/env python3
"""Cold-start freshness tests for the committed netlist-to-RTL proof.

``flow/equiv-report.json`` and ``flow/equiv-record.json`` are evidence only
while they describe the committed RTL, netlist and request.  These tests need
no ``klt``, Yosys or PDK.  They read the report's absolute paths nowhere, so
they hold on any checkout.

Standard library only. Run from ``verification/``::

    python3 -m unittest discover -s tests -t tests
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from _evidence_helpers import _expect, _mutate_json, _read_json, combined_content_hash, sha256_file

VERIFICATION_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = VERIFICATION_DIR.parent
sys.path.insert(0, str(VERIFICATION_DIR))

import equivalence  # noqa: E402

REQUEST = "flow/equiv-request.json"
REPORT = "flow/equiv-report.json"
RECORD = "flow/equiv-record.json"
NETLIST = "flow/trng_digital_synth.v"
SYNTH_REPORT = "flow/synthesize-report.json"
TOOLCHAIN = "layout/toolchain.json"
RTL = ("rtl/trng_digital.v", "rtl/trng_conditioner.v", "rtl/trng_health_test.v")
#: The inputs the proof is bound to; a one-byte change to any must be seen.
BOUND = (*RTL, NETLIST, REQUEST)
CONTROLS = ("gate_nor2_to_nand2", "fault_latch_set_input_stuck_at_1")


def check(root: Path) -> list[str]:
    """Ways the committed proof does not describe the tree at ``root``."""
    problems: list[str] = []
    documents = [_read_json(root, rel, problems) for rel in (REQUEST, REPORT, RECORD, SYNTH_REPORT, TOOLCHAIN)]
    if problems:
        return problems
    request, report, record, synth, toolchain = documents

    for rel in (*BOUND, REPORT):
        _expect(problems, RECORD, f"inputs[{rel}]", record["inputs"].get(rel), sha256_file(root / rel))

    _expect(problems, REQUEST, "gold.sources", request["gold"]["sources"], [f"../{rel}" for rel in RTL])
    _expect(problems, REQUEST, "gate.sources", request["gate"]["sources"], [Path(NETLIST).name])
    for side in ("gold", "gate"):
        _expect(problems, REQUEST, f"{side}.top", request[side]["top"], "trng_digital")
        for override in ("parameters", "defines"):
            _expect(problems, REPORT, f"{side}.{override}", report[side][override], {})

    _expect(problems, REQUEST, "engine", request["engine"], "yosys-sequential")
    _expect(problems, REPORT, "engine", report["engine"], request["engine"])
    _expect(problems, REPORT, "induction_depth", report["induction_depth"], request["induction_depth"])
    _expect(problems, REPORT, "status", report["status"], "equivalent")
    _expect(problems, RECORD, "verdict", record["verdict"], report["status"])
    provenance = report["provenance"]
    _expect(problems, REPORT, "klt_git_commit", provenance["klt_git_commit"], toolchain["klt_last_verified_commit"])
    _expect(
        problems, REPORT, "input.content_hash", provenance["input"]["content_hash"],
        combined_content_hash(root / rel for rel in (*RTL, NETLIST)),
    )
    liberty = synth["provenance"]["deck"]["content_hash"]
    _expect(problems, REPORT, "input.aux_content_hash (synthesis Liberty)", provenance["input"]["aux_content_hash"], liberty)

    found = record["coverage"]
    netlist = (root / NETLIST).read_text(encoding="utf-8")
    outputs, registers = equivalence.required_bits(netlist)
    compared = set(found["compared_bits"])
    for label, wanted in (("output", outputs), ("register", registers)):
        _expect(problems, RECORD, f"coverage.{label}_bits", found[f"{label}_bits"], len(wanted))
        _expect(problems, RECORD, f"{label} bits not compared", sorted(set(wanted) - compared), [])
    if not equivalence.coverage_complete(found):
        problems.append(f"{RECORD}: coverage is not complete")

    controls = {entry["name"]: entry for entry in record["negative_controls"]}
    _expect(problems, RECORD, "negative control names", sorted(controls), sorted(CONTROLS))
    for name, entry in controls.items():
        if not equivalence.control_caught(entry):
            problems.append(f"{RECORD}: control {name} was not caught (status {entry['status']!r})")
        anchor, replacement, _ = equivalence.CONTROLS[name]
        if netlist.count(anchor) != 1:
            problems.append(f"{NETLIST}: control {name} anchor does not occur exactly once")
            continue
        with tempfile.TemporaryDirectory() as scratch:
            planted = Path(scratch) / "planted.v"
            planted.write_text(netlist.replace(anchor, replacement), encoding="utf-8")
            _expect(problems, RECORD, f"{name}.planted_netlist_sha256", entry["planted_netlist_sha256"], sha256_file(planted))
    latch = controls.get("fault_latch_set_input_stuck_at_1", {})
    if "fault" not in latch.get("unproven_bits", []):
        problems.append(f"{RECORD}: the stuck fault latch control does not leave fault unproven")
    return problems


class EquivalenceEvidenceTest(unittest.TestCase):
    def mutated(self) -> Path:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for rel in (*BOUND, REPORT, RECORD, SYNTH_REPORT, TOOLCHAIN):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO_ROOT / rel, root / rel)
        return root

    def test_committed_proof_describes_the_tree(self):
        self.assertEqual(check(REPO_ROOT), [])

    def test_unmodified_copy_is_clean(self):
        self.assertEqual(check(self.mutated()), [])

    def test_one_byte_change_to_a_bound_input_is_seen(self):
        for rel in BOUND:
            with self.subTest(rel=rel):
                root = self.mutated()
                with (root / rel).open("ab") as handle:
                    handle.write(b"\n")
                self.assertTrue(any(f"inputs[{rel}]" in problem for problem in check(root)), check(root))

    def test_missing_report_is_refused(self):
        root = self.mutated()
        (root / REPORT).unlink()
        self.assertTrue(check(root))

    def test_uncompared_register_is_refused(self):
        root = self.mutated()
        _mutate_json(root, RECORD, lambda d: d["coverage"]["compared_bits"].remove("fault"))
        self.assertTrue(any("register bits not compared" in problem for problem in check(root)))

    def test_control_reported_equivalent_is_refused(self):
        root = self.mutated()
        _mutate_json(root, RECORD, lambda d: d["negative_controls"][0].update(status="equivalent", exit=0))
        self.assertTrue(any("was not caught (status 'equivalent')" in problem for problem in check(root)))

    def test_control_that_only_timed_out_is_refused(self):
        root = self.mutated()
        _mutate_json(root, RECORD, lambda d: d["negative_controls"][0].update(diagnostics=["process_timeout"]))
        self.assertTrue(any("was not caught" in problem for problem in check(root)))

    def test_unproven_bits_are_read_from_log_lines(self):
        log = (
            "  Unproven $equiv $auto$x:1: \\fault_gold \\fault_gate\n"
            "  Unproven $equiv $auto$x:2: \\data_gold [5] \\data_gate [5]\n"
        )
        self.assertEqual(equivalence.unproven_bits(log), ["data[5]", "fault"])

    def test_compared_bits_are_read_from_a_log_line(self):
        log = (
            "  Trying to prove $equiv for \\live_ref[0]:ezsat\n"
            "  Trying to prove $equiv for \\data [3]:ezsat\n"
            "  Of those cells 2 are proven and 0 are unproven.\n"
        )
        netlist = (
            "module trng_digital(data);\n  output [3:3] data;\n  sg13g2_dfrbpq_1 _1_ (\n"
            "    .Q(\\live_ref[0] )\n  );\nendmodule\n"
        )
        found = equivalence.coverage(log, netlist)
        self.assertEqual(found["compared_bits"], ["data[3]", "live_ref[0]"])
        self.assertTrue(equivalence.coverage_complete(found))


if __name__ == "__main__":
    unittest.main()

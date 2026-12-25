#!/usr/bin/env python3
"""Prove ``flow/trng_digital_synth.v`` equivalent to the RTL with ``klt equiv``.

``flow/equiv-request.json`` compares ``trng_digital`` (the RTL at its in-file
defaults) with the committed mapped netlist on the ``yosys-sequential`` engine,
reading the netlist's cells from the Liberty of the synthesis record.  This
runner takes ``klt`` from the pin in ``layout/toolchain.json`` and:

* refuses a netlist that is not the one ``flow/synthesize-report.json`` records;
* runs the request and reads, from the stage 1 Yosys log, the name of every
  ``$equiv`` bit -- the report itself lists none, and the log is git-ignored;
* requires, for an ``equivalent`` verdict, that those bits include every output
  bit of the netlist and the Q net of every flip-flop in it;
* runs two negative controls on planted copies of the netlist, neither of which
  may be reported ``equivalent``.

``--write-record`` then writes ``flow/equiv-report.json`` (``klt``'s envelope,
as returned) and ``flow/equiv-record.json`` (per-file input hashes, tool
versions, coverage and controls).  It writes whatever the verdict was, so an
``inconclusive`` or ``counterexample`` result is recorded as such, but writes
nothing when a check of the run itself fails.  Exit 0 only when the verdict is
``equivalent`` and every check passed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import functional_verification as fv  # noqa: E402
import gate_level  # noqa: E402
import smoke  # noqa: E402

REQUEST = "flow/equiv-request.json"
REPORT = "flow/equiv-report.json"
RECORD = "flow/equiv-record.json"
NETLIST = gate_level.NETLIST
RTL_SOURCES = ("rtl/trng_digital.v", "rtl/trng_conditioner.v", "rtl/trng_health_test.v")
TOP = "trng_digital"
#: The netlist's name for the conditioner instance, which prefixes its signals.
SUBMODULE_INSTANCE = "u_conditioner"
SCHEMA = "sg13g2-trng.equivalence-record/1"

#: Planted netlist faults, each a single-site edit (anchor, replacement,
#: description).  Neither copy may be reported ``equivalent``.
CONTROLS: dict[str, tuple[str, str, str]] = {
    "gate_nor2_to_nand2": (
        "  sg13g2_nor2_1 _322_ (\n    .A(_107_),\n    .B(_109_),\n",
        "  sg13g2_nand2_1 _322_ (\n    .A(_107_),\n    .B(_109_),\n",
        "one gate changed: sg13g2_nor2_1 _322_ becomes sg13g2_nand2_1",
    ),
    "fault_latch_set_input_stuck_at_1": (
        *gate_level.NETLIST_PLANTED_FAULTS["fault_latch_set_input_stuck_at_1"][:2],
        "the set input of the fault latch (sg13g2_o21ai_1 _736_, pin B1) is tied to 1",
    ),
}
#: ``klt equiv`` exit status for each verdict; exit 1 is a failure to run.
EXIT_OF = {"equivalent": 0, "counterexample": 3, "inconclusive": 4}

PROVE_LINE = re.compile(r"Trying to prove \$equiv for \\(\S+?)(?: \[(\d+)\])?:")
STATUS_LINE = re.compile(r"Of those cells (\d+) are proven and (\d+) are unproven\.")
UNPROVEN_LINE = re.compile(r"^\s*Unproven \$equiv \S+?: (.*)$", re.M)
UNPROVEN_BIT = re.compile(r"^\\(\S+?)_gold(?: \[(\d+)\])? ")
#: A netlist net: an escaped identifier (which may itself end in ``[i]``) or a
#: plain one, then an optional bit select.
NET = re.compile(r"(?:\\(\S+)|([A-Za-z_$][\w$]*))\s*(?:\[(\d+)\])?")
OUTPUT = re.compile(r"^\s*output\s+(?:\[(\d+):(\d+)\]\s+)?(\w+)\s*;", re.M)
Q_PIN = re.compile(r"\.Q\(([^)]*)\)")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _bit(name: str, index: object) -> str:
    return name if index is None else f"{name}[{index}]"


def required_bits(netlist_text: str) -> tuple[list[str], list[str]]:
    """The top's output bits and the Q net of every flip-flop in the netlist,
    named as the stage 1 log names them."""
    outputs: list[str] = []
    registers: list[str] = []
    for module in re.split(r"^module[ \t]+", netlist_text, flags=re.M)[1:]:
        is_top = module.split("(")[0].strip() == TOP
        prefix = "" if is_top else f"{SUBMODULE_INSTANCE}."
        if is_top:
            for high, low, name in OUTPUT.findall(module):
                if high:
                    outputs += [f"{name}[{i}]" for i in range(int(low), int(high) + 1)]
                else:
                    outputs.append(name)
        for net in Q_PIN.findall(module):
            match = NET.fullmatch(net.strip())
            if match is None:
                raise ValueError(f"cannot read flip-flop output net {net!r}")
            registers.append(prefix + _bit(match[1] or match[2], match[3]))
    return sorted(outputs), sorted(registers)


def unproven_bits(log: str) -> list[str]:
    """The bits the stage 1 log lists as unproven."""
    bits = set()
    for line in UNPROVEN_LINE.findall(log):
        match = UNPROVEN_BIT.match(line.strip())
        bits.add(_bit(match[1], match[2]) if match else line.strip())
    return sorted(bits)


def control_caught(entry: dict) -> bool:
    """The engine ran to a verdict short of ``equivalent`` because something
    differed: a timeout or a run that failed is not a detection."""
    status = entry["status"]
    if status not in ("counterexample", "inconclusive") or entry["exit"] != EXIT_OF[status]:
        return False
    if any(code.endswith("_timeout") for code in entry["diagnostics"]):
        return False
    return status == "counterexample" or bool(entry["unproven_bits"])


def coverage(log: str, netlist_text: str) -> dict:
    """What the stage 1 log shows was compared, against what had to be."""
    bits = sorted({_bit(name, index or None) for name, index in PROVE_LINE.findall(log)})
    tallies = STATUS_LINE.findall(log)
    proven, unproven = (int(n) for n in tallies[-1]) if tallies else (None, None)
    outputs, registers = required_bits(netlist_text)
    return {
        "equiv_cells_proven": proven,
        "equiv_cells_unproven": unproven,
        "output_bits": len(outputs),
        "register_bits": len(registers),
        "outputs_not_compared": sorted(set(outputs) - set(bits)),
        "registers_not_compared": sorted(set(registers) - set(bits)),
        "unproven": sorted(line.strip() for line in UNPROVEN_LINE.findall(log)),
        "compared_bits": bits,
    }


def coverage_complete(found: dict) -> bool:
    """Every output and register bit is among the compared bits, the log names
    as many bits as Yosys counted, and none is unproven."""
    return (
        found["output_bits"] > 0
        and found["register_bits"] > 0
        and found["equiv_cells_unproven"] == 0
        and found["equiv_cells_proven"] == len(found["compared_bits"])
        and not found["outputs_not_compared"]
        and not found["registers_not_compared"]
        and not found["unproven"]
    )


def _first_line(*command: str) -> str | None:
    path = shutil.which(command[0])
    if not path:
        return None
    done = subprocess.run([path, *command[1:]], capture_output=True, text=True, check=False)
    return ((done.stdout + done.stderr).strip().splitlines() or [None])[0]


def _klt_equiv(pin: str, request: str) -> tuple[int, dict | None, str]:
    argv = ["uvx", "--from", pin, "klt", "equiv", request, "--format", "json"]
    return fv.run_klt(argv, REPO_ROOT, subprocess.run)


def run_control(pin: str, name: str, build: Path) -> dict:
    """Run the committed request on a copy of the netlist with ``name``
    planted; the entry's ``pass`` says it ran and was not called equivalent."""
    anchor, replacement, description = CONTROLS[name]
    scratch = Path(tempfile.mkdtemp(prefix=f"equivalence-{name}-", dir=build))
    planted = scratch / "planted.v"
    planted.write_text(
        smoke.plant_fault((REPO_ROOT / NETLIST).read_text(encoding="utf-8"), name, {name: (anchor, replacement)}),
        encoding="utf-8",
    )
    request = json.loads((REPO_ROOT / REQUEST).read_text(encoding="utf-8"))
    request["gold"]["sources"] = [str(REPO_ROOT / source) for source in RTL_SOURCES]
    request["gate"]["sources"] = [str(planted)]
    path = scratch / "request.json"
    path.write_text(json.dumps(request, indent=2) + "\n", encoding="utf-8")
    exit_status, report, stderr = _klt_equiv(pin, str(path))
    log = ((report or {}).get("artifacts") or {}).get("log_path")
    entry = {
        "name": name,
        "edit": description,
        "planted_netlist_sha256": sha256_file(planted),
        "exit": exit_status,
        "status": (report or {}).get("status"),
        "unproven_bits": unproven_bits(Path(log).read_text(encoding="utf-8")) if log else [],
        "diagnostics": [item["code"] for item in (report or {}).get("diagnostics", [])],
        **({} if report else {"stderr": stderr[-2000:]}),
    }
    entry["pass"] = control_caught(entry)
    return entry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 verification/equivalence.py", description=__doc__.splitlines()[0])
    parser.add_argument("--write-record", action="store_true", help=f"write {REPORT} and {RECORD}")
    args = parser.parse_args(argv)

    problems: list[str] = []
    if gate_level.netlist_binding(REPO_ROOT, problems) is None or problems:
        print(f"REFUSED: {'; '.join(problems)}")
        return 1
    try:
        variant, pdk = gate_level.resolve_pdk()
    except (gate_level.GateSkipped, gate_level.GateRefused) as exc:
        print(f"REFUSED: {exc.reason}")
        return 1
    os.environ["PDK_ROOT"] = str(variant.parent)  # the request names the Liberty through it
    pin = fv.klt_install()

    exit_status, report, stderr = _klt_equiv(pin, REQUEST)
    status = (report or {}).get("status")
    if status not in EXIT_OF or exit_status != EXIT_OF[status]:
        print(f"FAIL: klt equiv exit {exit_status}, status {status!r}: {stderr[-2000:]}")
        return 1
    found = coverage(
        Path(report["artifacts"]["log_path"]).read_text(encoding="utf-8"),
        (REPO_ROOT / NETLIST).read_text(encoding="utf-8"),
    )
    covered = status != "equivalent" or coverage_complete(found)

    build = HERE / "_build"
    build.mkdir(exist_ok=True)
    controls = [run_control(pin, name, build) for name in CONTROLS]

    print(f"verdict: {status} (engine {report['engine']}, induction depth {report['induction_depth']})")
    print(
        f"$equiv cells: {found['equiv_cells_proven']} proven, {found['equiv_cells_unproven']} unproven; "
        f"{found['output_bits']} output bits and {found['register_bits']} register bits required"
    )
    print(f"  {'PASS' if covered else 'FAIL'}  coverage")
    for control in controls:
        print(
            f"  {'PASS' if control['pass'] else 'FAIL'}  {control['name']}: {control['status']}, "
            f"{len(control['unproven_bits'])} unproven bit(s)"
        )
    ok = covered and all(control["pass"] for control in controls)

    if ok and args.write_record:
        fv.write_envelope(report, REPO_ROOT / REPORT)
        record = {
            "schema": SCHEMA,
            "verdict": status,
            "engine": report["engine"],
            "induction_depth": report["induction_depth"],
            "inputs": {
                rel: sha256_file(REPO_ROOT / rel) for rel in (*RTL_SOURCES, NETLIST, REQUEST, REPORT)
            },
            "liberty_sha256": report["provenance"]["input"]["aux_content_hash"].removeprefix("sha256:"),
            "tools": {
                "klt": report["provenance"]["klt_version"],
                "klt_git_commit": report["provenance"]["klt_git_commit"],
                "yosys": _first_line("yosys", "-V"),
                "iverilog": _first_line("iverilog", "-V"),
                "python": platform.python_version(),
            },
            "pdk_release": pdk["release"],
            "coverage": found,
            "negative_controls": controls,
        }
        fv.write_envelope(record, REPO_ROOT / RECORD)
        print(f"wrote {REPORT} and {RECORD}")
    return 0 if ok and status == "equivalent" else 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Gate-level run of the digital bench on the committed mapped netlist.

``flow/trng_digital_synth.v`` is the digital partition mapped onto
``sg13g2_stdcell`` (``flow/README.md``).  This runner compiles the cocotb
bench of ``verification/digital/`` -- the same ``test_digital.py`` that
checks ``rtl/trng_digital.v`` -- with that netlist and the library's
Verilog cell models in place of the RTL, and requires every case the
netlist's parameter set can exercise to pass.  It is a zero-delay
functional simulation: the cell models' ``specify`` blocks are compiled and
not timed, and no SDF is annotated.

Before anything is compiled, the run binds what it is about to simulate:

* the netlist's SHA-256 equals ``netlist_sha256`` in
  ``flow/synthesize-report.json``, and the three RTL sources still hash to
  the record's ``provenance.input.content_hash``;
* the record's ``parameters`` and ``defines`` are empty (the netlist was
  synthesized at the in-file defaults) and those defaults, read from the
  committed RTL, equal ``digital_model.DEFAULTS``, the parameter set the
  model and this runner use;
* the netlist's cell inventory equals the record's
  ``instance_counts_by_type``, its only sequential cell is
  ``sg13g2_dfrbpq_1``, and every instance of it resets on ``rst_n``, so the
  bench's own reset defines every state bit;
* the cell models come from the pinned IHP-Open-PDK release
  (``pdk_version`` of ``sim/toolchain.json``), resolved as ``flow/README.md``
  resolves the Liberty decks: ``SG13G2_PDK_PATH`` names the variant
  directory, ``PDK_ROOT`` the root holding it, else ``klt pdk find --pdk
  ihp-sg13g2``.

A mismatch refuses the run (exit 3) before any simulator starts.

The netlist carries ``C_LIVE = 1076`` on every ring, so ``L`` equals each
ring's liveness cutoff.  The bench reports which cases a parameter set
cannot drive (``digital_cases.inapplicable``); those are not run and the
report records each with the bench's reason.  Every other case must be
present and passed, with no error and nothing else skipped.

Negative control: two single-site edits of the netlist, planted in a copy
under the build directory, must each make the bench fail *at a named
assertion* -- the detection record of exactly the planted fault's case and
check.  A compile error, a crash, a short run or a failure elsewhere is not
a detection.

``--record DIR`` appends the run's report as
``DIR/<UTC stamp>-<netlist hash prefix>.json`` and never overwrites.  With
cocotb, Icarus (``iverilog`` and ``vvp``) or the PDK missing, the run SKIPS
with a reason (exit 0); ``--require-tools`` turns that into a failure, as
``verification/smoke.py`` does.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import digital_model as dgm  # noqa: E402
import smoke  # noqa: E402

SYNTH_REQUEST = "flow/synthesize-request.json"
SYNTH_REPORT = "flow/synthesize-report.json"
NETLIST = "flow/trng_digital_synth.v"
RTL_SOURCES = ("rtl/trng_digital.v", "rtl/trng_conditioner.v", "rtl/trng_health_test.v")
SIM_TOOLCHAIN = "sim/toolchain.json"
BENCH_TOP = "trng_digital_bench"
BENCH_MODULE = "test_digital"
BENCH_DIR = HERE / "digital"
#: What decides the verdict -- the bench, its module, the cases a parameter
#: set can exercise, the models it is checked against and this runner --
#: hashed into the record.
BENCH_SOURCES = (
    "verification/digital/trng_digital_bench.v",
    "verification/digital/test_digital.py",
    "verification/digital/digital_cases.py",
    "verification/digital_model.py",
    "verification/conditioner_model.py",
    "verification/health_model.py",
    "verification/gate_level.py",
)
#: The define under which the bench top instantiates the parameterless netlist.
NETLIST_DEFINE = "TRNG_DUT_NETLIST"
PDK_VARIANT = "ihp-sg13g2"
RELEASE_MARKER = ".fetched-version"
CELL_LIBRARY = "sg13g2_stdcell"
CELL_MODELS = ("sg13g2_stdcell.v", "sg13g2_udp.v")
#: The only sequential cell of the mapped netlist: a D flip-flop with an
#: active-low asynchronous reset.
FLOP = "sg13g2_dfrbpq_1"
TIMESCALE = smoke.TIMESCALE
SCHEMA = "sg13g2-trng.gate_level/1"
#: Exit codes: a passed run, a failed one, a usage error (argparse's), and a
#: run refused before any simulator started.
EXIT_PASS, EXIT_FAIL, EXIT_USAGE, EXIT_REFUSED = 0, 1, 2, 3
RECORD_STATUSES = ("pass", "fail")

INSTANCE = re.compile(r"^  (sg13g2_\w+) (\S+) \(\n((?:    \.[\w\[\]]+\([^)]*\),?\n)+)  \);", re.M)
PORT = re.compile(r"\.([\w\[\]]+)\(([^)]*)\)")
SEQUENTIAL = re.compile(r"sg13g2_(df|dl|sdf|edf)")
RTL_INTEGER = {
    name: re.compile(rf"parameter\s+integer\s+{name}\s*=\s*(\d+)\b")
    for name in ("N", "W", "C_RCT", "C_APT", "K")
}
RTL_C_LIVE = re.compile(r"parameter\s+\[16\*N-1:0\]\s+C_LIVE\s*=\s*\{N\{16'd(\d+)\}\}")
#: Icarus's notice for an edge-sensitive ``ifnone`` path, a timing construct
#: of the cell models' ``specify`` blocks that a zero-delay run does not use.
IFNONE_NOTICE = "sorry: ifnone with an edge-sensitive path is not supported"
DIAGNOSTIC = re.compile(r":\d+:\s+(warning|error|sorry)\b")
SHA256 = re.compile(r"[0-9a-f]{64}")


class NetlistFault(NamedTuple):
    """A fault planted in a copy of the netlist: the single-site edit (the
    anchor, which must occur exactly once, and its faulty form), the bench
    case and its named assertion that must fail on it, and what it breaks."""

    anchor: str
    replacement: str
    case: str
    check: str
    description: str


NETLIST_PLANTED_FAULTS: dict[str, NetlistFault] = {
    "restart_trip_input_stuck_at_0": NetlistFault(
        "    .B(clear_fault),\n    .C(_184_),\n    .D(_186_),\n",
        "    .B(clear_fault),\n    .C(1'b0),\n    .D(_186_),\n",
        "test_first_trip_on_a_ready_edge_transfers_nothing",
        "trip_edge_data_valid",
        "the trip input of the restart OR gate (sg13g2_or4_1 _501_, pin C, net _184_) is tied to 0: a first trip "
        "no longer restarts the block, so it no longer flushes the conditioned path",
    ),
    "fault_latch_set_input_stuck_at_1": NetlistFault(
        "    .A2(_281_),\n    .B1(_279_),\n    .Y(_032_)\n",
        "    .A2(_281_),\n    .B1(1'b1),\n    .Y(_032_)\n",
        "test_retrip_on_the_last_rerun_sample_latches_fault",
        "retrip_last_sample",
        "the set input of the fault latch (sg13g2_o21ai_1 _736_, pin B1, net _279_) is tied to 1: a retrip "
        "no longer latches fault",
    ),
}


class GateSkipped(Exception):
    """The run cannot proceed here; ``reason`` says what is absent."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class GateRefused(Exception):
    """What the run was asked to simulate is not what it is bound to."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class GateRun:
    """One build-and-simulate of the gate-level bench: on the committed
    netlist, or on a planted-fault copy of it under ``build``."""

    netlist: Path
    cell_models: tuple[Path, ...]
    config: smoke.DigitalConfig
    applicable: tuple[str, ...]
    build: Path
    fault: str | None = None


def sha256_file(path: Path) -> str:
    """SHA-256 hex digest of a file's bytes."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def combined_content_hash(paths) -> str:
    """``klt``'s multi-source ``provenance.input.content_hash``: the per-file
    hex digests sorted, concatenated without separators and hashed again."""
    digests = sorted(sha256_file(path) for path in paths)
    return "sha256:" + hashlib.sha256("".join(digests).encode("utf-8")).hexdigest()


def netlist_inventory(text: str) -> tuple[Counter, list[str | None]]:
    """The leaf-cell counts of a mapped netlist and the reset net of each of
    its flip-flops."""
    cells: Counter = Counter()
    resets: list[str | None] = []
    for match in INSTANCE.finditer(text):
        cell, _, body = match.groups()
        cells[cell] += 1
        if cell == FLOP:
            resets.append(dict(PORT.findall(body)).get("RESET_B"))
    return cells, resets


def rtl_defaults(text: str) -> dict:
    """The in-file parameter defaults of ``rtl/trng_digital.v`` in the keys
    of ``digital_model.DEFAULTS``, or ``{}`` when one is not where this
    looks for it."""
    found: dict = {}
    for name, pattern in RTL_INTEGER.items():
        match = pattern.search(text)
        if match is None:
            return {}
        found[name.lower()] = int(match.group(1))
    match = RTL_C_LIVE.search(text)
    if match is None:
        return {}
    found["c_live"] = (int(match.group(1)),) * found["n"]
    return found


def _synth_sources(root: Path, problems: list[str]) -> list[Path]:
    """The RTL sources ``flow/synthesize-request.json`` declares, resolved
    under ``root``, or ``[]`` with a problem."""
    where = SYNTH_REQUEST
    try:
        request = json.loads((root / where).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        problems.append(f"{where}: cannot read: {exc}")
        return []
    sources = request.get("sources")
    if not isinstance(sources, list) or not all(isinstance(source, str) for source in sources):
        problems.append(f"{where}: sources is {sources!r}, not a list of paths")
        return []
    resolved = [((root / "flow" / source).resolve(), source) for source in sources]
    named = sorted(path.relative_to(root.resolve()).as_posix() for path, _ in resolved if path.is_relative_to(root.resolve()))
    if named != sorted(RTL_SOURCES):
        problems.append(f"{where}: sources (resolved) {named}, expected {sorted(RTL_SOURCES)}")
        return []
    return [path for path, _ in resolved]


def netlist_binding(root: Path = REPO_ROOT, problems: list[str] | None = None) -> dict | None:
    """Bind the committed netlist to its synthesis record and to the RTL
    defaults it was synthesized at.

    Returns the record's ``netlist`` and ``parameters`` sections, or ``None``
    with a problem for each way the netlist is not what the record
    describes.
    """
    problems = [] if problems is None else problems
    try:
        record = json.loads((root / SYNTH_REPORT).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        problems.append(f"{SYNTH_REPORT}: cannot read: {exc}")
        return None
    try:
        text = (root / NETLIST).read_text(encoding="utf-8")
    except OSError as exc:
        problems.append(f"{NETLIST}: cannot read: {exc}")
        return None
    digest = sha256_file(root / NETLIST)
    recorded = record.get("netlist_sha256")
    if digest != recorded:
        problems.append(f"{NETLIST}: sha256 {digest} is not the netlist_sha256 {recorded} of {SYNTH_REPORT}")
    for field in ("parameters", "defines"):
        if record.get(field) != {}:
            problems.append(
                f"{SYNTH_REPORT}: {field} is {record.get(field)!r}, not the in-file defaults the netlist was synthesized at"
            )
    sources = _synth_sources(root, problems)
    content = combined_content_hash(sources) if sources else None
    recorded_content = (record.get("provenance") or {}).get("input", {}).get("content_hash")
    if content is not None and content != recorded_content:
        problems.append(
            f"the RTL sources hash to {content}, not the {recorded_content} of {SYNTH_REPORT}: "
            "the netlist was synthesized from other RTL"
        )
    try:
        defaults = rtl_defaults((root / RTL_SOURCES[0]).read_text(encoding="utf-8"))
    except OSError as exc:
        problems.append(f"{RTL_SOURCES[0]}: cannot read: {exc}")
        defaults = {}
    if defaults != dgm.DEFAULTS:
        problems.append(f"{RTL_SOURCES[0]}: in-file defaults {defaults} are not digital_model.DEFAULTS {dict(dgm.DEFAULTS)}")
    cells, resets = netlist_inventory(text)
    if dict(cells) != record.get("instance_counts_by_type"):
        problems.append(f"{NETLIST}: cell inventory {dict(sorted(cells.items()))} is not the record's instance_counts_by_type")
    sequential = sorted(cell for cell in cells if SEQUENTIAL.match(cell))
    if sequential != [FLOP]:
        problems.append(f"{NETLIST}: sequential cells {sequential}, expected only {FLOP}")
    unreset = sum(net != "rst_n" for net in resets)
    if unreset:
        problems.append(f"{NETLIST}: {unreset} of {len(resets)} {FLOP} instances do not reset on rst_n")
    return {
        "path": NETLIST,
        "sha256": digest,
        "synthesize_report": SYNTH_REPORT,
        "recorded_sha256": recorded,
        "recorded_content_hash": recorded_content,
        "cells": sum(cells.values()),
        "cell_types": len(cells),
        "flops": len(resets),
        "flops_reset_by": "rst_n" if not unreset else None,
        "parameters": {
            "N": defaults.get("n"),
            "W": defaults.get("w"),
            "C_RCT": defaults.get("c_rct"),
            "C_APT": defaults.get("c_apt"),
            "C_LIVE": list(defaults.get("c_live", ())),
            "K": defaults.get("k"),
            "L": dgm.qualification_length(defaults["w"], defaults["c_rct"], defaults["c_live"]) if defaults else None,
        },
    }


def resolve_pdk(
    *,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> tuple[Path, dict]:
    """The installed IHP-Open-PDK variant holding the cell models, and how
    it was found and identified.

    Resolved as ``flow/README.md`` resolves the Liberty decks:
    ``SG13G2_PDK_PATH`` names the variant directory, ``PDK_ROOT`` the root
    holding it (or the variant itself), else ``klt pdk find``.  Raises
    :class:`GateSkipped` when none of the three names an install, and
    :class:`GateRefused` when the install is not the pinned release.
    """
    env = os.environ if env is None else env
    info: dict = {}
    klt = which("klt")
    if env.get("SG13G2_PDK_PATH"):
        variant = Path(env["SG13G2_PDK_PATH"])
        info["resolved_via"] = "SG13G2_PDK_PATH environment variable"
    elif env.get("PDK_ROOT"):
        root = Path(env["PDK_ROOT"])
        variant = root if (root / "libs.ref").is_dir() else root / PDK_VARIANT
        info["resolved_via"] = "PDK_ROOT environment variable"
    elif klt:
        found = run(
            [klt, "pdk", "find", "--pdk", PDK_VARIANT, "--format", "json"],
            capture_output=True,
            text=True,
            check=False,
        )
        try:
            payload = json.loads(found.stdout)
        except ValueError:
            payload = None
        if found.returncode != 0 or not isinstance(payload, dict) or "root" not in payload or "variant" not in payload:
            raise GateSkipped(
                f"klt pdk find --pdk {PDK_VARIANT} failed (exit {found.returncode}): "
                f"{(found.stderr or found.stdout or '').strip()[:300]}"
            )
        variant = Path(payload["root"]) / payload["variant"]
        info = {
            "resolved_via": f"klt pdk find ({payload.get('resolved_via')})",
            "reported_version": payload.get("version"),
            "install_sha256": (payload.get("install") or {}).get("sha256"),
        }
    else:
        raise GateSkipped(
            f"IHP-Open-PDK not found: set SG13G2_PDK_PATH to the {PDK_VARIANT} directory or PDK_ROOT to the root "
            "holding it, or put klt on PATH for klt pdk find"
        )
    marker = variant / RELEASE_MARKER
    try:
        release = marker.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise GateRefused(f"{marker}: cannot read the release marker: {exc}") from exc
    info["release"] = release
    try:
        pinned = json.loads((REPO_ROOT / SIM_TOOLCHAIN).read_text(encoding="utf-8"))["pdk_version"]
    except (OSError, ValueError, KeyError) as exc:
        raise GateRefused(f"{SIM_TOOLCHAIN}: pdk_version cannot be read: {exc}") from exc
    info["pinned_release"] = pinned
    if release != pinned:
        raise GateRefused(f"{variant}: release {release!r} is not the pinned {pinned!r} of {SIM_TOOLCHAIN}")
    return variant, info


def cell_models(variant: Path) -> list[Path]:
    """The library's Verilog cell models under ``variant``.

    Raises :class:`GateRefused` naming each missing file.
    """
    directory = variant / "libs.ref" / CELL_LIBRARY / "verilog"
    files = [directory / name for name in CELL_MODELS]
    missing = [str(path) for path in files if not path.is_file()]
    if missing:
        raise GateRefused("cell model not found: " + ", ".join(missing))
    return files


def inapplicable_cases(config: smoke.DigitalConfig) -> dict[str, str]:
    """The bench cases ``config`` cannot exercise, with the bench's reasons
    (``digital_cases.inapplicable``)."""
    if str(BENCH_DIR) not in sys.path:
        sys.path.insert(0, str(BENCH_DIR))
    import digital_cases  # noqa: PLC0415

    return digital_cases.inapplicable(config.n, config.w, config.c_rct, config.c_live)


def netlist_config() -> smoke.DigitalConfig:
    """The netlist's own parameter set: the RTL's in-file defaults."""
    return smoke.DigitalConfig(
        name="gate_level",
        n=dgm.DEFAULTS["n"],
        w=dgm.DEFAULTS["w"],
        c_rct=dgm.DEFAULTS["c_rct"],
        c_apt=dgm.DEFAULTS["c_apt"],
        c_live=dgm.DEFAULTS["c_live"],
        k=dgm.DEFAULTS["k"],
    )


def case_results(xml_path: Path, messages: Mapping[str, str] | None = None) -> dict[str, dict]:
    """Per-case outcome from a cocotb JUnit report: ``pass`` when the
    testcase carries no child, else ``fail``, ``error`` or ``skipped``, with
    its message and timings.  cocotb's own failure message names only the
    random seed, so ``messages`` (``log_messages``) supplies the assertion
    the case failed on where it could."""
    cases: dict[str, dict] = {}
    messages = messages or {}
    for testcase in ET.parse(xml_path).getroot().iter("testcase"):
        child = next((node for node in testcase if node.tag in ("failure", "error", "skipped")), None)
        name = testcase.get("name", "?")
        message = (child.get("message") or (child.text or "").strip().split("\n")[0]) if child is not None else ""
        cases[name] = {
            "result": {"failure": "fail"}.get(child.tag, child.tag) if child is not None else "pass",
            "message": messages.get(name, message),
            "sim_time_ns": float(testcase.get("sim_time_ns", 0.0)),
            "wall_time_s": float(testcase.get("time", 0.0)),
        }
    return cases


FAILED = re.compile(r"cocotb\.regression\s+(\S+) failed\s*$")
LOG_LINE = re.compile(r"^\s*-?\d*\.?\d+ns\s+\w+\s+\S+\s")


def log_messages(log: Path) -> dict[str, str]:
    """The line each failed case's traceback ended on, from cocotb's log:
    the assertion a failure was raised on (best effort; cocotb's own JUnit
    message names only the random seed)."""
    messages: dict[str, str] = {}
    current, last = None, ""
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return messages
    for line in lines:
        failed = FAILED.search(line)
        if failed:
            current = failed.group(1).rsplit(".", 1)[-1]
            last = ""
        elif current is not None:
            if LOG_LINE.match(line):
                messages[current] = last
                current = None
            elif line.strip():
                last = line.strip()
    if current is not None:
        messages[current] = last
    return messages


def compiler_notices(log: Path) -> dict:
    """What Icarus printed while compiling: the count of its timing-only
    ``ifnone`` notices and of every other diagnostic."""
    counts: Counter = Counter()
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        if DIAGNOSTIC.search(line):
            counts["other" if IFNONE_NOTICE not in line else "ifnone_edge_sensitive_path"] += 1
    return {"ifnone_edge_sensitive_path": counts["ifnone_edge_sensitive_path"], "other": counts["other"]}


def _allocate_build_dir(build_dir: Path | None) -> Path:
    parent = Path(build_dir or smoke.BUILD_PARENT)
    parent.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path(tempfile.mkdtemp(prefix=f"gate-{stamp}-", dir=parent))


def _get_runner():
    try:
        from cocotb_tools.runner import get_runner
    except ImportError:
        from cocotb.runner import get_runner
    return get_runner


def _logged(action: Callable[[], object], log: Path) -> None:
    """Run ``action`` with the console's output (the compiler's notices and
    cocotb's log) appended to ``log`` instead."""
    with log.open("a", encoding="utf-8") as handle:
        saved = os.dup(1), os.dup(2)
        try:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(handle.fileno(), 1)
            os.dup2(handle.fileno(), 2)
            action()
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(saved[0], 1)
            os.dup2(saved[1], 2)
            os.close(saved[0])
            os.close(saved[1])


def _run_cocotb(run: GateRun) -> dict:
    """Build with Icarus and run the gate-level bench in ``run.build``.

    The bench top is built with the netlist's parameter set as ``-P``
    overrides (the bench builds its model from them) and with
    ``TRNG_DUT_NETLIST`` defined, so it instantiates the netlist without
    parameter overrides.  The case selection reaches cocotb 1.9 through
    ``TESTCASE`` and cocotb 2.x through ``COCOTB_TEST_FILTER``.
    """
    runner = _get_runner()("icarus")
    if str(BENCH_DIR) not in sys.path:
        sys.path.insert(0, str(BENCH_DIR))
    config = run.config
    vectors = run.build / "samples.hex"
    written = smoke.write_digital_vectors(vectors, config)
    build_args = [f"-P{BENCH_TOP}.{name}={value}" for name, value in config.parameters]
    build_args.append(f"-P{BENCH_TOP}.SAMPLE_WORDS={written}")
    transfers = run.build / "transfers.txt"
    detect = run.build / "detections.jsonl"
    for stale in (transfers, detect):
        stale.unlink(missing_ok=True)
    names = sorted(run.applicable)
    simulator_log = run.build / "simulator.log"
    simulator_log.unlink(missing_ok=True)

    def simulate() -> None:
        runner.build(
            sources=[BENCH_DIR / "trng_digital_bench.v", run.netlist, *run.cell_models],
            hdl_toplevel=BENCH_TOP,
            build_dir=run.build,
            defines={},
            timescale=TIMESCALE,
            always=True,
            build_args=[f"-D{NETLIST_DEFINE}", *build_args],
        )
        runner.test(
            test_module=BENCH_MODULE,
            hdl_toplevel=BENCH_TOP,
            test_dir=run.build,
            build_dir=run.build,
            timescale=TIMESCALE,
            plusargs=[f"+samples={vectors.name}", f"+count={written}", f"+transfers={transfers.name}"],
            extra_env={
                "PYTHONPATH": os.pathsep.join([str(BENCH_DIR), os.environ.get("PYTHONPATH", "")]),
                "TRNG_DIGITAL_SAMPLES": vectors.name,
                "TRNG_DIGITAL_COUNT": str(written),
                "TRNG_DIGITAL_TRANSFERS": transfers.name,
                "TRNG_DIGITAL_DETECT": detect.name,
                "TRNG_DIGITAL_NETLIST": sha256_file(run.netlist),
                "TRNG_DIGITAL_C_LIVE": ",".join(str(cutoff) for cutoff in config.c_live),
                "TESTCASE": ",".join(names),
                "COCOTB_TEST_FILTER": f"({'|'.join(names)})$",
            },
        )

    try:
        _logged(simulate, simulator_log)
    except Exception as exc:  # cocotb raises on a failed run; the XML still says why
        if smoke._find_results(run.build) is None:
            return {"cases": {}, "detections": [], "log": str(simulator_log), "detail": f"cocotb: {type(exc).__name__}: {exc}"}
    results_xml = smoke._find_results(run.build)
    if results_xml is None:
        return {
            "cases": {},
            "detections": [],
            "log": str(simulator_log),
            "detail": f"cocotb wrote no JUnit report into {run.build} (see {simulator_log})",
        }
    results: dict = {
        "cases": case_results(results_xml, log_messages(simulator_log)),
        "detections": [],
        "log": str(simulator_log),
    }
    if detect.is_file():
        results["detections"] = [json.loads(line) for line in detect.read_text().splitlines() if line.strip()]
    return results


def _with_result(results: dict, kind: str) -> list[str]:
    return sorted(name for name, case in results["cases"].items() if case["result"] == kind)


def _without_verdict(results: dict, applicable: frozenset[str]) -> list[str]:
    """The applicable cases that did not run to a verdict: absent, or
    skipped."""
    return sorted(
        name
        for name in applicable
        if results["cases"].get(name, {}).get("result") in (None, "skipped")
    )


def bench_check(results: dict, applicable: frozenset[str], inapplicable: dict[str, str]) -> dict:
    """The check entry for the gate-level bench: every applicable case
    present and passed, nothing failed or errored, and no case the bench
    declared inapplicable run to a verdict."""
    details = []
    absent = [name for name in _without_verdict(results, applicable) if name not in results["cases"]]
    if absent:
        details.append(f"did not run: {', '.join(absent)}")
    skipped = [name for name in _without_verdict(results, applicable) if name in results["cases"]]
    if skipped:
        details.append(f"skipped: {', '.join(skipped)}")
    for kind in ("fail", "error"):
        if _with_result(results, kind):
            details.append(f"{kind}ed: {', '.join(_with_result(results, kind))}")
    ran = sorted(name for name in inapplicable if name in results["cases"] and results["cases"][name]["result"] != "skipped")
    if ran:
        details.append(f"run despite being inapplicable: {', '.join(ran)}")
    other = sorted(set(results["cases"]) - set(applicable) - set(inapplicable))
    if other:
        details.append(f"not a case of the bench: {', '.join(other)}")
    if results.get("detail"):
        details.append(results["detail"])
    return {
        "name": "gate_level_bench",
        "pass": not details,
        "detail": "; ".join(details) or f"{len(applicable)}/{len(applicable)} applicable cases passed, {len(inapplicable)} inapplicable",
    }


def _caught(fault: str, results: dict, applicable: frozenset[str]) -> bool:
    """Did the bench fail the case that guards ``fault`` at its own named
    assertion?  A short run, a skip, an error or a failure elsewhere is not
    a detection."""
    planted = NETLIST_PLANTED_FAULTS[fault]
    return (
        not _without_verdict(results, applicable)
        and not _with_result(results, "error")
        and results["cases"].get(planted.case, {}).get("result") == "fail"
        and any(
            record.get("case") == planted.case and record.get("check") == planted.check
            for record in results.get("detections", [])
        )
    )


def negative_control_check(runs: dict[str, dict], applicable: frozenset[str]) -> dict:
    """The check entry for the expected assertion on each planted netlist fault."""
    ok = set(runs) == set(NETLIST_PLANTED_FAULTS)
    details = []
    for fault, results in runs.items():
        planted = NETLIST_PLANTED_FAULTS[fault]
        if _caught(fault, results, applicable):
            details.append(f"{fault}: {planted.case} failed at {planted.check}")
        else:
            ok = False
            recorded = sorted({f"{record.get('case')} at {record.get('check')}" for record in results.get("detections", [])})
            details.append(
                f"{fault}: NOT caught ({len(results['cases'])} cases run; failed: {', '.join(_with_result(results, 'fail')) or 'none'}; "
                f"assertions recorded: {', '.join(recorded) or 'none'}; {results.get('detail', 'no detail')})"
            )
    return {"name": "gate_level_negative_control", "pass": ok, "detail": "; ".join(details)}


def missing_prerequisites(which: Callable[[str], str | None], cocotb: Callable[[], bool]) -> list[str]:
    """What the run needs and lacks among the simulator tools."""
    missing = [f"{name} not found on PATH" for name in smoke.TOOLS if not which(name)]
    if not cocotb():
        missing.append("the cocotb Python package is not importable (pip install cocotb)")
    return missing


def tool_versions(
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict:
    """The versions the run used."""
    versions: dict = {"python": platform.python_version()}
    try:
        import cocotb  # noqa: PLC0415

        versions["cocotb"] = cocotb.__version__
    except ImportError:
        versions["cocotb"] = None

    def first_line(*command: str) -> str | None:
        path = which(command[0])
        if not path:
            return None
        out = run([path, *command[1:]], capture_output=True, text=True, check=False)
        return ((out.stdout + out.stderr).strip().splitlines() or [None])[0]

    for name in ("iverilog", "vvp"):
        versions[name] = first_line(name, "-V")
    versions["klt"] = first_line("klt", "--version")
    versions["host"] = platform.platform()
    return versions


def run_gate_level(
    build_dir: Path | None = None,
    *,
    root: Path = REPO_ROOT,
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    cocotb: Callable[[], bool] = smoke.cocotb_available,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    run_bench: Callable[[GateRun], dict] | None = None,
) -> dict:
    """Bind, then run the gate-level bench on the netlist and on each
    planted-fault copy.  ``status`` is ``pass``, ``fail``, ``skipped`` or
    ``refused``; ``run_bench`` replaces the simulator (it receives each
    :class:`GateRun` and returns a JUnit-style result dict)."""
    run_bench = run_bench or _run_cocotb
    started = dt.datetime.now(dt.timezone.utc)
    report: dict = {
        "schema": SCHEMA,
        "status": "fail",
        "exit": EXIT_FAIL,
        "started_utc": started.isoformat(),
        "checks": [],
    }
    problems: list[str] = []
    binding = netlist_binding(root, problems)
    report["checks"].append(
        {
            "name": "netlist_bound_to_record",
            "pass": not problems,
            "detail": "; ".join(problems)
            or f"{NETLIST} sha256 {binding['sha256']} is the netlist_sha256 of {SYNTH_REPORT}; {binding['cells']} cells, "
            f"{binding['flops']} flops all reset by rst_n; the RTL defaults are digital_model.DEFAULTS",
        }
    )
    if binding is None or problems:
        report["status"], report["exit"] = "refused", EXIT_REFUSED
        return report
    report["netlist"] = {key: value for key, value in binding.items() if key != "parameters"}
    report["parameters"] = binding["parameters"]

    missing = missing_prerequisites(which, cocotb)
    try:
        variant, pdk = resolve_pdk(env=env, which=which, run=run)
    except GateSkipped as exc:
        missing.append(exc.reason)
    except GateRefused as exc:
        report["checks"].append({"name": "pdk_pinned_release", "pass": False, "detail": exc.reason})
        report["status"], report["exit"] = "refused", EXIT_REFUSED
        return report
    if missing:
        report["status"], report["exit"], report["skip_reason"] = "skipped", EXIT_PASS, "; ".join(missing)
        return report
    report["checks"].append(
        {
            "name": "pdk_pinned_release",
            "pass": True,
            "detail": f"{variant} via {pdk['resolved_via']}, release {pdk['release']} = pinned {pdk['pinned_release']}",
        }
    )
    try:
        models = cell_models(variant)
    except GateRefused as exc:
        report["checks"].append({"name": "cell_models_found", "pass": False, "detail": exc.reason})
        report["status"], report["exit"] = "refused", EXIT_REFUSED
        return report
    report["pdk"] = {"name": PDK_VARIANT, "root": str(variant), **pdk}
    report["cell_models"] = [
        {"path": f"libs.ref/{CELL_LIBRARY}/verilog/{path.name}", "sha256": sha256_file(path)} for path in models
    ]
    report["bench"] = {
        "top": BENCH_TOP,
        "module": BENCH_MODULE,
        "define": NETLIST_DEFINE,
        "simulation": "zero-delay functional simulation: the cell models' specify blocks are compiled and not timed; no SDF",
        "sources": [{"path": path, "sha256": sha256_file(root / path)} for path in BENCH_SOURCES],
    }
    report["tools"] = tool_versions(which=which, run=run)
    config = netlist_config()
    inapplicable = inapplicable_cases(config)
    applicable = frozenset(smoke.DIGITAL_CASES) - set(inapplicable)

    clean = run_bench(GateRun(root / NETLIST, tuple(models), config, tuple(sorted(applicable)), _allocate_build_dir(build_dir)))
    report["compiler"] = compiler_notices(Path(clean["log"])) if clean.get("log") else {}
    faults: dict[str, dict] = {}
    logs: dict[str, str] = {}
    netlist_text = (root / NETLIST).read_text(encoding="utf-8")
    for fault, planted in NETLIST_PLANTED_FAULTS.items():
        build = _allocate_build_dir(build_dir)
        copy = build / f"{Path(NETLIST).stem}-{fault}.v"
        copy.write_text(smoke.plant_fault(netlist_text, fault, NETLIST_PLANTED_FAULTS))
        results = run_bench(GateRun(copy, tuple(models), config, tuple(sorted(applicable)), build, fault))
        logs[fault] = results.get("log", "")
        faults[fault] = {
            "edit": f"{planted.anchor!r} -> {planted.replacement!r}",
            "what": planted.description,
            "cases": results["cases"],
            "detections": results["detections"],
            **({"detail": results["detail"]} if results.get("detail") else {}),
        }
    report["planted_faults"] = faults
    report["cases"] = {
        name: (
            {"result": "skipped", "reason": inapplicable[name]}
            if name in inapplicable
            else clean["cases"].get(name, {"result": "missing", "message": "did not run"})
        )
        for name in sorted(smoke.DIGITAL_CASES)
    }
    report["checks"].append(bench_check(clean, applicable, inapplicable))
    report["checks"].append(negative_control_check(faults, applicable))
    ok = all(check["pass"] for check in report["checks"])
    report["status"], report["exit"] = ("pass", EXIT_PASS) if ok else ("fail", EXIT_FAIL)
    report["wall_time_s"] = round((dt.datetime.now(dt.timezone.utc) - started).total_seconds(), 2)
    report["logs"] = {"gate_level_bench": clean.get("log", ""), **logs}
    return report


def record_problems(report: dict, root: Path = REPO_ROOT) -> list[str]:
    """Ways a record is not a passed gate-level run of the committed
    netlist (empty means clean)."""
    problems = []
    if report.get("schema") != SCHEMA:
        problems.append(f"schema is {report.get('schema')!r}, not {SCHEMA!r}")
    if (report.get("status"), report.get("exit")) != ("pass", EXIT_PASS):
        problems.append(f"status/exit is {report.get('status')!r}/{report.get('exit')!r}")
    netlist = report.get("netlist")
    if not isinstance(netlist, dict):
        return problems + [f"netlist is {netlist!r}, not an object"]
    if netlist.get("sha256") != sha256_file(root / NETLIST):
        problems.append(f"netlist sha256 {netlist.get('sha256')} is not the committed {NETLIST}'s")
    if netlist.get("recorded_sha256") != netlist.get("sha256"):
        problems.append(f"recorded netlist sha256 {netlist.get('recorded_sha256')} differs from the simulated {netlist.get('sha256')}")
    for key in ("cells", "cell_types", "flops"):
        if not isinstance(netlist.get(key), int) or isinstance(netlist.get(key), bool) or netlist[key] < 1:
            problems.append(f"netlist {key} is {netlist.get(key)!r}")
    if netlist.get("flops_reset_by") != "rst_n":
        problems.append(f"netlist flops_reset_by is {netlist.get('flops_reset_by')!r}")
    models = report.get("cell_models")
    if not isinstance(models, list) or [model.get("path", "").rsplit("/", 1)[-1] for model in models] != list(CELL_MODELS):
        problems.append(f"cell_models are {models!r}, not {list(CELL_MODELS)}")
    else:
        for model in models:
            if not SHA256.fullmatch(str(model.get("sha256"))):
                problems.append(f"cell model {model.get('path')}: sha256 {model.get('sha256')!r}")
    tools = report.get("tools")
    for name in ("cocotb", "iverilog", "vvp", "python"):
        if not (tools or {}).get(name):
            problems.append(f"tools.{name} is {(tools or {}).get(name)!r}")
    defaults = dgm.DEFAULTS
    expected = {
        "N": defaults["n"],
        "W": defaults["w"],
        "C_RCT": defaults["c_rct"],
        "C_APT": defaults["c_apt"],
        "C_LIVE": list(defaults["c_live"]),
        "K": defaults["k"],
        "L": dgm.qualification_length(defaults["w"], defaults["c_rct"], defaults["c_live"]),
    }
    if report.get("parameters") != expected:
        problems.append(f"parameters are {report.get('parameters')!r}, not digital_model.DEFAULTS")
    cases = report.get("cases")
    if not isinstance(cases, dict) or set(cases) != set(smoke.DIGITAL_CASES):
        problems.append(f"cases are {sorted(cases) if isinstance(cases, dict) else cases!r}, not the bench's {len(smoke.DIGITAL_CASES)}")
        return problems
    for name, case in cases.items():
        if case.get("result") == "skipped":
            if not case.get("reason"):
                problems.append(f"case {name}: skipped without a reason")
        elif case.get("result") != "pass":
            problems.append(f"case {name}: {case.get('result')}")
    applicable = frozenset(name for name, case in cases.items() if case.get("result") != "skipped")
    if not applicable:
        problems.append("no case ran")
    faults = report.get("planted_faults")
    if not isinstance(faults, dict) or set(faults) != set(NETLIST_PLANTED_FAULTS):
        problems.append(f"planted_faults are {sorted(faults) if isinstance(faults, dict) else faults!r}, not {sorted(NETLIST_PLANTED_FAULTS)}")
    else:
        for fault, results in faults.items():
            if not _caught(fault, results, applicable):
                planted = NETLIST_PLANTED_FAULTS[fault]
                problems.append(f"planted fault {fault}: {planted.case} did not fail at {planted.check}")
    if not report.get("checks") or any(not check.get("pass") for check in report["checks"]):
        problems.append("a check of the record did not pass")
    return problems


def format_report(report: dict, logs: Mapping[str, str] | None = None) -> str:
    """The run's report as text; ``logs`` (scratch, never recorded) names
    where each simulator run's output was kept."""
    logs = logs or {}
    lines = ["== sg13g2-trng gate-level simulation of flow/trng_digital_synth.v =="]
    netlist = report.get("netlist")
    if netlist:
        parameters = report.get("parameters", {})
        lines.append(
            f"netlist sha256 {netlist.get('sha256', '')[:12]}…: {netlist.get('cells', '?')} cells, {netlist.get('flops', '?')} flops all reset by "
            f"{netlist.get('flops_reset_by')}; parameters " + ", ".join(f"{key} {value}" for key, value in parameters.items())
        )
    if report.get("pdk") and report.get("cell_models"):
        lines.append(
            f"cell models: {report['pdk']['name']} release {report['pdk']['release']} via {report['pdk']['resolved_via']}: "
            + ", ".join(f"{model['path'].rsplit('/', 1)[-1]} sha256 {model['sha256'][:12]}…" for model in report["cell_models"])
        )
    if report.get("tools"):
        lines.append("tools: " + ", ".join(f"{name} {value}" for name, value in report["tools"].items() if name != "host"))
    compiler = report.get("compiler", {})
    if compiler:
        lines.append(
            f"Icarus diagnostics: {compiler.get('ifnone_edge_sensitive_path', 0)} timing-only `ifnone` notices, "
            f"{compiler.get('other', 0)} other"
        )
    for check in report["checks"]:
        lines.append(f"  {'PASS' if check['pass'] else 'FAIL'}  {check['name']}: {check['detail']}")
    if report.get("skip_reason"):
        lines.append(f"SKIP: {report['skip_reason']}")
    for name, case in report.get("cases", {}).items():
        if case["result"] == "skipped":
            lines.append(f"case {name}: skipped: {case['reason']}")
        elif case["result"] != "pass":
            lines.append(f"case {name}: {case['result']}: {case.get('message', '')}")
    if logs.get("gate_level_bench"):
        lines.append(f"simulator log: {logs['gate_level_bench']}")
    for fault, results in report.get("planted_faults", {}).items():
        lines.append(f"planted netlist fault {fault}: {results.get('what', '')}; simulator log: {logs.get(fault, '')}")
    lines.append(f"RESULT: {report['status'].upper()}")
    return "\n".join(lines)


def write_record(directory: Path, report: dict) -> Path:
    """Append the run's record to ``directory`` as
    ``<UTC stamp>-<netlist hash prefix>.json``; refuse to overwrite."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.fromisoformat(report["started_utc"]).strftime("%Y%m%d-%H%M%S")
    digest = (report.get("netlist") or {}).get("sha256") or "0" * 64
    path = directory / f"{stamp}-{digest[:8]}.json"
    if path.exists():
        raise FileExistsError(f"{path} exists: a record is appended, never replaced")
    path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 verification/gate_level.py",
        description=(
            "sg13g2-trng gate-level simulation: the digital cocotb bench of verification/digital/ "
            f"compiled with {NETLIST} and the {CELL_LIBRARY} Verilog cell models."
        ),
    )
    parser.add_argument("--build-dir", default=None, help="parent for build artifacts (default: verification/_build)")
    parser.add_argument("--record", default=None, metavar="DIR", help="also append the run's JSON record under DIR")
    parser.add_argument(
        "--require-tools", action="store_true", help="fail instead of skipping when cocotb, Icarus or the PDK is missing"
    )
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args(argv)
    report = run_gate_level(args.build_dir)
    logs = report.pop("logs", {})
    recorded = None
    if args.record and report["status"] in RECORD_STATUSES:
        recorded = write_record(Path(args.record), report)
        report["record"] = recorded.as_posix()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_report(report, logs))
        if recorded:
            print(f"record: {recorded}")
    if args.require_tools and report["status"] == "skipped":
        print(f"FAIL (--require-tools): {report['skip_reason']}", file=sys.stderr)
        return EXIT_FAIL
    return report["exit"]


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Cold-start freshness and schema tests for the signoff manifest's citations.

``signoff/block-manifest.json`` cites committed ``klt`` envelopes: the
item 1 (Design sources) attestation ``signoff/item1-digital-attestation.json``,
for item 5 (Full corner verification) ``flow/sta-report.json`` beside
``flow/functional-verification-report.json``, repository hygiene (item 10)
through ``signoff/item10-attestation.json`` on both partitions, and for the
layout rows the place-and-route record under ``flow/par/`` (#80): the item 2
(Layout) attestation ``signoff/item2-digital-attestation.json`` of the routed
GDS, item 3 (DRC clean) ``flow/par/drc.json``, item 4 (LVS clean)
``flow/par/lvs.json`` and item 11 (Power delivery, structural) the list
``flow/par/erc.json``, ``flow/par/par.json``, ``flow/par/lvs.json``. A
citation is evidence only while it still describes the committed tree, so
this module re-derives, in pure Python, what the pinned ``klt signoff``
grades about them (klayout-tools ``docs/cli/signoff.md``, "Items 1, 2, 9,
and 10: bind them to an audited artifact", "Digital-flow evidence" and
"Item 11 is compound"):

- the item 7 citation is the slow-corner ``klt functional-verification``
  report of the routed netlist with its SDF annotated, and
  ``flow/par/sdf-record.json`` still binds the design, bench, SDF files and
  both corners' reports, with the corrupted-delay control failing cases
  (``flow/par/sdf_sim.py``);
- the manifest declares both halves of the partition boundary of
  ``spec/target-spec.md``, cites exactly the rows of ``CITED_KEYS``, and
  pins the same repository hygiene attestation on both of its item 10
  rows, an attestation CI re-checks with the pinned grader;
- each item 1 and item 2 envelope is a passing attestation that still binds
  the committed bytes: item 1's set binding re-hashes to the manifest's
  pin (every member is the committed bytes and the combined digest is the
  one ``klt`` records), and item 2 attests the routed GDS at the hash the
  manifest pins;
- each item 5 citation pins the ``provenance.input.content_hash`` of a
  passing envelope of an accepted kind: the STA report over the committed
  netlist, and a functional-verification report whose source and request
  digests and per-source hashes re-derive from the committed request, bench
  and RTL, whose counts agree, and which ran every case of the bench at the
  smoke bench's ``digital`` parameter set;
- each place-and-route citation is the report ``flow/par/record.json``
  bound, pins the input hash its envelope records, and names committed
  inputs that hash to it: the GDS for DRC and ERC, the router's gate-level
  netlist (and, as the reference, its as-built Verilog) for LVS, the
  synthesis netlist for the ``place-and-route`` response. Each passes on
  the terms ``flow/par/check_record.py`` grades it, item 11 cites one
  envelope of each of its three kinds, its ERC spec's stackup covers the
  PDN's strap layers, and the stream item 2 attests is the one the cited
  DRC and ERC reports ran on.

CI runs these tests on a cold checkout with no ``klt``, no cocotb and no
simulator. Every check returns problem strings (empty means clean), so the
negative controls below can pin each refusal against a mutated copy of the
tree: a checker that cannot fail is not evidence.

Standard library only. Run from ``verification/``::

    python3 -m unittest discover -s tests -t tests
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
import sys
import tempfile
import unittest
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path

VERIFICATION_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = VERIFICATION_DIR.parent
sys.path.insert(0, str(VERIFICATION_DIR))

from _evidence_helpers import (  # noqa: E402
    _expect,
    _is_count,
    _mutate_json,
    _read_json,
    combined_content_hash,
    sha256_file,
)
import digital_model as dgm  # noqa: E402
import gate_level  # noqa: E402
import smoke  # noqa: E402

MANIFEST = "signoff/block-manifest.json"
INVENTORY = "signoff/item1-digital-inventory.json"
ATTESTATION = "signoff/item1-digital-attestation.json"
HYGIENE_ATTESTATION = "signoff/item10-attestation.json"
ITEM2_ATTESTATION = "signoff/item2-digital-attestation.json"
SYNTH_REQUEST = "flow/synthesize-request.json"
SYNTH_REPORT = "flow/synthesize-report.json"
NETLIST = "flow/trng_digital_synth.v"
STA_REPORT = "flow/sta-report.json"
FV_REQUEST = "flow/functional-verification-request.json"
FV_REPORT = "flow/functional-verification-report.json"
LAYOUT_TOOLCHAIN = "layout/toolchain.json"
RTL_SOURCES = ("rtl/trng_digital.v", "rtl/trng_conditioner.v", "rtl/trng_health_test.v")
#: The functional-verification request's sources as resolved from ``flow/``:
#: the bench top, the DUT and the conditioner the DUT instantiates.
FV_SOURCES = (
    "verification/digital/trng_digital_bench.v",
    "rtl/trng_digital.v",
    "rtl/trng_conditioner.v",
)
#: The place-and-route record (issue #80) the layout rows cite.
PAR_DIR = "flow/par"
PAR_ROUTE = f"{PAR_DIR}/route"
PAR_RECORD = f"{PAR_DIR}/record.json"
GDS = f"{PAR_ROUTE}/trng_digital.gds"
GATE_SPICE = f"{PAR_ROUTE}/trng_digital.gate.spice"
AS_BUILT = f"{PAR_ROUTE}/trng_digital.v"
DRC_REPORT = f"{PAR_DIR}/drc.json"
LVS_REPORT = f"{PAR_DIR}/lvs.json"
ERC_REPORT = f"{PAR_DIR}/erc.json"
PAR_REPORT = f"{PAR_DIR}/par.json"
ERC_SPEC = f"{PAR_DIR}/erc-spec.json"
ITEM1_KEY = "1.digital"
ITEM2_KEY = "2.digital"
ITEM3_KEY = "3.digital"
ITEM4_KEY = "4.digital"
ITEM5_KEY = "5.digital"
ITEM7_KEY = "7.digital"
ITEM10_KEYS = ("10.analog", "10.digital")
ITEM11_KEY = "11.digital"
CITED_KEYS = (ITEM1_KEY, ITEM2_KEY, ITEM3_KEY, ITEM4_KEY, ITEM5_KEY, ITEM7_KEY, *ITEM10_KEYS, ITEM11_KEY)
PARTITIONS = ("analog", "digital")
ITEM5_KINDS = ("sta", "functional-verification")
ITEM11_KINDS = ("erc", "place-and-route", "lvs")
ITEM2_CHECKS = ("stream_readable", "top_cell_non_empty", "dbu_on_grid")
#: The ``provenance.input.role`` of each cited place-and-route envelope.
PAR_INPUT_ROLES = {
    "drc": "layout",
    "erc": "layout",
    "lvs": "netlist",
    "place-and-route": "netlist",
}
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
FV_COUNTS = ("test_count", "passed_count", "failed_count", "skipped_count")
COUNT_OF = {"passed": "passed_count", "failed": "failed_count", "skipped": "skipped_count"}

# The delay-annotated run of the routed netlist (item 7), ``flow/par/sdf_sim.py``.
SDF_RECORD = f"{PAR_DIR}/sdf-record.json"
SDF_STA = f"{PAR_DIR}/sdf-sta.json"
#: Per run: the Liberty corner of its SDF and the triplet member annotated.
SDF_RUNS = {"slow": ("slow_1p08V_125C", "max"), "fast": ("fast_1p32V_m40C", "min")}
SPEF = f"{PAR_ROUTE}/trng_digital_route.spef"
DEF = f"{PAR_ROUTE}/trng_digital.def"
SDF_BENCH_INPUTS = (
    "flow/par/sdf_sim.py",
    "verification/conditioner_model.py",
    "verification/digital/digital_cases.py",
    "verification/digital/test_digital.py",
    "verification/digital/trng_digital_bench.v",
    "verification/digital_model.py",
    "verification/health_model.py",
)

# The record checker is loaded, not imported, so this module and
# ``test_par_evidence.py`` judge a cited report by one definition: each
# function below is the gate ``flow/par/check_record.py`` holds that report
# to (the ``place-and-route`` response through its power gate).
_par_spec = importlib.util.spec_from_file_location("par_check_record", REPO_ROOT / PAR_DIR / "check_record.py")
par_check = importlib.util.module_from_spec(_par_spec)
_par_spec.loader.exec_module(par_check)
PAR_GATES = {
    "drc": par_check.drc_problems,
    "lvs": par_check.lvs_problems,
    "erc": par_check.erc_problems,
    "place-and-route": par_check.power_problems,
}


def set_digest(members: Iterable[dict]) -> str:
    """``klt``'s combined digest of a set binding (``provenance.input.paths``):
    the sha256 of the lines ``<hex>  <path>`` over the members sorted bytewise
    by path."""
    lines = "".join(
        f"{member['content_hash'][len('sha256:') :]}  {member['path']['path']}\n"
        for member in sorted(members, key=lambda member: member["path"]["path"].encode("utf-8"))
    )
    return "sha256:" + hashlib.sha256(lines.encode("utf-8")).hexdigest()


def request_sha256(request: dict) -> str:
    """``klt``'s ``provenance.request_sha256``: the parsed request as compact
    JSON with sorted object keys."""
    text = json.dumps(request, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _file_hash(root: Path, rel: str, problems: list[str]) -> str | None:
    """``sha256:<hex>`` of ``root / rel``, or ``None`` with a problem."""
    try:
        return "sha256:" + sha256_file(root / rel)
    except OSError as exc:
        problems.append(f"{rel}: cannot read: {exc}")
        return None


def _is_number(value: object) -> bool:
    """A JSON number: ``int`` or ``float``, never a ``bool``."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and value.startswith("sha256:") and SHA256_HEX.fullmatch(value[7:]) is not None


def _refuse(problems: list[str], where: str, field: str, value: object, wanted: str) -> None:
    problems.append(f"{where}: {field} is {value!r}, not {wanted}")


def _repo_relative(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def _pinned_klt(root: Path, problems: list[str]) -> tuple[str | None, str | None]:
    """``(klt_last_verified_commit, klt_install)`` of ``layout/toolchain.json``."""
    toolchain = _read_json(root, LAYOUT_TOOLCHAIN, problems)
    if not isinstance(toolchain, dict):
        return None, None
    commit = toolchain.get("klt_last_verified_commit")
    install = toolchain.get("klt_install")
    if not isinstance(commit, str) or re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        _refuse(problems, LAYOUT_TOOLCHAIN, "klt_last_verified_commit", commit, "a 40-hex commit")
        commit = None
    if not isinstance(install, str) or commit is None or not install.endswith("@" + commit):
        _refuse(problems, LAYOUT_TOOLCHAIN, "klt_install", install, f"a pin of klt_last_verified_commit {commit!r}")
        install = None
    return commit, install


def _manifest_problems(root: Path, problems: list[str]) -> dict | None:
    """Check the block kind, both sides of the boundary and the cited rows."""
    manifest = _read_json(root, MANIFEST, problems)
    if not isinstance(manifest, dict):
        return None
    _expect(problems, MANIFEST, "kind", manifest.get("kind"), "mixed-signal")
    boundary = manifest.get("partition_boundary")
    if (
        not isinstance(boundary, dict)
        or sorted(boundary) != sorted(PARTITIONS)
        or not all(isinstance(side, str) and side.strip() for side in boundary.values())
    ):
        _refuse(problems, MANIFEST, "partition_boundary", boundary, "a non-empty analog and a digital side")
    evidence = manifest.get("evidence")
    if not isinstance(evidence, dict):
        _refuse(problems, MANIFEST, "evidence", evidence, "an object")
        return manifest
    for key in sorted(evidence.keys() - CITED_KEYS):
        problems.append(f"{MANIFEST}: unsupported evidence key {key!r}")
    for key in CITED_KEYS:
        if key not in evidence:
            problems.append(f"{MANIFEST}: evidence does not cite {key}")
    return manifest


def _citation(entry: object, where: str, problems: list[str]) -> tuple[str, str] | None:
    """``(file, content_hash)`` of a file-backed citation that pins its hash."""
    if not isinstance(entry, dict):
        _refuse(problems, where, "citation", entry, "an object with file and content_hash")
        return None
    file = entry.get("file")
    pin = entry.get("content_hash")
    if not isinstance(file, str) or not file:
        _refuse(problems, where, "file", file, "a path")
        return None
    if not _is_digest(pin):
        _refuse(problems, file, "content_hash", pin, "a sha256: digest pinning the envelope's input")
        return None
    return file, pin


def _provenance(doc: dict, file: str, pin: str, commit: str | None, problems: list[str]) -> dict | None:
    """The envelope's ``provenance`` block, once it was produced by the pinned
    ``klt`` build and records the hash the manifest pins."""
    block = doc.get("provenance")
    if not isinstance(block, dict) or not isinstance(block.get("input"), dict):
        _refuse(
            problems,
            file,
            "provenance.input",
            block.get("input") if isinstance(block, dict) else block,
            "an object",
        )
        return None
    _expect(problems, file, "provenance.klt_git_commit", block.get("klt_git_commit"), commit)
    recorded = block["input"].get("content_hash")
    if not _is_digest(recorded):
        _refuse(problems, file, "provenance.input.content_hash", recorded, "a sha256: digest")
        return None
    _expect(problems, file, "content_hash pinned by the manifest", pin, recorded)
    return block


def _item1_members_problems(root: Path, file: str, binding: dict, problems: list[str]) -> None:
    """Every bound member is a repo-scoped path that hashes to its recorded
    digest, the set is the digital sources with their netlist and inventory,
    and the attested netlist is the synthesized one."""
    members = binding.get("paths")
    expected = sorted(RTL_SOURCES + (NETLIST, INVENTORY))
    paths = []
    for index, member in enumerate(members):
        if not isinstance(member, dict) or not isinstance(member.get("path"), dict):
            problems.append(
                f"{file}: provenance.input.paths[{index}] is {member!r}, not a {{path, content_hash}} member"
            )
            continue
        paths.append(member["path"].get("path"))
        _expect(problems, file, f"paths[{index}] scope", member["path"].get("scope"), "repo")
    _expect(problems, file, "bound members", sorted(paths), expected)
    fresh = sorted(paths) == expected
    for member in members:
        if not isinstance(member, dict) or not isinstance(member.get("path"), dict):
            continue
        rel = member["path"].get("path")
        digest = _file_hash(root, rel, problems) if isinstance(rel, str) else None
        if digest is None:
            fresh = False
            continue
        if member.get("content_hash") != digest:
            problems.append(
                f"{file}: bound member {rel} content_hash is {member.get('content_hash')!r}, "
                f"the committed bytes hash to {digest!r}"
            )
            fresh = False
    if fresh:
        _expect(problems, file, "provenance.input.content_hash", binding.get("content_hash"), set_digest(members))
    synth = _read_json(root, SYNTH_REPORT, problems)
    netlist = next(
        (member for member in members if isinstance(member, dict) and member.get("path", {}).get("path") == NETLIST),
        None,
    )
    if isinstance(synth, dict) and netlist is not None:
        recorded = synth.get("netlist_sha256")
        _expect(
            problems,
            file,
            f"bound member {NETLIST} content_hash against {SYNTH_REPORT} netlist_sha256",
            netlist.get("content_hash"),
            f"sha256:{recorded}" if isinstance(recorded, str) and SHA256_HEX.fullmatch(recorded) else None,
        )


def _item1_freshness_problems(root: Path, file: str, checks: list, install: str | None, problems: list[str]) -> None:
    """One freshness command, run through the pinned ``klt``, decides the
    netlist; the committed inventory declares the same attestation."""
    freshness = [
        check
        for check in checks
        if isinstance(check, dict) and check.get("check") == "command" and check.get("role") == "freshness"
    ]
    if len(freshness) != 1:
        problems.append(f"{file}: {len(freshness)} freshness commands, expected exactly one")
        return
    command = freshness[0]
    argv = command.get("argv")
    _expect(
        problems,
        file,
        "freshness command interpreter",
        argv[:3] if isinstance(argv, list) else argv,
        ["uvx", "--from", install],
    )
    for needle in (SYNTH_REQUEST, "--check", SYNTH_REPORT, "--netlist", NETLIST):
        if not isinstance(argv, list) or needle not in argv:
            problems.append(f"{file}: freshness command {argv!r} does not name {needle}")
    _expect(problems, file, "freshness exit_status", command.get("exit_status"), 0)
    inventory = _read_json(root, INVENTORY, problems)
    if not isinstance(inventory, dict):
        return
    _expect(problems, INVENTORY, "kind", inventory.get("kind"), "t1-attestation-inventory")
    _expect(problems, INVENTORY, "t1_item", inventory.get("t1_item"), 1)
    _expect(problems, INVENTORY, "sources", sorted(inventory.get("sources") or []), sorted(RTL_SOURCES))
    derived = inventory.get("derived")
    if not (isinstance(derived, list) and len(derived) == 1 and isinstance(derived[0], dict)):
        _refuse(problems, INVENTORY, "derived", derived, "one netlist entry")
        return
    _expect(problems, INVENTORY, "derived[0].path", derived[0].get("path"), NETLIST)
    check = derived[0].get("check")
    _expect(
        problems,
        INVENTORY,
        "derived[0].check.argv",
        check.get("argv") if isinstance(check, dict) else check,
        command.get("argv"),
    )


def _item1_problems(root: Path, entry: object, commit: str | None, install: str | None, problems: list[str]) -> None:
    """The item 1 (digital) citation is a passing attestation of the committed
    digital sources and netlist, fresh under its own set binding."""
    cited = _citation(entry, f"{MANIFEST}: {ITEM1_KEY}", problems)
    if cited is None:
        return
    file, pin = cited
    envelope = _read_json(root, file, problems)
    if not isinstance(envelope, dict):
        return
    _expect(problems, file, "kind", envelope.get("kind"), "generic")
    _expect(problems, file, "t1_item", envelope.get("t1_item"), 1)
    _expect(problems, file, "status", envelope.get("status"), "pass")
    attestation = envelope.get("attestation")
    checks = attestation.get("checks") if isinstance(attestation, dict) else None
    if not isinstance(checks, list) or not checks:
        _refuse(problems, file, "attestation.checks", checks, "a non-empty list")
        return
    _expect(problems, file, "attestation.producer", attestation.get("producer"), "klt signoff --attest")
    _expect(problems, file, "attestation.check_count", attestation.get("check_count"), len(checks))
    _expect(problems, file, "attestation.passed_count", attestation.get("passed_count"), len(checks))
    for index, check in enumerate(checks):
        if not isinstance(check, dict) or check.get("passed") is not True:
            problems.append(f"{file}: attestation.checks[{index}] did not pass: {check!r}")
    block = _provenance(envelope, file, pin, commit, problems)
    if block is None:
        return
    binding = block["input"]
    if not isinstance(binding.get("paths"), list) or not binding["paths"] or "path" in binding:
        _refuse(problems, file, "provenance.input", binding, "a set binding: paths and no single path")
        return
    _item1_members_problems(root, file, binding, problems)
    roles: dict[str, list] = {}
    for check in checks:
        if isinstance(check, dict) and check.get("check") == "present":
            roles.setdefault(check.get("role"), []).append(check.get("path"))
    _expect(problems, file, "attested sources", sorted(roles.get("source", [])), sorted(RTL_SOURCES))
    _expect(problems, file, "attested derived artifacts", sorted(roles.get("derived", [])), [NETLIST])
    _item1_freshness_problems(root, file, checks, install, problems)


def _envelope_kind(doc: dict) -> str | None:
    """The evidence kind ``klt signoff`` recognises structurally, among the
    kinds the cited rows accept (klayout-tools ``signoff_classify.py``)."""
    if isinstance(doc.get("violations"), list):
        return "drc"
    if isinstance(doc.get("mismatches"), list):
        return "lvs"
    if "geometry_source" in doc and ("corners" in doc or "timing_status" in doc):
        return "sta"
    if "tests" in doc and "test_count" in doc:
        return "functional-verification"
    if isinstance(doc.get("gates"), list) and "gate_role" in doc:
        return "erc"
    if isinstance(doc.get("stage_reached"), str) and isinstance(doc.get("power"), dict):
        return "place-and-route"
    return None


def _citations(entry: object) -> list:
    """``entry`` as the grader reads it: a list of citations, or one."""
    return entry if isinstance(entry, list) else [entry]


def _named_input_problems(
    root: Path, file: str, label: str, named: object, recorded: object, problems: list[str]
) -> tuple[str | None, str | None]:
    """The envelope names ``named`` (a ``{path, scope}`` object) as an input
    and records ``recorded`` as its hash: the committed bytes at that path
    must hash to it. Returns the path and the digest of its committed bytes."""
    if not isinstance(named, dict) or not isinstance(named.get("path"), str):
        _refuse(problems, file, label, named, "a {path, scope} object")
        return None, None
    _expect(problems, file, f"{label} scope", named.get("scope"), "repo")
    digest = _file_hash(root, named["path"], problems)
    if digest is not None:
        _expect(problems, file, f"{label} hash over the committed {named['path']}", recorded, digest)
    return named["path"], digest


def _sta_problems(root: Path, file: str, doc: dict, block: dict, problems: list[str]) -> None:
    """The grader's rule for a ``klt sta`` citation: a report whose own status is
    ``ok`` and whose every corner is constrained with non-negative setup and
    hold slack, over the committed netlist."""
    _expect(problems, file, "status", doc.get("status"), "ok")
    _expect(problems, file, "provenance.input.role", block["input"].get("role"), "netlist")
    digest = _file_hash(root, NETLIST, problems)
    if digest is not None:
        _expect(problems, file, "content_hash over the committed netlist", block["input"].get("content_hash"), digest)
    corners = doc.get("corners")
    if not isinstance(corners, list) or not corners:
        _refuse(problems, file, "corners", corners, "a non-empty list")
        return
    for index, corner in enumerate(corners):
        if not isinstance(corner, dict):
            problems.append(f"{file}: corners[{index}] is {corner!r}, not an object")
            continue
        where = f"{file}: corners[{index}] {corner.get('corner')}"
        _expect(problems, where, "timing_status", corner.get("timing_status"), "constrained")
        setup = corner.get("worst_slack_ns")
        if not (_is_number(setup) and setup >= 0):
            _refuse(problems, where, "worst_slack_ns", setup, "a non-negative number")
        hold = corner.get("worst_hold_slack_ns")
        if hold is not None and not (_is_number(hold) and hold >= 0):
            _refuse(problems, where, "worst_hold_slack_ns", hold, "null or a non-negative number")


def bench_words(config: smoke.DigitalConfig) -> int:
    """The length of the long random stream the bench is fed, which sizes the
    bench's vector memory."""
    return len(dgm.bench_stream(dgm.BENCH_STREAM_SEED, config.n, config.c_rct, config.c_live))


def _fv_problems(root: Path, file: str, doc: dict, block: dict, problems: list[str]) -> None:
    """A ``klt functional-verification`` report that passes on its own counts and
    is the committed request run on the committed sources at the bench's
    ``digital`` parameter set."""
    _expect(problems, file, "status", doc.get("status"), "pass")
    counts_ok = True
    for field in FV_COUNTS:
        if not _is_count(doc.get(field)) or doc[field] < 0:
            _refuse(problems, file, field, doc.get(field), "a non-negative integer")
            counts_ok = False
    if counts_ok:
        _expect(
            problems,
            file,
            "passed + failed + skipped",
            doc["passed_count"] + doc["failed_count"] + doc["skipped_count"],
            doc["test_count"],
        )
        if doc["passed_count"] < 1 or doc["failed_count"] != 0:
            problems.append(
                f"{file}: {doc['passed_count']} passed and {doc['failed_count']} failed of "
                f"{doc['test_count']}: a cited run needs at least one pass and no failure"
            )
    tests = doc.get("tests")
    if not isinstance(tests, list) or not tests:
        _refuse(problems, file, "tests", tests, "a non-empty per-test list")
        tests = []
    _expect(problems, file, "len(tests)", len(tests), doc.get("test_count"))
    tally: Counter = Counter()
    for index, test in enumerate(tests):
        if not isinstance(test, dict) or test.get("status") not in COUNT_OF:
            problems.append(f"{file}: tests[{index}] is {test!r}, not a test with a passed, failed or skipped status")
            continue
        tally[COUNT_OF[test["status"]]] += 1
        if test["status"] != "passed":
            problems.append(f"{file}: {test.get('name')!r} is {test['status']}")
    for field in ("passed_count", "failed_count", "skipped_count"):
        _expect(problems, file, f"tests counted toward {field}", tally[field], doc.get(field))
    _expect(
        problems,
        file,
        "cases run",
        sorted(str(test.get("name")) for test in tests if isinstance(test, dict)),
        sorted(smoke.DIGITAL_CASES),
    )
    _expect(problems, file, "hdl_toplevel", doc.get("hdl_toplevel"), smoke.DIGITAL.top)
    _expect(problems, file, "testbench", doc.get("testbench"), smoke.DIGITAL.module)
    environment = doc.get("environment")
    if not isinstance(environment, dict):
        _refuse(problems, file, "environment", environment, "an object")
        return
    _expect(problems, file, "environment.engine", environment.get("engine"), "icarus")
    config = smoke.DIGITAL_CONFIGS["digital"]
    words = bench_words(config)
    parameters = dict(config.parameters) | {"SAMPLE_WORDS": words}
    _expect(problems, file, "environment.parameters", environment.get("parameters"), parameters)
    plusargs = environment.get("plusargs")
    counts = (
        [plusarg for plusarg in plusargs if str(plusarg).startswith("+count=")]
        if isinstance(plusargs, list)
        else plusargs
    )
    _expect(problems, file, "+count plusarg", counts, [f"+count={words}"])
    env = environment.get("env")
    _expect(
        problems,
        file,
        "environment.env.TRNG_DIGITAL_COUNT",
        env.get("TRNG_DIGITAL_COUNT") if isinstance(env, dict) else env,
        f"{words}",
    )
    _expect(
        problems,
        file,
        "environment.env.TRNG_DIGITAL_C_LIVE",
        env.get("TRNG_DIGITAL_C_LIVE") if isinstance(env, dict) else env,
        ",".join(str(cutoff) for cutoff in config.c_live),
    )
    sources = environment.get("sources")
    if not isinstance(sources, list) or not all(isinstance(source, dict) for source in sources):
        _refuse(problems, file, "environment.sources", sources, "a list of sources")
        return
    _expect(problems, file, "environment.sources paths", [source.get("path") for source in sources], list(FV_SOURCES))
    fresh = True
    for index, source in enumerate(sources):
        digest = _file_hash(root, FV_SOURCES[index], problems)
        if digest is None:
            fresh = False
            continue
        # A functional-verification report records each source's bare hex digest.
        if source.get("sha256") != digest[len("sha256:") :]:
            problems.append(
                f"{file}: environment.sources[{index}].sha256 is {source.get('sha256')!r}, "
                f"the committed {FV_SOURCES[index]} hashes to {digest!r}"
            )
            fresh = False
    if fresh:
        _expect(
            problems,
            file,
            "provenance.input.content_hash over the sources",
            block["input"].get("content_hash"),
            combined_content_hash(root / rel for rel in FV_SOURCES),
        )
    _expect(problems, file, "provenance.input.role", block["input"].get("role"), "source")
    request = _read_json(root, FV_REQUEST, problems)
    if not isinstance(request, dict):
        return
    testbench = request.get("testbench")
    _expect(problems, FV_REQUEST, "hdl_toplevel", request.get("hdl_toplevel"), smoke.DIGITAL.top)
    _expect(
        problems,
        FV_REQUEST,
        "testbench.module",
        testbench.get("module") if isinstance(testbench, dict) else testbench,
        smoke.DIGITAL.module,
    )
    declared = request.get("sources")
    resolved = (
        [_repo_relative(root, root / Path(FV_REQUEST).parent / source) for source in declared]
        if isinstance(declared, list)
        else declared
    )
    _expect(problems, FV_REQUEST, "sources", resolved, list(FV_SOURCES))
    _expect(problems, file, "provenance.request_sha256", block.get("request_sha256"), request_sha256(request))
    _expect(problems, FV_REQUEST, "parameters", request.get("parameters"), parameters)


def _item5_problems(root: Path, entry: object, commit: str | None, problems: list[str]) -> None:
    """The item 5 (digital) citations: one passing ``klt sta`` envelope and one
    passing ``klt functional-verification`` envelope, each pinned."""
    where = f"{MANIFEST}: {ITEM5_KEY}"
    citations = entry if isinstance(entry, list) else [entry]
    kinds: dict[str, tuple[str, dict, dict]] = {}
    for citation in citations:
        cited = _citation(citation, where, problems)
        if cited is None:
            continue
        file, pin = cited
        doc = _read_json(root, file, problems)
        if not isinstance(doc, dict):
            continue
        kind = _envelope_kind(doc)
        if kind not in ITEM5_KINDS:
            problems.append(
                f"{file}: not a klt sta or a klt functional-verification envelope"
                if kind is None
                else f"{file}: a klt {kind} envelope, which item 5 does not accept"
            )
            continue
        if kind in kinds:
            problems.append(f"{where}: cites two {kind} envelopes: {kinds[kind][0]} and {file}")
            continue
        block = _provenance(doc, file, pin, commit, problems)
        if block is not None:
            kinds[kind] = (file, doc, block)
    for kind in ITEM5_KINDS:
        if kind not in kinds:
            problems.append(f"{where}: no {kind} citation, which item 5 of a digital partition needs")
    for kind, (file, doc, block) in kinds.items():
        if kind == "sta":
            _sta_problems(root, file, doc, block, problems)
        else:
            _fv_problems(root, file, doc, block, problems)


def _sdf_run_problems(root: Path, name: str, doc: dict, block: dict, problems: list[str]) -> None:
    """One corner's report is a passing, SDF-annotated run of the committed
    request on the committed routed netlist and that corner's committed SDF,
    listing each case the netlist can drive and no other."""
    library, corner = SDF_RUNS[name]
    file = f"{PAR_DIR}/sdf-sim-{name}.json"
    request_file = f"{PAR_DIR}/request-sdf-sim-{name}.json"
    sdf_file = f"{PAR_ROUTE}/trng_digital.{library}.sdf"
    cases = sorted(smoke.DIGITAL_CASES - gate_level.inapplicable_cases(gate_level.netlist_config()).keys())
    _expect(problems, file, "status", doc.get("status"), "pass")
    tests = doc.get("tests") if isinstance(doc.get("tests"), list) else []
    _expect(
        problems,
        file,
        "cases run and their statuses",
        sorted((str(test.get("name")), test.get("status")) for test in tests if isinstance(test, dict)),
        [(case, "passed") for case in cases],
    )
    for field, count in (
        ("test_count", len(cases)),
        ("passed_count", len(cases)),
        ("failed_count", 0),
        ("skipped_count", 0),
    ):
        _expect(problems, file, field, doc.get(field), count)
    environment = doc.get("environment") if isinstance(doc.get("environment"), dict) else {}
    sdf = environment.get("sdf") if isinstance(environment.get("sdf"), dict) else {}
    _expect(problems, file, "environment.sdf.annotated", sdf.get("annotated"), True)
    _expect(problems, file, "environment.sdf.corner", sdf.get("corner"), corner)
    _expect(problems, file, "environment.sdf.scope", sdf.get("scope"), "dut")
    digest = _file_hash(root, sdf_file, problems)
    _expect(
        problems,
        file,
        "environment.sdf.file",
        sdf.get("file"),
        {"path": sdf_file, "scope": "repo", "sha256": digest},
    )
    sources = environment.get("sources")
    if not isinstance(sources, list) or not all(isinstance(source, dict) for source in sources):
        _refuse(problems, file, "environment.sources", sources, "a list of sources")
        return
    # The PDK's cell models are outside the repository (no path): their
    # digests are taken from the report, the repository sources re-hashed.
    paths = sorted(str(source.get("path")) for source in sources if source.get("path"))
    _expect(problems, file, "repository sources", paths, sorted((AS_BUILT, FV_SOURCES[0])))
    for source in sources:
        path = source.get("path")
        if path in (AS_BUILT, FV_SOURCES[0]):
            current = _file_hash(root, path, problems)
            _expect(problems, file, f"sha256 of {path}", f"sha256:{source.get('sha256')}", current)
    combined = hashlib.sha256("".join(sorted(str(s.get("sha256")) for s in sources)).encode()).hexdigest()
    _expect(
        problems,
        file,
        "provenance.input.content_hash over the sources",
        block["input"].get("content_hash"),
        f"sha256:{combined}",
    )
    request = _read_json(root, request_file, problems)
    if not isinstance(request, dict):
        return
    _expect(problems, file, "provenance.request_sha256", block.get("request_sha256"), request_sha256(request))
    _expect(problems, request_file, "testcase", sorted(request["testbench"].get("testcase") or []), cases)
    netlist = _file_hash(root, AS_BUILT, problems)
    _expect(
        problems,
        request_file,
        "env.TRNG_DIGITAL_NETLIST",
        f"sha256:{request['env'].get('TRNG_DIGITAL_NETLIST')}",
        netlist,
    )


def _sdf_record_problems(root: Path, commit: str | None, problems: list[str]) -> None:
    """``flow/par/sdf-record.json`` still binds the design, bench, SDF files
    and reports it was made from; both corners pass; the corrupted-delay
    control failed cases."""
    record = _read_json(root, SDF_RECORD, problems)
    sta = _read_json(root, SDF_STA, problems)
    if not isinstance(record, dict) or not isinstance(sta, dict):
        return
    bound = record.get("bound_files") if isinstance(record.get("bound_files"), dict) else {}
    wanted = [AS_BUILT, DEF, SPEF, SDF_STA, f"{PAR_DIR}/request-sdf.json", *SDF_BENCH_INPUTS]
    for name, (library, _) in SDF_RUNS.items():
        wanted += [f"{PAR_DIR}/request-sdf-sim-{name}.json", f"{PAR_DIR}/sdf-sim-{name}.json"]
        wanted.append(f"{PAR_ROUTE}/trng_digital.{library}.sdf")
    _expect(problems, SDF_RECORD, "bound files", sorted(bound), sorted(wanted))
    for rel in sorted(bound):
        _expect(problems, SDF_RECORD, f"bound_files[{rel}]", bound[rel], _file_hash(root, rel, problems))
    _expect(
        problems,
        SDF_RECORD,
        "not_applicable",
        record.get("not_applicable"),
        gate_level.inapplicable_cases(gate_level.netlist_config()),
    )
    checks = {check.get("name"): check for check in record.get("checks") or []}
    _expect(
        problems,
        SDF_RECORD,
        "passed checks",
        sorted(name for name, check in checks.items() if check.get("pass") is True),
        ["sdf_fast", "sdf_negative_control", "sdf_slow"],
    )
    if not checks.get("sdf_negative_control", {}).get("failed"):
        problems.append(f"{SDF_RECORD}: the corrupted-delay control failed no case")
    _expect(problems, SDF_STA, "provenance.klt_git_commit", sta.get("provenance", {}).get("klt_git_commit"), commit)
    _expect(problems, SDF_STA, "spef_content_hash", sta.get("spef_content_hash"), _file_hash(root, SPEF, problems))
    written = {c.get("corner"): (c.get("sdf") or {}).get("content_hash") for c in sta.get("corners") or []}
    _expect(
        problems,
        SDF_STA,
        "SDF hashes",
        written,
        {
            library: _file_hash(root, f"{PAR_ROUTE}/trng_digital.{library}.sdf", problems)
            for library, _ in SDF_RUNS.values()
        },
    )
    fast = _read_json(root, f"{PAR_DIR}/sdf-sim-fast.json", problems)
    if isinstance(fast, dict):
        _sdf_run_problems(root, "fast", fast, fast.get("provenance", {"input": {}}), problems)


def _item7_problems(root: Path, entry: object, commit: str | None, problems: list[str]) -> None:
    """The item 7 (digital) citation is the slow-corner delay-annotated report,
    at its own input hash, within a record that still binds the tree."""
    cited = _citation(entry, f"{MANIFEST}: {ITEM7_KEY}", problems)
    if cited is None:
        return
    file, pin = cited
    _expect(problems, f"{MANIFEST}: {ITEM7_KEY}", "file", file, f"{PAR_DIR}/sdf-sim-slow.json")
    doc = _read_json(root, file, problems)
    if not isinstance(doc, dict):
        return
    block = _provenance(doc, file, pin, commit, problems)
    if block is not None:
        _sdf_run_problems(root, "slow", doc, block, problems)
    _sdf_record_problems(root, commit, problems)


def _item2_problems(root: Path, entry: object, commit: str | None, problems: list[str]) -> list[str]:
    """The item 2 (digital) citation is a passing attestation of one committed
    stream, still at the hash the envelope bound and the manifest pins.

    Returns the stream digest the envelope records, for the comparison with
    the physical rows' reports (``signoff_evidence_problems``).
    """
    cited = _citation(entry, f"{MANIFEST}: {ITEM2_KEY}", problems)
    if cited is None:
        return []
    file, pin = cited
    envelope = _read_json(root, file, problems)
    if not isinstance(envelope, dict):
        return []
    _expect(problems, file, "kind", envelope.get("kind"), "generic")
    _expect(problems, file, "t1_item", envelope.get("t1_item"), 2)
    _expect(problems, file, "status", envelope.get("status"), "pass")
    attestation = envelope.get("attestation")
    checks = attestation.get("checks") if isinstance(attestation, dict) else None
    if not isinstance(checks, list) or not checks:
        _refuse(problems, file, "attestation.checks", checks, "a non-empty list")
        return []
    _expect(problems, file, "attestation.producer", attestation.get("producer"), "klt signoff --attest")
    _expect(problems, file, "attestation.check_count", attestation.get("check_count"), len(checks))
    _expect(problems, file, "attestation.passed_count", attestation.get("passed_count"), len(checks))
    _expect(problems, file, "attestation checks run", [check.get("check") for check in checks], list(ITEM2_CHECKS))
    for index, check in enumerate(checks):
        if not isinstance(check, dict) or check.get("passed") is not True:
            problems.append(f"{file}: attestation.checks[{index}] did not pass: {check!r}")
    block = _provenance(envelope, file, pin, commit, problems)
    if block is None:
        return []
    binding = block["input"]
    if not isinstance(binding.get("path"), dict) or "paths" in binding:
        _refuse(problems, file, "provenance.input", binding, "a single-stream binding: path and no paths")
        return []
    recorded = binding.get("content_hash")
    stream, _ = _named_input_problems(root, file, "provenance.input.path", binding["path"], recorded, problems)
    _expect(problems, file, "source", envelope.get("source"), stream)
    for index, check in enumerate(checks):
        if isinstance(check, dict) and "content_hash" in check:
            _expect(problems, file, f"attestation.checks[{index}].content_hash", check.get("content_hash"), recorded)
    return [recorded] if _is_digest(recorded) else []


def _prefixed(value: object) -> object:
    """``sha256:<hex>`` for a bare hex digest ``klt lvs`` records in its
    ``environment``; anything else is returned as it is, to be refused."""
    if isinstance(value, str) and SHA256_HEX.fullmatch(value):
        return f"sha256:{value}"
    return value


def _par_part_problems(
    root: Path,
    kind: str,
    file: str,
    doc: dict,
    block: dict,
    bound: dict,
    problems: list[str],
) -> str | None:
    """A cited envelope of the place-and-route record, of ``kind``: the report
    ``flow/par/record.json`` bound, passing what ``flow/par/check_record.py``
    grades it, and naming committed inputs that hash to what it recorded.

    Returns the layout-stream digest the envelope records when its input is
    one, else ``None``.
    """
    if file not in bound:
        problems.append(f"{file}: not bound by {PAR_RECORD}")
    elif (root / file).is_file():
        _expect(problems, file, f"sha256 bound by {PAR_RECORD}", sha256_file(root / file), bound[file])
    for problem in PAR_GATES[kind](doc):
        problems.append(f"{file}: {problem}")
    _expect(problems, file, "provenance.input.role", block["input"].get("role"), PAR_INPUT_ROLES[kind])
    recorded = block["input"].get("content_hash")
    environment = doc.get("environment") if isinstance(doc.get("environment"), dict) else {}
    if kind in ("drc", "erc"):
        _named_input_problems(root, file, "file", doc.get("file"), recorded, problems)
    if kind == "lvs":
        _, digest = _named_input_problems(root, file, "layout", doc.get("layout"), recorded, problems)
        if digest is not None:
            _expect(
                problems,
                file,
                "environment.layout_sha256",
                environment.get("layout_sha256"),
                digest[len("sha256:") :],
            )
        _named_input_problems(
            root, file, "reference", doc.get("reference"), _prefixed(environment.get("reference_sha256")), problems
        )
    if kind == "place-and-route":
        _named_input_problems(root, file, "netlist", doc.get("netlist"), recorded, problems)
    return recorded if PAR_INPUT_ROLES[kind] == "layout" and _is_digest(recorded) else None


def _single_kind_problems(
    root: Path, entry: object, key: str, kind: str, commit: str | None, bound: dict, problems: list[str]
) -> list[str]:
    """Items 3 and 4: every citation (a list for a per-cell library, all of
    which must pass) is a ``kind`` envelope of the place-and-route record.
    Returns the layout-stream digests the envelopes record."""
    streams: list[str] = []
    citations = _citations(entry)
    for index, citation in enumerate(citations):
        where = f"{MANIFEST}: {key}" + (f"[{index}]" if len(citations) > 1 else "")
        cited = _citation(citation, where, problems)
        if cited is None:
            continue
        file, pin = cited
        doc = _read_json(root, file, problems)
        if not isinstance(doc, dict):
            continue
        found = _envelope_kind(doc)
        if found != kind:
            problems.append(
                f"{file}: not a klt {kind} envelope"
                if found is None
                else f"{file}: a klt {found} envelope, which item {key.split('.')[0]} does not accept"
            )
            continue
        block = _provenance(doc, file, pin, commit, problems)
        if block is None:
            continue
        stream = _par_part_problems(root, kind, file, doc, block, bound, problems)
        if stream is not None:
            streams.append(stream)
    return streams


def _erc_spec_problems(root: Path, file: str, doc: dict, block: dict, problems: list[str]) -> dict:
    """The ERC part's spec is the committed one, the run checked every tie it
    declares, and each supply it declares is one island. Returns the spec."""
    spec_path = doc.get("spec")
    if not isinstance(spec_path, str) or not spec_path:
        _refuse(problems, file, "spec", spec_path, "a path")
        return {}
    digest = _file_hash(root, spec_path, problems)
    spec_block = block.get("spec")
    if digest is not None:
        _expect(
            problems,
            file,
            "provenance.spec.content_hash over the committed spec",
            spec_block.get("content_hash") if isinstance(spec_block, dict) else spec_block,
            digest,
        )
    spec = _read_json(root, spec_path, problems)
    if not isinstance(spec, dict):
        return {}
    coverage = doc.get("erc_coverage")
    checked = coverage.get("checked") if isinstance(coverage, dict) else None
    declared = spec.get("ties") if isinstance(spec.get("ties"), list) else []
    ties = [tie.get("name") for tie in declared if isinstance(tie, dict)]
    if not ties:
        problems.append(f"{file}: the spec {spec_path} declares no ties[] entry")
    for name in ties:
        if not isinstance(checked, list) or f'erc.missing_tie:["{name}"]' not in checked:
            problems.append(
                f"{file}: erc_coverage.checked has no erc.missing_tie for {name!r}, a tie the spec {spec_path} declares"
            )
    nets = doc.get("nets") if isinstance(doc.get("nets"), list) else []
    islands = {net.get("name"): net.get("matched_islands") for net in nets if isinstance(net, dict)}
    for net in spec.get("nets", []) if isinstance(spec.get("nets"), list) else []:
        if isinstance(net, dict) and net.get("kind") == "supply":
            _expect(problems, f"{file} {net.get('name')!r}", "matched_islands", islands.get(net.get("name")), 1)
    return spec


def _item11_problems(
    root: Path, entry: object, commit: str | None, bound: dict, problems: list[str]
) -> list[str]:
    """The item 11 (digital) citation, one group per stream: each group cites
    one ``erc``, one ``place-and-route`` and one ``lvs`` envelope of the
    place-and-route record, and the ERC spec's stackup covers every strap
    layer of the cited PDN. Returns the layout-stream digests recorded."""
    citations = _citations(entry)
    groups = citations if citations and all(isinstance(part, list) for part in citations) else [citations]
    streams: list[str] = []
    for group_index, group in enumerate(groups):
        where = f"{MANIFEST}: {ITEM11_KEY}" + (f"[{group_index}]" if len(groups) > 1 else "")
        parts: dict[str, tuple[str, dict, dict]] = {}
        for index, citation in enumerate(group):
            cited = _citation(citation, f"{where}[{index}]", problems)
            if cited is None:
                continue
            file, pin = cited
            doc = _read_json(root, file, problems)
            if not isinstance(doc, dict):
                continue
            kind = _envelope_kind(doc)
            if kind not in ITEM11_KINDS:
                problems.append(
                    f"{file}: not an envelope item 11 accepts"
                    if kind is None
                    else f"{file}: a klt {kind} envelope, which item 11 does not accept"
                )
                continue
            if kind in parts:
                problems.append(f"{where}: cites two {kind} envelopes: {parts[kind][0]} and {file}")
                continue
            block = _provenance(doc, file, pin, commit, problems)
            if block is not None:
                parts[kind] = (file, doc, block)
        for kind in ITEM11_KINDS:
            if kind not in parts:
                problems.append(f"{where}: no {kind} part, which item 11 of a routed digital partition needs")
        spec: dict = {}
        for kind, (file, doc, block) in parts.items():
            stream = _par_part_problems(root, kind, file, doc, block, bound, problems)
            if stream is not None:
                streams.append(stream)
            if kind == "erc":
                spec = _erc_spec_problems(root, file, doc, block, problems)
        if spec and "place-and-route" in parts:
            entries = spec.get("stackup") if isinstance(spec.get("stackup"), list) else []
            stackup = {entry.get("name") for entry in entries if isinstance(entry, dict)}
            straps = parts["place-and-route"][1]["power"].get("straps")
            uncovered = [
                strap.get("layer")
                for strap in (straps if isinstance(straps, list) else [])
                if isinstance(strap, dict) and strap.get("layer") not in stackup
            ]
            if uncovered:
                problems.append(
                    f"{parts['erc'][0]}: its spec {parts['erc'][1].get('spec')} stackup does not cover the "
                    f"straps {uncovered} of {parts['place-and-route'][0]}"
                )
    return streams


def signoff_evidence_problems(root: Path = REPO_ROOT) -> list[str]:
    """Every citation, freshness or schema problem in the committed signoff
    evidence under ``root``.

    Empty means clean. A file that cannot be read is a problem, never a
    silent skip.
    """
    problems: list[str] = []
    commit, install = _pinned_klt(root, problems)
    manifest = _manifest_problems(root, problems)
    if manifest is None or not isinstance(manifest.get("evidence"), dict):
        return problems
    evidence = manifest["evidence"]
    if ITEM1_KEY in evidence:
        _item1_problems(root, evidence[ITEM1_KEY], commit, install, problems)
    if ITEM5_KEY in evidence:
        _item5_problems(root, evidence[ITEM5_KEY], commit, problems)
    if ITEM7_KEY in evidence:
        _item7_problems(root, evidence[ITEM7_KEY], commit, problems)
    hygiene = _read_json(root, HYGIENE_ATTESTATION, problems)
    if isinstance(hygiene, dict):
        for key in ITEM10_KEYS:
            where = f"{MANIFEST}: {key}"
            citation = _citation(evidence.get(key), where, problems)
            if citation is not None:
                file, pin = citation
                _expect(problems, where, "file", file, HYGIENE_ATTESTATION)
                _provenance(hygiene, where, pin, commit, problems)
    attested = _item2_problems(root, evidence[ITEM2_KEY], commit, problems) if ITEM2_KEY in evidence else []
    if not any(key in evidence for key in (ITEM3_KEY, ITEM4_KEY, ITEM11_KEY)):
        return problems
    record = _read_json(root, PAR_RECORD, problems)
    bound = record.get("sha256") if isinstance(record, dict) and isinstance(record.get("sha256"), dict) else {}
    physical: list[str] = []
    for key, kind in ((ITEM3_KEY, "drc"), (ITEM4_KEY, "lvs")):
        if key in evidence:
            physical += _single_kind_problems(root, evidence[key], key, kind, commit, bound, problems)
    if ITEM11_KEY in evidence:
        physical += _item11_problems(root, evidence[ITEM11_KEY], commit, bound, problems)
    # Item 2's stream must be the one the cited physical reports ran on.
    stray = sorted(set(physical) - set(attested))
    if attested and stray:
        problems.append(
            f"{MANIFEST}: {ITEM2_KEY} attests {attested} but the physical rows cite reports that ran on {stray}"
        )
    return problems


def _cite(manifest: dict, key: str) -> dict:
    entry = manifest["evidence"][key]
    return entry[0] if isinstance(entry, list) else entry


class CommittedSignoffEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads((REPO_ROOT / MANIFEST).read_text(encoding="utf-8"))
        self.attestation = json.loads((REPO_ROOT / ATTESTATION).read_text(encoding="utf-8"))
        self.fv = json.loads((REPO_ROOT / FV_REPORT).read_text(encoding="utf-8"))

    def test_committed_evidence_is_fresh_and_consistent(self):
        self.assertEqual(signoff_evidence_problems(REPO_ROOT), [])

    def test_partition_boundary_declares_both_sides(self):
        boundary = self.manifest["partition_boundary"]
        self.assertEqual(sorted(boundary), sorted(PARTITIONS))
        analog, digital = boundary["analog"], boundary["digital"]
        for needle in ("ring", "starve", "sampler", "XOR"):
            self.assertIn(needle, analog)
        for needle in ("synchronizer", "conditioner", "N + 1"):
            self.assertIn(needle, digital)
        self.assertIn("ring_bit", analog + digital)

    def test_item10_attests_the_hygiene_files_and_runs_the_ci_check(self):
        inventory = json.loads((REPO_ROOT / "signoff/item10-inventory.json").read_text(encoding="utf-8"))
        for path in ("README.md", "LICENSE", ".github/workflows/ci.yml"):
            self.assertIn(path, inventory["hygiene"])
        self.assertIn(
            (["python3", "-m", "harness.repo_hygiene"], "sim"),
            [(check["argv"], check.get("cwd")) for check in inventory["checks"]],
        )

    def test_item1_binds_every_rtl_file_the_netlist_was_synthesized_from(self):
        paths = sorted(member["path"]["path"] for member in self.attestation["provenance"]["input"]["paths"])
        self.assertEqual(paths, sorted(RTL_SOURCES + (NETLIST, INVENTORY)))

    def test_item5_cites_sta_and_functional_verification(self):
        entry = self.manifest["evidence"][ITEM5_KEY]
        self.assertEqual([citation["file"] for citation in entry], [STA_REPORT, FV_REPORT])

    def test_item2_attests_the_routed_gds(self):
        envelope = json.loads((REPO_ROOT / ITEM2_ATTESTATION).read_text(encoding="utf-8"))
        binding = envelope["provenance"]["input"]
        self.assertEqual(binding["path"], {"path": GDS, "scope": "repo"})
        self.assertEqual([check["check"] for check in envelope["attestation"]["checks"]], list(ITEM2_CHECKS))
        self.assertEqual(binding["content_hash"], "sha256:" + sha256_file(REPO_ROOT / GDS))
        self.assertEqual(self.manifest["evidence"][ITEM2_KEY], {"file": ITEM2_ATTESTATION, "content_hash": binding["content_hash"]})

    def test_layout_rows_cite_the_place_and_route_record(self):
        """Items 3, 4 and 11 cite the committed reports of ``flow/par/``, each
        naming the artifact of that record it ran on."""
        evidence = self.manifest["evidence"]
        self.assertEqual(evidence[ITEM3_KEY]["file"], DRC_REPORT)
        self.assertEqual(evidence[ITEM4_KEY]["file"], LVS_REPORT)
        self.assertEqual([part["file"] for part in evidence[ITEM11_KEY]], [ERC_REPORT, PAR_REPORT, LVS_REPORT])

        def read(rel: str) -> dict:
            return json.loads((REPO_ROOT / rel).read_text(encoding="utf-8"))

        self.assertEqual(read(DRC_REPORT)["file"]["path"], GDS)
        self.assertEqual(read(ERC_REPORT)["file"]["path"], GDS)
        lvs = read(LVS_REPORT)
        self.assertEqual(lvs["layout"]["path"], GATE_SPICE)
        self.assertEqual(lvs["reference"]["path"], AS_BUILT)
        self.assertEqual(read(PAR_REPORT)["netlist"]["path"], NETLIST)

    def test_the_readme_states_the_drc_coverage_gaps_and_the_lvs_limits(self):
        """Item 3's text makes disclosing the deck's gaps the claim's duty,
        and item 4's its warnings and its limits: ``signoff/README.md`` quotes
        the cited envelopes, not a recollection of them."""
        flat = " ".join((REPO_ROOT / "signoff" / "README.md").read_text(encoding="utf-8").split())
        coverage = json.loads((REPO_ROOT / DRC_REPORT).read_text(encoding="utf-8"))["coverage"]
        for field in ("deck_scope", "layers_in_stream_without_rules", "rules_skipped", "unchecked_rules", "unmodeled_rules"):
            self.assertRegex(flat, rf"`{field}` \({len(coverage[field])}\)")
        quoted = [f"`{entry}`" for field in ("deck_scope", "layers_in_stream_without_rules", "rules_skipped") for entry in coverage[field]]
        quoted += [f"`{entry['rule']}`" for entry in coverage["unchecked_rules"]]
        quoted += [entry["description"] for entry in coverage["implant_warnings"]]
        for text in quoted:
            self.assertIn(text, flat, text)
        density = json.loads((REPO_ROOT / PAR_REPORT).read_text(encoding="utf-8"))["coverage"]["density_compliance"]
        self.assertEqual(density["status"], "unsupported")
        self.assertIn(density["reason"], flat)
        lvs = json.loads((REPO_ROOT / LVS_REPORT).read_text(encoding="utf-8"))
        self.assertEqual(lvs["body_verification"]["status"], "unchecked")
        self.assertIn(f"`{lvs['reference']['path']}`", flat)
        self.assertIn("device bodies are not verified", flat)
        for record in lvs["mismatches"]:
            self.assertEqual(record["severity"], "warning")
            self.assertIn(f"`{record['category']}`", flat)

    def test_the_readme_states_the_liveness_cutoffs_each_item5_citation_covers(self):
        """Item 5's two citations are not runs of one configuration: the STA
        report times the netlist at its own cutoffs, and the functional report
        runs the RTL at the bench's.  ``signoff/README.md`` must state, on
        each report's own row, the cutoffs the committed records carry."""
        sta = json.loads((REPO_ROOT / STA_REPORT).read_text(encoding="utf-8"))
        timed = sta["provenance"]["input"]["content_hash"]
        records = {}
        for path in sorted((VERIFICATION_DIR / "records").glob("*.json")):
            record = json.loads(path.read_text(encoding="utf-8"))
            if f"sha256:{record.get('netlist', {}).get('sha256')}" == timed:
                records[path.name] = record
        self.assertTrue(records, f"no gate-level record of the netlist {STA_REPORT} times ({timed})")
        name, record = max(records.items())
        cutoffs = {
            STA_REPORT: record["parameters"]["C_LIVE"],
            FV_REPORT: [int(cutoff) for cutoff in self.fv["environment"]["env"]["TRNG_DIGITAL_C_LIVE"].split(",")],
        }
        readme = (REPO_ROOT / "signoff" / "README.md").read_text(encoding="utf-8")
        self.assertTrue(
            f"verification/records/{name}" in readme,
            f"signoff/README.md does not name the timed netlist's gate-level record {name}",
        )
        for report, per_ring in cutoffs.items():
            rows = [line for line in readme.splitlines() if line.startswith(f"| `{report}` |")]
            self.assertEqual(len(rows), 1, f"{report}: one row of signoff/README.md states its configuration")
            self.assertIn(f"| `({', '.join(map(str, per_ring))})` |", rows[0])

    def test_functional_verification_ran_every_bench_case(self):
        self.assertEqual(
            sorted(test["name"] for test in self.fv["tests"]),
            sorted(smoke.DIGITAL_CASES),
        )
        self.assertTrue(all(test["status"] == "passed" for test in self.fv["tests"]))

    def test_set_digest_sorts_members_by_path(self):
        members = [
            {"path": {"path": "b"}, "content_hash": "sha256:" + "1" * 64},
            {"path": {"path": "a"}, "content_hash": "sha256:" + "2" * 64},
        ]
        lines = f"{'2' * 64}  a\n{'1' * 64}  b\n"
        self.assertEqual(set_digest(members), "sha256:" + hashlib.sha256(lines.encode()).hexdigest())


class NegativeControlTests(unittest.TestCase):
    """Each freshness or schema check must refuse the drift it exists to
    catch, and only that."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        shutil.copytree(
            REPO_ROOT / "flow",
            self.root / "flow",
            ignore=shutil.ignore_patterns("build", ".klt"),
        )
        shutil.copytree(REPO_ROOT / "rtl", self.root / "rtl")
        shutil.copytree(REPO_ROOT / "signoff", self.root / "signoff")
        (self.root / "layout").mkdir()
        shutil.copy(REPO_ROOT / LAYOUT_TOOLCHAIN, self.root / LAYOUT_TOOLCHAIN)
        (self.root / FV_SOURCES[0]).parent.mkdir(parents=True)
        for rel in (FV_SOURCES[0], *SDF_BENCH_INPUTS):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO_ROOT / rel, self.root / rel)
        self.assertEqual(signoff_evidence_problems(self.root), [])

    def problems(self) -> list[str]:
        return signoff_evidence_problems(self.root)

    def restore(self, rel: str) -> None:
        shutil.copyfile(REPO_ROOT / rel, self.root / rel)

    def mutate(self, rel: str, edit: Callable[[dict], None]) -> None:
        self.restore(rel)
        _mutate_json(self.root, rel, edit)

    def append(self, rel: str) -> None:
        self.restore(rel)
        path = self.root / rel
        path.write_bytes(path.read_bytes() + b"\n")

    def assert_names(self, problems: list[str], *needles: str) -> None:
        self.assertTrue(problems, "expected a problem")
        for needle in needles:
            self.assertTrue(any(needle in problem for problem in problems), f"{needle!r} not named in {problems!r}")

    def test_edited_rtl_source_stales_item1(self):
        """Each of the three attested RTL files moves item 1 on its own; the two
        the functional-verification request compiles move that report too."""
        # (RTL file, compiled by the functional-verification request too)
        for rel, in_fv in (
            (RTL_SOURCES[0], True),
            (RTL_SOURCES[1], True),
            (RTL_SOURCES[2], False),
        ):
            with self.subTest(rel=rel):
                for other in RTL_SOURCES:
                    self.restore(other)
                self.append(rel)
                problems = self.problems()
                self.assert_names(problems, f"bound member {rel} content_hash is")
                if in_fv:
                    self.assert_names(problems, "environment.sources[")
                    self.assertEqual(len(problems), 2, problems)
                else:
                    self.assertEqual(len(problems), 1, problems)

    def test_edited_netlist_stales_item1_and_the_sta_and_par_citations(self):
        self.append(NETLIST)
        problems = self.problems()
        self.assertEqual(len(problems), 3, problems)
        self.assert_names(
            problems,
            f"bound member {NETLIST} content_hash is",
            "content_hash over the committed netlist",
            f"{PAR_REPORT}: netlist hash over the committed {NETLIST} is",
        )

    def test_edited_inventory_stales_item1(self):
        for name, edit, needles in (
            (
                "description",
                lambda inventory: inventory.update(description="edited"),
                (),
            ),
            (
                "freshness command",
                lambda inventory: inventory["derived"][0]["check"]["argv"].pop(),
                ("derived[0].check.argv",),
            ),
        ):
            with self.subTest(name=name):
                self.mutate(INVENTORY, edit)
                problems = self.problems()
                self.assert_names(problems, f"bound member {INVENTORY} content_hash is", *needles)

    def test_unpinned_freshness_command_is_refused(self):
        def repin(envelope):
            argv = envelope["attestation"]["checks"][-1]["argv"]
            argv[2] = "git+https://github.com/2AMLogic/klayout-tools@" + "f" * 40

        self.mutate(ATTESTATION, repin)
        self.assert_names(self.problems(), "freshness command interpreter", "derived[0].check.argv")

    def test_failed_or_narrow_attestation_cannot_be_cited(self):
        for name, edit, needle in (
            ("failed", lambda envelope: envelope.update(status="fail"), "status"),
            ("another item", lambda envelope: envelope.update(t1_item=2), "t1_item"),
            (
                "a failed check",
                lambda envelope: envelope["attestation"]["checks"][0].update(passed=False),
                "did not pass",
            ),
            (
                "inventory-only binding",
                lambda envelope: envelope["provenance"]["input"].update(
                    path={"path": INVENTORY, "scope": "repo"}
                ),
                "a set binding",
            ),
            (
                "a source dropped from the checks",
                lambda envelope: envelope["attestation"]["checks"].pop(0),
                "attested sources",
            ),
        ):
            with self.subTest(name=name):
                self.mutate(ATTESTATION, edit)
                self.assert_names(self.problems(), needle)

    def test_edited_bench_stales_the_functional_verification_reports(self):
        self.append(FV_SOURCES[0])
        self.assert_names(
            self.problems(), "environment.sources[0].sha256 is", f"sha256 of {FV_SOURCES[0]}", "bound_files"
        )

    def test_edited_sdf_input_stales_item7(self):
        for rel in (AS_BUILT, SPEF, f"{PAR_ROUTE}/trng_digital.slow_1p08V_125C.sdf", SDF_BENCH_INPUTS[3]):
            with self.subTest(rel=rel):
                self.append(rel)
                self.assert_names(self.problems(), f"bound_files[{rel}]")
                self.restore(rel)

    def test_item7_refuses_an_unannotated_short_or_uncaught_run(self):
        slow = f"{PAR_DIR}/sdf-sim-slow.json"
        for name, file, edit, needle in (
            ("unannotated", slow, lambda d: d["environment"].update(sdf=None), "environment.sdf.annotated"),
            ("case dropped", slow, lambda d: d["tests"].pop(), "cases run and their statuses"),
            (
                "control passed",
                SDF_RECORD,
                lambda d: [c.update(failed=[]) for c in d["checks"]],
                "control failed no case",
            ),
        ):
            with self.subTest(name=name):
                self.mutate(file, edit)
                self.assert_names(self.problems(), needle)
                self.restore(file)

    def test_edited_request_drifts_the_functional_verification_report(self):
        for name, edit, needles in (
            ("seed", lambda request: request["options"].update(random_seed=30), ("provenance.request_sha256",)),
            (
                "parameter set",
                lambda request: request["parameters"].update(N=4),
                ("provenance.request_sha256", f"{FV_REQUEST}: parameters"),
            ),
        ):
            with self.subTest(name=name):
                self.mutate(FV_REQUEST, edit)
                self.assert_names(self.problems(), *needles)

    def test_manifest_pin_must_equal_each_envelope_hash(self):
        """A moved pin is refused for every citation, the four layout rows'
        included: the grader would compare it with the envelope's own record
        and say `met` only when they agree."""
        zeros = "sha256:" + "0" * 64
        committed = json.loads((REPO_ROOT / MANIFEST).read_text(encoding="utf-8"))
        for key in CITED_KEYS:
            for index in range(len(_citations(committed["evidence"][key]))):
                with self.subTest(key=key, index=index):

                    def move(manifest, key=key, index=index):
                        _citations(manifest["evidence"][key])[index]["content_hash"] = zeros

                    self.mutate(MANIFEST, move)
                    problems = self.problems()
                    self.assertEqual(len(problems), 1, problems)
                    self.assert_names(problems, "content_hash pinned by the manifest")

    def test_unrelated_analog_or_bare_evidence_key_is_refused(self):
        for key in ("5", "10", "1.analog", "5.analog"):
            with self.subTest(key=key):
                self.restore(MANIFEST)
                self.mutate(MANIFEST, lambda manifest, key=key: manifest["evidence"].update({key: STA_REPORT}))
                self.assert_names(self.problems(), f"unsupported evidence key {key!r}")

    def test_missing_or_one_sided_partition_boundary_is_refused(self):
        for name, edit in (
            ("missing", lambda manifest: manifest.pop("partition_boundary")),
            ("blank", lambda manifest: manifest["partition_boundary"].update(digital=" ")),
            ("one side", lambda manifest: manifest["partition_boundary"].pop("analog")),
        ):
            with self.subTest(name=name):
                self.mutate(MANIFEST, edit)
                self.assert_names(self.problems(), "partition_boundary is")

    def test_failed_empty_or_short_functional_verification_run_is_refused(self):
        def fail_one(report):
            report["tests"][-1].update(status="failed")
            report.update(passed_count=12, failed_count=1, status="fail")

        for name, edit, needle in (
            ("a failed test", fail_one, "is failed"),
            ("no pass", lambda report: report.update(passed_count=0), "at least one pass"),
            ("status fail", lambda report: report.update(status="fail"), "status"),
            ("count disagrees", lambda report: report.update(test_count=14), "passed + failed + skipped"),
            ("boolean count", lambda report: report.update(passed_count=True), "passed_count is True"),
            (
                "a case missing",
                lambda report: report.update(tests=report["tests"][1:], test_count=12, passed_count=12),
                "cases run",
            ),
            (
                "another parameter set",
                lambda report: report["environment"]["parameters"].update(N=4),
                "environment.parameters",
            ),
            (
                "other cutoffs",
                lambda report: report["environment"]["env"].update(TRNG_DIGITAL_C_LIVE="1076,1076,1076"),
                "TRNG_DIGITAL_C_LIVE",
            ),
            ("another engine", lambda report: report["environment"].update(engine="verilator"), "environment.engine"),
        ):
            with self.subTest(name=name):
                self.mutate(FV_REPORT, edit)
                self.assert_names(self.problems(), needle)

    def test_sta_citation_must_close_at_every_corner(self):
        for name, edit, needle in (
            (
                "negative setup slack",
                lambda report: report["corners"][0].update(worst_slack_ns=-0.1),
                "worst_slack_ns",
            ),
            (
                "unconstrained corner",
                lambda report: report["corners"][1].update(timing_status="unconstrained"),
                "timing_status",
            ),
            (
                "negative hold slack",
                lambda report: report["corners"][2].update(worst_hold_slack_ns=-0.01),
                "worst_hold_slack_ns",
            ),
            ("failed status", lambda report: report.update(status="error"), "status"),
            ("no corners", lambda report: report.update(corners=[]), "corners is"),
        ):
            with self.subTest(name=name):
                self.mutate(STA_REPORT, edit)
                self.assert_names(self.problems(), needle)

    def test_item5_needs_both_kinds(self):
        for drop, kind in ((STA_REPORT, "sta"), (FV_REPORT, "functional-verification")):
            with self.subTest(drop=drop):
                self.restore(MANIFEST)
                self.mutate(
                    MANIFEST,
                    lambda manifest, drop=drop: manifest["evidence"].update(
                        {ITEM5_KEY: [c for c in manifest["evidence"][ITEM5_KEY] if c["file"] != drop]}
                    ),
                )
                self.assert_names(self.problems(), f"no {kind} citation")

    def test_edited_gds_stales_items_2_3_and_11(self):
        """A changed byte of the routed stream moves every citation that
        hashes it: the attestation, the DRC report and item 11's ERC part."""
        self.append(GDS)
        problems = self.problems()
        self.assertEqual(len(problems), 3, problems)
        self.assert_names(problems, f"{ITEM2_ATTESTATION}: provenance.input.path hash over the committed {GDS} is")
        self.assert_names(problems, f"{DRC_REPORT}: file hash over the committed {GDS} is")
        self.assert_names(problems, f"{ERC_REPORT}: file hash over the committed {GDS} is")

    def test_edited_lvs_input_stales_items_4_and_11(self):
        """Each input of the LVS compare, the gate-level netlist the manifest
        pin hashes and the as-built reference the report names, moves item 4
        and item 11's LVS part. The reference is also the netlist item 7
        simulates."""
        for rel, needles in (
            (GATE_SPICE, ("layout hash over the committed", "environment.layout_sha256")),
            (AS_BUILT, ("reference hash over the committed", f"sha256 of {AS_BUILT}", f"bound_files[{AS_BUILT}]")),
        ):
            with self.subTest(rel=rel):
                self.restore(GATE_SPICE)
                self.restore(AS_BUILT)
                self.append(rel)
                problems = self.problems()
                # Item 7's problems are the SDF run's own binding of the reference.
                layout = [problem for problem in problems if "sdf-" not in problem]
                self.assertEqual(len(layout), 4 if rel == GATE_SPICE else 2, problems)
                self.assert_names(problems, *needles)

    def test_changed_cited_report_is_a_problem(self):
        """A cited report that is no longer the one the place-and-route record
        bound, or that no longer passes, is refused; the manifest grade
        compares its pin with the envelope's own record and says `met`."""
        self.append(DRC_REPORT)
        problems = self.problems()
        self.assertEqual(len(problems), 1, problems)
        self.assert_names(problems, f"{DRC_REPORT}: sha256 bound by {PAR_RECORD} is")
        for name, rel, edit, needle in (
            ("DRC violations", DRC_REPORT, lambda d: d.update(status="violations"), f"{DRC_REPORT}: drc: status"),
            ("LVS mismatch", LVS_REPORT, lambda d: d.update(status="mismatch"), f"{LVS_REPORT}: lvs: status"),
            (
                "LVS power mismatch",
                LVS_REPORT,
                lambda d: d["power_connectivity"].update(status="mismatch"),
                f"{LVS_REPORT}: lvs: power_connectivity.status",
            ),
            (
                "ERC finding",
                ERC_REPORT,
                lambda d: d.update(erc_status="violations", erc_finding_count=1),
                f"{ERC_REPORT}: erc: erc_status",
            ),
            ("no PDN", PAR_REPORT, lambda d: d["power"].update(pdn=False), f"{PAR_REPORT}: par: power.pdn"),
        ):
            with self.subTest(name=name):
                self.mutate(rel, edit)
                self.assert_names(self.problems(), needle)

    def test_item11_needs_all_three_parts(self):
        for drop, kind in ((ERC_REPORT, "erc"), (PAR_REPORT, "place-and-route"), (LVS_REPORT, "lvs")):
            with self.subTest(drop=drop):
                self.restore(MANIFEST)
                self.mutate(
                    MANIFEST,
                    lambda manifest, drop=drop: manifest["evidence"].update(
                        {ITEM11_KEY: [c for c in manifest["evidence"][ITEM11_KEY] if c["file"] != drop]}
                    ),
                )
                problems = self.problems()
                self.assertEqual(len(problems), 1, problems)
                self.assert_names(problems, f"no {kind} part")

    def test_item11_refuses_a_part_of_another_kind_or_two_of_one_kind(self):
        self.restore(MANIFEST)
        self.mutate(MANIFEST, lambda manifest: manifest["evidence"][ITEM11_KEY][1].update(file=DRC_REPORT))
        self.assert_names(self.problems(), "a klt drc envelope, which item 11 does not accept")
        self.mutate(
            MANIFEST,
            lambda manifest: manifest["evidence"][ITEM11_KEY].insert(1, dict(manifest["evidence"][ITEM11_KEY][0])),
        )
        self.assert_names(self.problems(), "cites two erc envelopes")

    def test_erc_spec_stackup_must_cover_the_pdn_straps(self):
        """The spec is re-pinned to the edited file, so the refusal is the
        grader's own rule and not the spec's content hash."""
        self.restore(ERC_SPEC)
        self.restore(ERC_REPORT)
        spec = json.loads((self.root / ERC_SPEC).read_text(encoding="utf-8"))
        spec["stackup"] = [entry for entry in spec["stackup"] if entry["name"] != "TopMetal2"]
        (self.root / ERC_SPEC).write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
        digest = "sha256:" + sha256_file(self.root / ERC_SPEC)

        def repin(erc):
            erc["provenance"]["spec"]["content_hash"] = digest

        self.mutate(ERC_REPORT, repin)
        self.assert_names(self.problems(), "stackup does not cover the straps ['TopMetal2']")

    def test_item2_stream_must_be_the_one_the_physical_rows_ran_on(self):
        """A self-consistent attestation of another stream is refused while
        the DRC and ERC rows cite reports that ran on the routed GDS."""
        other = f"{PAR_ROUTE}/other.gds"
        shutil.copyfile(self.root / GDS, self.root / other)
        with (self.root / other).open("ab") as handle:
            handle.write(b"\0\0")
        digest = "sha256:" + sha256_file(self.root / other)

        def rebind(envelope):
            envelope["provenance"]["input"]["path"]["path"] = other
            envelope["provenance"]["input"]["content_hash"] = digest
            envelope["source"] = other
            envelope["attestation"]["checks"][0]["content_hash"] = digest

        self.mutate(ITEM2_ATTESTATION, rebind)
        self.mutate(MANIFEST, lambda manifest: manifest["evidence"][ITEM2_KEY].update(content_hash=digest))
        problems = self.problems()
        self.assertEqual(len(problems), 1, problems)
        self.assert_names(problems, f"{ITEM2_KEY} attests")

    def test_unpinned_citation_is_refused(self):
        self.mutate(MANIFEST, lambda manifest: _cite(manifest, ITEM1_KEY).pop("content_hash"))
        self.assert_names(self.problems(), "content_hash is None, not a sha256: digest")

    def test_tool_pin_bumped_without_reminting_the_evidence_is_refused(self):
        def bump(toolchain):
            toolchain["klt_last_verified_commit"] = "f" * 40
            toolchain["klt_install"] = toolchain["klt_install"].rsplit("@", 1)[0] + "@" + "f" * 40

        self.mutate(LAYOUT_TOOLCHAIN, bump)
        problems = self.problems()
        self.assert_names(problems, "provenance.klt_git_commit", "freshness command interpreter")

    def test_missing_file_is_a_problem_not_a_skip(self):
        for rel in (FV_REPORT, FV_REQUEST, ATTESTATION, INVENTORY, ITEM2_ATTESTATION, DRC_REPORT, LVS_REPORT, ERC_REPORT, PAR_REPORT):
            with self.subTest(rel=rel):
                (self.root / rel).unlink()
                self.assert_names(self.problems(), f"{rel}: cannot read")
                self.restore(rel)


if __name__ == "__main__":
    unittest.main()

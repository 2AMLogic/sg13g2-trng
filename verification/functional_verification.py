#!/usr/bin/env python3
"""Run the digital RTL bench through the pinned ``klt functional-verification``.

``flow/functional-verification-request.json`` runs the existing digital bench
-- ``verification/digital/trng_digital_bench.v`` over ``rtl/trng_digital.v``
and ``rtl/trng_conditioner.v``, driven by ``test_digital.py`` -- as a ``klt
functional-verification`` request, so its per-test verdicts come back as a
``klt`` JSON envelope that ``klt signoff --manifest`` cites for T1 item 5
(digital) beside the STA report (``signoff/README.md``).  The bench is
unmodified: this is the ``digital`` parameter set and the same long random
stream ``verification/smoke.py`` runs.

The request cannot run on its own from a fresh checkout, because the bench
reads its long random stream from a vector file that only a runner writes and
appends to a detection record.  This runner does what the smoke runner does
for the same bench, then hands the build and the run to the pinned ``klt``
(``layout/toolchain.json``), with cocotb from the pin's own
``functional-verification`` extra and never the ``klt`` on ``PATH``:

* writes ``samples.hex`` into the request's artifact directory -- the
  simulator's working directory -- and removes the stale transfer log and
  detection record beside it;
* runs ``klt functional-verification flow/functional-verification-request.json``
  from the repository root and requires every case of the bench to pass;
* runs the negative control: the same request with ``--base-dir`` on a
  scratch tree whose ``rtl/trng_digital.v`` carries the smoke bench's
  ``retrip_off_by_one`` fault, which must fail exactly
  ``test_retrip_on_the_last_rerun_sample_latches_fault`` at its own
  ``retrip_last_sample`` assertion.  A compile error, a crash, a short run or
  a failure elsewhere is not a detection.

``--write-report`` also writes a passing run's envelope to
``flow/functional-verification-report.json`` and never writes anything else:
a failed run leaves the committed record untouched.  Exit 0 when the bench
passed and the control was caught, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import smoke  # noqa: E402

REQUEST = "flow/functional-verification-request.json"
REPORT = "flow/functional-verification-report.json"
LAYOUT_TOOLCHAIN = "layout/toolchain.json"
#: The request's own directory, which ``klt`` resolves the request's paths
#: against and places the artifact directory beside.
REQUEST_DIR = Path(REQUEST).parent
#: ``klt functional-verification``'s default artifact directory: the
#: simulator's working directory, where the bench reads its vector file and
#: writes its transfer log and detection record.
ARTIFACTS = Path(".klt") / "functional-verification"
VECTORS = "samples.hex"
TRANSFER_LOG = "transfers.txt"
DETECTIONS = "detections.jsonl"
#: The parameter set the request elaborates: the smoke bench's design point,
#: whose long random stream is the vector file.
CONFIG = smoke.DIGITAL_CONFIGS["digital"]
DUT = "rtl/trng_digital.v"
CONTROL = "retrip_off_by_one"
#: What the control's scratch tree needs beside the planted DUT: the request's
#: other source, the bench module and the models it is checked against.
CONTROL_TREE = (
    "rtl/trng_conditioner.v",
    "verification/digital/trng_digital_bench.v",
    "verification/digital/test_digital.py",
    "verification/digital/digital_cases.py",
    "verification/digital_model.py",
    "verification/conditioner_model.py",
    "verification/health_model.py",
)
KLT_EXTRA = "functional-verification"
BUILD_PARENT = HERE / "_build"
EXIT_PASS, EXIT_FAIL = 0, 1
#: ``klt functional-verification``: it ran, and at least one test failed.
EXIT_FAILED_TESTS = 3
STDERR_TAIL = 2000


def klt_install(root: Path = REPO_ROOT) -> str:
    """The exact ``klt_install`` reference pinned in ``layout/toolchain.json``."""
    try:
        pins = json.loads((root / LAYOUT_TOOLCHAIN).read_text(encoding="utf-8"))
        pin = pins["klt_install"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"{LAYOUT_TOOLCHAIN}: klt_install is unreadable: {exc}") from exc
    if not isinstance(pin, str) or not pin.strip():
        raise ValueError(f"{LAYOUT_TOOLCHAIN}: klt_install must be a non-empty string, got {pin!r}")
    return pin


def klt_argv(pin: str, *arguments: str) -> list[str]:
    """The pinned ``klt`` with cocotb from its own extra: the same
    ``uvx --from`` invocation ``sim/harness/signoff_check.py`` grades with."""
    return ["uvx", "--from", f"klayout-tools[{KLT_EXTRA}] @ {pin}", "klt", *arguments]


def stage(base_dir: Path) -> int:
    """Write the vector file the request names into ``base_dir``'s artifact
    directory and remove the stale transfer log and detection record beside
    it.  Returns the word count, which the bench checks against the stream it
    regenerates."""
    artifacts = base_dir / ARTIFACTS
    artifacts.mkdir(parents=True, exist_ok=True)
    words = smoke.write_digital_vectors(artifacts / VECTORS, CONFIG)
    for stale in (TRANSFER_LOG, DETECTIONS):
        (artifacts / stale).unlink(missing_ok=True)
    return words


def run_klt(
    argv: list[str], cwd: Path, run: Callable[..., subprocess.CompletedProcess]
) -> tuple[int, dict | None, str]:
    """Run the pinned ``klt``; return its exit status, its JSON report (``None``
    when it wrote none) and its stderr.

    ``PYTHONPATH`` is withheld: the pinned ``klt`` runs in its own isolated
    environment, and a foreign ``PYTHONPATH`` entry can shadow its
    dependencies or hand its simulator another interpreter's cocotb
    (klayout-tools ``docs/cli/functional-verification.md``, "Unusable-
    environment symptoms").
    """
    env = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}
    done = run(argv, cwd=cwd, env=env, capture_output=True, text=True)
    stdout = done.stdout or ""
    try:
        report = json.loads(stdout) if stdout.strip() else None
    except ValueError:
        report = None
    if not isinstance(report, dict):
        report = None
    return done.returncode, report, (done.stderr or "").strip()


def bench_check(exit_status: int, report: dict | None, stderr: str) -> dict:
    """The check entry for the bench: ``klt`` exited 0 on a report whose own
    counts agree and in which every case of the bench passed."""
    name = "functional_verification_bench"
    if exit_status != 0 or report is None:
        return {
            "name": name,
            "pass": False,
            "detail": f"klt functional-verification exit {exit_status} with no passing report: {stderr[:STDERR_TAIL]}",
        }
    tests = report.get("tests") if isinstance(report.get("tests"), list) else []
    names = [test.get("name") for test in tests if isinstance(test, dict)]
    missing = sorted(smoke.DIGITAL_CASES.difference(names))
    not_passed = sorted(
        str(test.get("name")) for test in tests if not isinstance(test, dict) or test.get("status") != "passed"
    )
    counts = [report.get(field) for field in ("test_count", "passed_count", "failed_count", "skipped_count")]
    counts_agree = all(isinstance(count, int) and not isinstance(count, bool) for count in counts) and (
        counts[1] + counts[2] + counts[3] == counts[0] == len(tests)
    )
    ok = report.get("status") == "pass" and counts_agree and not missing and not not_passed and counts[1] > 0
    details = [f"{report.get('passed_count')}/{report.get('test_count')} cocotb tests passed"]
    if report.get("status") != "pass":
        details.append(f"klt status {report.get('status')!r}")
    if not counts_agree:
        details.append(f"counts {counts} do not agree with the {len(tests)} tests listed")
    if missing:
        details.append(f"missing bench cases: {', '.join(missing)}")
    if not_passed:
        details.append(f"not passed: {', '.join(not_passed)}")
    return {"name": name, "pass": ok, "detail": "; ".join(details)}


def control_check(exit_status: int, report: dict | None, detections: list[dict]) -> dict:
    """The check entry for the planted-fault control: ``klt`` exited 3 on a
    report in which exactly the planted fault's case failed, and the bench's
    detection record names that case at the fault's own assertion."""
    planted = smoke.DIGITAL_PLANTED_FAULTS[CONTROL]
    name = "functional_verification_negative_control"
    tests = report.get("tests") if isinstance(report, dict) and isinstance(report.get("tests"), list) else []
    ran = {test.get("name") for test in tests if isinstance(test, dict)}
    failed = [test.get("name") for test in tests if isinstance(test, dict) and test.get("status") != "passed"]
    ran_all = len(tests) == len(smoke.DIGITAL_CASES) and smoke.DIGITAL_CASES <= ran
    detected = any(
        record.get("case") == planted.case and record.get("check") == planted.check for record in detections
    )
    ok = (
        exit_status == EXIT_FAILED_TESTS
        and isinstance(report, dict)
        and report.get("status") == "fail"
        and ran_all
        and failed == [planted.case]
        and detected
    )
    if ok:
        detail = f"{CONTROL}: {planted.case} failed at {planted.check}"
    else:
        detail = (
            f"{CONTROL}: NOT caught (exit {exit_status}, "
            f"{failed or 'no'} failed of {len(tests)} cases; "
            f"assertions recorded: {', '.join(sorted({str(record.get('check')) for record in detections})) or 'none'})"
        )
    return {"name": name, "pass": ok, "detail": detail}


def _allocate_build_dir(build_dir: Path | None) -> Path:
    parent = Path(build_dir or BUILD_PARENT)
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="functional-verification-", dir=parent))


def stage_control(root: Path, scratch: Path) -> Path:
    """Build the control's tree under ``scratch``: the files the bench needs
    around a DUT with the planted fault, and the vector file in the artifact
    directory the request will run in.  Returns that request directory, which
    stands where ``flow/`` does in the repository."""
    tree = scratch / "tree"
    for rel in CONTROL_TREE:
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(root / rel, tree / rel)
    (tree / DUT).parent.mkdir(parents=True, exist_ok=True)
    (tree / DUT).write_text(
        smoke.plant_fault((root / DUT).read_text(encoding="utf-8"), CONTROL, smoke.DIGITAL_PLANTED_FAULTS),
        encoding="utf-8",
    )
    base_dir = tree / REQUEST_DIR
    stage(base_dir)
    return base_dir


def detections(base_dir: Path) -> list[dict]:
    """The bench's detection records under ``base_dir``, in the order written."""
    path = base_dir / ARTIFACTS / DETECTIONS
    records = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return records
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def write_envelope(envelope: dict | None, path: Path) -> bool:
    """Write ``envelope`` to ``path`` unless its bytes are already there;
    returns whether the file changed."""
    text = json.dumps(envelope, indent=2) + "\n"
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except OSError:
        pass
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)
    return True


def run_functional_verification(
    build_dir: Path | None = None,
    *,
    root: Path = REPO_ROOT,
    write_report: bool = False,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict:
    """Stage and run the bench and its control; ``status`` is ``pass`` or
    ``fail``.  ``run`` replaces ``klt`` (it receives an argv, ``cwd`` and
    ``env`` and returns a ``subprocess.CompletedProcess``)."""
    report: dict = {
        "status": "fail",
        "exit": EXIT_FAIL,
        "checks": [],
        "bench": None,
        "control": None,
    }
    try:
        pin = klt_install(root)
    except (OSError, ValueError) as exc:
        report["checks"].append({"name": "pinned_klt", "pass": False, "detail": str(exc)})
        return report
    report["klt_install"] = pin
    stage(root / REQUEST_DIR)
    bench_exit, bench, bench_stderr = run_klt(
        klt_argv(pin, "functional-verification", REQUEST, "--format", "json"), root, run
    )
    report["bench"], report["bench_exit"] = bench, bench_exit
    report["checks"].append(bench_check(bench_exit, bench, bench_stderr))

    base_dir = stage_control(root, _allocate_build_dir(build_dir))
    control_exit, control, _ = run_klt(
        klt_argv(
            pin,
            "functional-verification",
            REQUEST,
            "--base-dir",
            str(base_dir),
            "--format",
            "json",
        ),
        root,
        run,
    )
    report["control"], report["control_exit"] = control, control_exit
    report["checks"].append(control_check(control_exit, control, detections(base_dir)))

    ok = all(check["pass"] for check in report["checks"])
    report["status"] = "pass" if ok else "fail"
    report["exit"] = EXIT_PASS if ok else EXIT_FAIL
    if ok and write_report:
        report["report_written"] = write_envelope(bench, root / REPORT)
    return report


def format_report(report: dict) -> str:
    lines = ["== sg13g2-trng digital bench through the pinned klt functional-verification =="]
    if "klt_install" in report:
        lines.append(f"klt: {report['klt_install']}")
    for check in report["checks"]:
        lines.append(f"  {'PASS' if check['pass'] else 'FAIL'}  {check['name']}: {check['detail']}")
    lines.append(f"RESULT: {report['status'].upper()}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 verification/functional_verification.py",
        description=(
            "Run the digital RTL bench through the pinned klt functional-verification, "
            "with its planted-fault negative control."
        ),
    )
    parser.add_argument(
        "--build-dir",
        default=None,
        help="parent for the control's scratch tree (default: verification/_build)",
    )
    parser.add_argument(
        "--write-report",
        action="store_true",
        help=f"also write a passing run's envelope to {REPORT}",
    )
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args(argv)
    report = run_functional_verification(args.build_dir, write_report=args.write_report)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_report(report))
    return report["exit"]


if __name__ == "__main__":
    sys.exit(main())

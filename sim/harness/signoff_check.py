"""Grade the block manifest with the pinned ``klt signoff`` and judge the result.

BLOCK-SPECIFIC. ``klt signoff --manifest`` renders a block's T1-T4
evidence-tier report from ``signoff/block-manifest.json``. Its exit status
is part of the contract (klayout-tools ``docs/cli/signoff.md``, "Exit codes
and errors"::

    0    every rendered T1 item is met: the report says ``tier: "T1"``
    1    the manifest is unreadable, not a JSON object, has no valid
         ``kind``, or its ``evidence`` is not a JSON object; no report
    2    usage error
    3    rendered, but at least one T1 item is unmet: ``tier: null``

Exit 3 is the honest state of a block that is not at T1 yet, so a gate
must not read it as a failed render -- and must not fold every nonzero
exit into success either. :func:`check` installs the exact ``klt_install``
reference pinned in ``layout/toolchain.json`` through ``uvx``, runs the
grader from the repository root (relative evidence paths resolve against
the working directory), and accepts only an exit status and a report that
agree with each other.

The grader is run through the ``run`` callable so
:mod:`tests.test_signoff_check` can pin the exit-code contract without the
pinned install. ``--expect-rejected`` inverts the gate for a manifest the
grader must refuse, which is how CI proves the gate has teeth.

    python3 -m harness.signoff_check
    python3 -m harness.signoff_check --manifest FILE --expect-rejected
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from .strict_json import loads_strict

HARNESS_DIR = Path(__file__).resolve().parent
REPO_ROOT = HARNESS_DIR.parent.parent
TOOLCHAIN = Path("layout/toolchain.json")
MANIFEST = Path("signoff/block-manifest.json")

EXIT_T1 = 0
EXIT_INVALID_MANIFEST = 1
EXIT_BELOW_T1 = 3
RENDER_EXITS = (EXIT_T1, EXIT_BELOW_T1)
BLOCK_KINDS = ("analog", "digital", "mixed-signal")
REPORT_SCHEMA_VERSION = 1
SATISFIED = ("met", "not_applicable")
ROW_STATUSES = ("met", "unmet", "not_applicable", "met_by_composition")
# The pinned grader's wording for an ``evidence`` field that is not an object:
# "block manifest 'evidence' must be a JSON object, got list". The quoted
# field name is part of the match so a root-array manifest, another field
# (``'disclosed_evidence'``) or a file name containing "evidence" cannot pass.
EVIDENCE_TYPE_DIAGNOSTIC = re.compile(
    r"'evidence' must be a JSON object, got (?:list|array)"
)
RUNNER = "uvx"


class SignoffCheckError(RuntimeError):
    """The grader could not be run, so nothing was graded."""


def read_klt_install(toolchain: Path) -> str:
    """The exact ``klt_install`` reference pinned in ``toolchain``.

    Raises :class:`SignoffCheckError` when the pin cannot be read, so a
    missing or malformed pin never falls back to whatever ``klt`` is on
    ``PATH``.
    """
    try:
        pins = loads_strict(toolchain.read_text(encoding="utf-8"))
        pin = pins["klt_install"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SignoffCheckError(
            f"{toolchain}: klt_install is unreadable: {exc}"
        ) from exc
    if not isinstance(pin, str) or not pin.strip():
        raise SignoffCheckError(
            f"{toolchain}: klt_install must be a non-empty string, got {pin!r}"
        )
    return pin


def grader_argv(klt_install: str, manifest: Path) -> list[str]:
    """The command that renders ``manifest`` with the pinned grader."""
    return [
        RUNNER,
        "--from",
        klt_install,
        "klt",
        "signoff",
        "--manifest",
        str(manifest),
        "--format",
        "json",
    ]


def grade(
    klt_install: str, manifest: Path, run: Callable[..., subprocess.CompletedProcess]
) -> tuple[int, str, str]:
    """Render ``manifest``; return the grader's exit status, stdout and stderr."""
    try:
        done = run(
            grader_argv(klt_install, manifest),
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise SignoffCheckError(f"cannot run {RUNNER}: {exc}") from exc
    return done.returncode, done.stdout, done.stderr


def _is_int(value: object) -> bool:
    """A JSON integer; ``bool`` is an ``int`` subclass in Python but not a count."""
    return isinstance(value, int) and not isinstance(value, bool)


def report_problems(report: object, exit_status: int) -> list[str]:
    """Why ``report`` is not a valid tier report for ``exit_status``.

    A valid report is an object in the documented shape whose ``tier``
    follows from its own T1 rows (``"T1"`` only when every row is met or
    ``not_applicable``) and from the exit status: 0 goes with ``"T1"``,
    3 with ``null``.
    """
    if not isinstance(report, dict):
        return [f"tier report is a JSON {type(report).__name__}, not an object"]
    if "error" in report:
        return [
            f"grader returned an error envelope instead of a report: {report['error']}"
        ]
    problems = []
    version = report.get("schema_version")
    if not _is_int(version) or version != REPORT_SCHEMA_VERSION:
        problems.append(
            f"tier report schema_version {report.get('schema_version')!r} "
            f"is not {REPORT_SCHEMA_VERSION}"
        )
    if report.get("kind") not in BLOCK_KINDS:
        problems.append(
            f"tier report kind {report.get('kind')!r} is not one of {', '.join(BLOCK_KINDS)}"
        )
    items = report.get("items")
    if not isinstance(items, list) or not items:
        return problems + ["tier report has no items[]"]
    bad_rows = [
        index
        for index, row in enumerate(items)
        if not isinstance(row, dict) or not isinstance(row.get("tier"), str)
    ]
    if bad_rows:
        problems.append(f"items[{bad_rows[0]}] is not an object with a string tier")
    t1 = [row for row in items if isinstance(row, dict) and row.get("tier") == "T1"]
    for index, row in enumerate(items):
        if isinstance(row, dict) and row.get("status") not in ROW_STATUSES:
            problems.append(
                f"items[{index}] {row.get('tier')!r} row status {row.get('status')!r} "
                f"is not one of {', '.join(ROW_STATUSES)}"
            )
    if not t1:
        problems.append("tier report has no T1 rows")
    count = report.get("t1_item_count")
    if not _is_int(count) or count != len(t1):
        problems.append(
            f"t1_item_count {report.get('t1_item_count')!r} does not match the "
            f"{len(t1)} T1 rows in items[]"
        )
    met = sum(row.get("status") == "met" for row in t1)
    met_count = report.get("t1_met_count")
    if not _is_int(met_count) or met_count != met:
        problems.append(
            f"t1_met_count {report.get('t1_met_count')!r} does not match the "
            f"{met} met T1 rows in items[]"
        )
    unmet = sum(row.get("status") not in SATISFIED for row in t1)
    if "tier" not in report:
        problems.append("tier report has no tier verdict")
    tier = report.get("tier")
    if tier != ("T1" if t1 and unmet == 0 else None):
        problems.append(
            f"tier {tier!r} disagrees with items[] ({unmet} of {len(t1)} T1 rows unmet)"
        )
    if exit_status == EXIT_T1 and tier != "T1":
        problems.append(f'grader exit 0 but the report\'s tier is {tier!r}, not "T1"')
    if exit_status == EXIT_BELOW_T1 and tier is not None:
        problems.append(f"grader exit 3 but the report's tier is {tier!r}, not null")
    return problems


def _verdict(status: int, report: dict) -> str:
    """One line summarizing a report that passed :func:`report_problems`."""
    verdict = (
        f"signoff: exit {status}, tier {json.dumps(report.get('tier'))}, "
        f"{report.get('t1_met_count')}/{report.get('t1_item_count')} T1 items met"
    )
    reasons = report.get("unmet_reason_counts") or {}
    if reasons:
        counted = ", ".join(f"{reason}: {count}" for reason, count in reasons.items())
        verdict += f" ({counted})"
    return verdict


def _detail(stderr: str) -> str:
    """The grader's complaint: the message inside a JSON error envelope, else the raw text."""
    text = stderr.strip()
    try:
        message = json.loads(text)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return text
    return str(message)


def _is_evidence_type_error(detail: str) -> bool:
    """Does the grader's complaint say the manifest's ``evidence`` has the wrong type?

    An unrelated exit 1 (a missing file, bad JSON, a bad ``kind``) must not
    satisfy the negative control, so the diagnostic is part of the check.
    """
    return EVIDENCE_TYPE_DIAGNOSTIC.search(detail) is not None


def _evaluate(
    manifest: Path,
    toolchain: Path,
    expect_rejected: bool,
    run: Callable[..., subprocess.CompletedProcess],
) -> tuple[list[str], str]:
    try:
        status, stdout, stderr = grade(read_klt_install(toolchain), manifest, run)
    except SignoffCheckError as exc:
        return [str(exc)], ""
    if expect_rejected:
        detail = _detail(stderr)
        if (
            status == EXIT_INVALID_MANIFEST
            and not stdout.strip()
            and _is_evidence_type_error(detail)
        ):
            return (
                [],
                f"signoff: rejected as expected (exit 1, no report): {detail}",
            )
        return [
            (
                f"expected the grader to reject {manifest} with exit 1, no report and "
                f"a diagnostic that its evidence is not a JSON object, "
                f"got exit {status}: {detail}"
            )
        ], ""
    if status not in RENDER_EXITS:
        return [
            f"grader exit {status} where 0 (tier T1) or 3 (below T1) was expected: {_detail(stderr)}"
        ], ""
    try:
        report = loads_strict(stdout)
    except ValueError as exc:
        return [f"grader exit {status} but stdout is not a JSON report: {exc}"], ""
    problems = report_problems(report, status)
    return problems, "" if problems else _verdict(status, report)


def check(
    manifest: Path,
    toolchain: Path,
    *,
    expect_rejected: bool = False,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> list[str]:
    """Problems with grading ``manifest`` (empty list means the gate passes).

    With ``expect_rejected`` the gate passes only when the grader refuses
    the manifest with exit 1 and prints no report.
    """
    return _evaluate(manifest, toolchain, expect_rejected, run)[0]


def main(
    argv: list[str] | None = None,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> int:
    """Run the gate; 0 when it passes, 1 when it fails."""
    parser = argparse.ArgumentParser(
        prog="harness.signoff_check",
        description="Grade the block manifest with the pinned klt signoff build.",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=REPO_ROOT / MANIFEST,
        help="block manifest to grade",
    )
    parser.add_argument(
        "--toolchain",
        type=Path,
        default=REPO_ROOT / TOOLCHAIN,
        help="file holding the klt_install pin",
    )
    parser.add_argument(
        "--expect-rejected",
        action="store_true",
        help="pass only when the grader refuses the manifest with exit 1 and no report",
    )
    args = parser.parse_args(argv)
    # The grader runs from REPO_ROOT, so a relative path must be fixed first.
    manifest = args.manifest.resolve()
    problems, verdict = _evaluate(manifest, args.toolchain, args.expect_rejected, run)
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    if problems:
        return 1
    print(verdict)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

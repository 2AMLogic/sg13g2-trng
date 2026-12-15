"""Repo hygiene: the checks CI runs over the tracked tree itself.

BLOCK-SPECIFIC. Nothing here simulates or grades a design. The checks keep
the repository a trustworthy surface for a reader or a tool that does not
open the sources:

- the ``README.md`` status fence (``Area (measured, post-layout):`` then
  ``Design stage:``) holds exactly one ladder token and an area that is
  either the literal ``not yet measured`` or a number with units;
- no tracked, repo-owned file still carries an unfilled ``<!-- FILL:``
  placeholder from the scaffold;
- every JSON file CI reads (``layout/toolchain.json``, ``signoff/*.json``
  and ``flow/*.json`` when present) parses, decoded through
  :func:`harness.strict_json.loads_strict` for the same reason the
  harness's own inputs are: the stdlib decoder would otherwise keep only
  the last of two identical keys, so a file could read two ways, and
  would accept bare ``NaN``/``Infinity`` that ``JSON.parse`` rejects.

Each check is a function returning a list of problem strings (empty means
clean), so :mod:`tests.test_repo_hygiene` can pin each refusal against a
temporary directory. :func:`main` wires them into a command::

    python3 -m harness.repo_hygiene
    python3 -m harness.repo_hygiene --json FILE...

The second form runs only the JSON syntax check on the named files, which
is how CI shows that a manifest the pinned ``klt signoff`` rejects is never
rejected for its syntax.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

from .strict_json import loads_strict

HARNESS_DIR = Path(__file__).resolve().parent
REPO_ROOT = HARNESS_DIR.parent.parent

README_NAME = "README.md"
AREA_KEY = "Area (measured, post-layout):"
STAGE_KEY = "Design stage:"
AREA_UNMEASURED = "not yet measured"
DESIGN_STAGES = (
    "spec",
    "schematic-sim",
    "layout-DRC-LVS-clean",
    "extracted-verified",
    "silicon",
)

FILL_MARKER = b"<!-- FILL:"
VENDORED_DIRS = (".loom", ".claude", ".codex", ".agents")
REQUIRED_JSON = ("layout/toolchain.json",)
OPTIONAL_JSON_DIRS = ("signoff", "flow")

_MEASURED_AREA_RE = re.compile(r"\d+(?:\.\d+)?\s+[^\W\d_]\S*")
_SELF_REL = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()
_TEST_REL = (
    (HARNESS_DIR.parent / "tests" / "test_repo_hygiene.py")
    .relative_to(REPO_ROOT)
    .as_posix()
)
_MARKER_OWNERS = frozenset({_SELF_REL, _TEST_REL})


class HygieneError(RuntimeError):
    """A check could not be performed at all (as opposed to finding a problem)."""


def status_fence_problems(text: str) -> list[str]:
    """Problems with the two-line status fence in a ``README.md`` ``text``.

    The fence is exactly one ``Area (measured, post-layout):`` line at
    column 0 immediately followed by one ``Design stage:`` line, so the
    README's own indented prose about the keys never counts as a fence and
    a second copy elsewhere in the file is an error rather than a tie.
    """
    lines = text.splitlines()
    area_at = [i for i, line in enumerate(lines) if line.startswith(AREA_KEY)]
    stage_at = [i for i, line in enumerate(lines) if line.startswith(STAGE_KEY)]
    if len(area_at) != 1 or len(stage_at) != 1 or stage_at[0] != area_at[0] + 1:
        return [
            (
                f"{README_NAME}: expected exactly one `{AREA_KEY}` line immediately "
                f"followed by one `{STAGE_KEY}` line at column 0, found "
                f"{len(area_at)} and {len(stage_at)}"
            )
        ]
    area = lines[area_at[0]][len(AREA_KEY) :].strip()
    stage = lines[stage_at[0]][len(STAGE_KEY) :].strip()
    problems = []
    if area != AREA_UNMEASURED and not _MEASURED_AREA_RE.fullmatch(area):
        problems.append(
            f'{README_NAME}: `{AREA_KEY}` value {area!r} is neither "{AREA_UNMEASURED}" '
            f"nor a number with units (e.g. 1.059 mm²)"
        )
    if stage not in DESIGN_STAGES:
        problems.append(
            f"{README_NAME}: `{STAGE_KEY}` value {stage!r} is not one of {' | '.join(DESIGN_STAGES)}"
        )
    return problems


def is_vendored(rel: str) -> bool:
    """Is ``rel`` inside a directory this repo tracks but does not own?"""
    return rel.startswith(tuple(f"{name}/" for name in VENDORED_DIRS))


def tracked_files(root: Path) -> list[str]:
    """Repo-relative paths of every tracked file under ``root``.

    Raises :class:`HygieneError` when ``git ls-files`` cannot list them, so
    a check over "tracked files" never silently degrades into a check over
    nothing.
    """
    try:
        listing = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            check=True,
        ).stdout
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip()
        raise HygieneError(
            f"cannot list the tracked files under {root} (git ls-files): {detail or exc}"
        ) from exc
    except OSError as exc:
        raise HygieneError(
            f"cannot list the tracked files under {root} (git ls-files): {exc}"
        ) from exc
    return [os.fsdecode(name) for name in listing.split(b"\0") if name]


def fill_marker_paths(
    root: Path,
    tracked: Iterable[str],
    exempt: Callable[[str], bool] | None = None,
) -> list[str]:
    """Tracked files under ``root`` whose bytes contain an unfilled FILL marker.

    Vendored paths are always skipped, and ``exempt`` names further
    repo-relative paths to skip. Files are read as bytes, so a marker in a
    binary or non-UTF-8 file is caught the same way.
    """
    hits = []
    for rel in tracked:
        if is_vendored(rel) or (exempt is not None and exempt(rel)):
            continue
        try:
            data = (root / rel).read_bytes()
        except OSError as exc:
            raise HygieneError(f"cannot read tracked file {rel}: {exc}") from exc
        if FILL_MARKER in data:
            hits.append(rel)
    return hits


def _owns_marker_literal(rel: str) -> bool:
    return rel in _MARKER_OWNERS


def fill_marker_problems(root: Path, tracked: list[str] | None = None) -> list[str]:
    """Unfilled FILL markers across the tracked tree, as problem strings.

    Only this module and its own test module are exempt: they necessarily
    contain the literal they look for. Any other file, including one under
    ``sim/tests/``, is checked.
    """
    if tracked is None:
        tracked = tracked_files(root)
    return [
        f"{rel}: unfilled `<!-- FILL:` placeholder marker"
        for rel in fill_marker_paths(root, tracked, _owns_marker_literal)
    ]


def json_paths(root: Path) -> list[Path]:
    """The JSON files the syntax check covers: the required pin file, then
    ``signoff/*.json`` and ``flow/*.json`` when those directories exist."""
    paths = [root / rel for rel in REQUIRED_JSON]
    for name in OPTIONAL_JSON_DIRS:
        directory = root / name
        if directory.is_dir():
            paths.extend(sorted(directory.glob("*.json")))
    return paths


def json_problem(path: Path, label: str | None = None) -> str | None:
    """Why ``path`` is not acceptable JSON, or ``None`` when it is.

    ``label`` replaces the path in the message, for a caller that reads an
    absolute path but wants to name it relative to the repository.
    """
    try:
        loads_strict(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"{label or path}: not acceptable JSON: {exc}"
    return None


def json_problems(paths: Iterable[Path]) -> list[str]:
    """Syntax problems across ``paths``, one string per bad file."""
    return [problem for path in paths if (problem := json_problem(path)) is not None]


def run_checks(root: Path, tracked: list[str] | None = None) -> list[str]:
    """Every hygiene problem under ``root``, in a stable order.

    ``tracked`` overrides ``git ls-files`` so the checks can run over a
    fixture tree that is not a git checkout. A check that cannot be
    performed at all is reported as a problem rather than skipped.
    """
    try:
        readme = (root / README_NAME).read_text(encoding="utf-8")
        problems = status_fence_problems(readme)
    except (OSError, UnicodeDecodeError) as exc:
        problems = [f"cannot read {root / README_NAME}: {exc}"]
    try:
        problems.extend(fill_marker_problems(root, tracked))
    except HygieneError as exc:
        problems.append(str(exc))
    problems.extend(
        problem
        for path in json_paths(root)
        if (problem := json_problem(path, path.relative_to(root).as_posix()))
        is not None
    )
    return problems


def main(argv: list[str] | None = None) -> int:
    """Run the checks; 0 when clean, 1 when any problem is found."""
    parser = argparse.ArgumentParser(
        prog="harness.repo_hygiene",
        description="Check the README status fence, unfilled FILL markers and JSON syntax.",
    )
    parser.add_argument(
        "--root", type=Path, default=REPO_ROOT, help="repository root to check"
    )
    parser.add_argument(
        "--json",
        nargs="+",
        type=Path,
        metavar="FILE",
        help="check only the JSON syntax of these files",
    )
    args = parser.parse_args(argv)
    if args.json is not None:
        problems = json_problems(args.json)
    else:
        problems = run_checks(args.root)
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    if problems:
        return 1
    if args.json is not None:
        for path in args.json:
            print(f"ok: {path} is valid JSON")
    else:
        print(f"repo hygiene: ok ({args.root})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

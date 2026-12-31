"""Helpers shared by the ``test_*.py`` evidence test modules.

Not a test module (the name must not match ``test*.py``). The digest and
strict-decoding rules live here so the checkers apply one definition.
``verification/gate_level.py`` must not import from here: the tests re-derive
digests independently of the code that writes records.

Standard library only.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from pathlib import Path


def sha256_file(path: Path) -> str:
    """SHA-256 hex digest of a file's bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def combined_content_hash(paths: Iterable[Path]) -> str:
    """``klt``'s multi-source ``provenance.input.content_hash``.

    The per-file hex digests are sorted -- not the paths -- concatenated
    without separators and hashed again (klayout-tools issue #9036), so the
    same file contents hash identically from any checkout. This is the
    digest the pinned build records; the pre-#9036 path-ordered digest is
    deliberately not accepted.
    """
    digests = sorted(sha256_file(path) for path in paths)
    return "sha256:" + hashlib.sha256("".join(digests).encode("utf-8")).hexdigest()


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid JSON")


def _read_json(root: Path, rel: str, problems: list[str]) -> object | None:
    """The JSON document at ``root / rel``, strictly decoded, or ``None`` with a
    problem."""
    try:
        text = (root / rel).read_text(encoding="utf-8")
    except OSError as exc:
        problems.append(f"{rel}: cannot read: {exc}")
        return None
    try:
        return json.loads(text, parse_constant=_refuse_constant)
    except ValueError as exc:
        problems.append(f"{rel}: not acceptable JSON: {exc}")
        return None


def _is_count(value: object) -> bool:
    """A JSON integer; ``bool`` is an ``int`` subclass in Python but not a count."""
    return isinstance(value, int) and not isinstance(value, bool)


def _expect(
    problems: list[str], where: str, field: str, actual: object, expected: object
) -> None:
    if actual != expected:
        problems.append(f"{where}: {field} is {actual!r}, expected {expected!r}")


def _mutate_json(root: Path, rel: str, edit: Callable[[dict], None]) -> None:
    """Rewrite ``root / rel`` with ``edit`` applied to the decoded document."""
    path = root / rel
    document = json.loads(path.read_text(encoding="utf-8"))
    edit(document)
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def _rebind_report(summary: Path, report: Path) -> None:
    """Set the ``sha256`` entry of ``summary`` for ``report`` to the digest of
    the report's bytes, in the form the ``flow/par`` checkers record."""
    record = json.loads(summary.read_text())
    record["sha256"][report.name] = "sha256:" + sha256_file(report)
    summary.write_text(json.dumps(record))


def _edit_report(path: Path, summary: Path, change: Callable[[dict], object]) -> None:
    """Apply ``change`` to the JSON document at ``path`` and, unless that is
    ``summary`` itself, re-bind its hash there, so that a refusal comes from the
    check and not from the hash."""
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))
    if path != summary:
        _rebind_report(summary, path)

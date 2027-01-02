"""``klt sim`` request composition and the local/batch routing of the runner.

BLOCK-SPECIFIC in placement, generic in content: nothing here knows a PDK, a
corner or a measurement.  The runner (:mod:`harness.runner`) composes every
PVT point's deck itself, so what the fleet can do for it is *transport*, not
the corner engine: a multi-point grid is handed to ``klt sim`` as **one
deck-list request** (klt's ``sim.md`` -> "Pre-composed decks"), each deck
runs verbatim under ``ngspice -b`` on a fleet worker, and the raw
stdout/stderr come back for the harness's own grading.  A batch-run result
is therefore minted from the same artifact as a local one -- the captured
streams of the deck the harness composed -- and the bundle keeps that deck,
the request and the fleet's report beside the per-point logs.

The shared-host rule is the one ``klt sim`` applies to its own host default
(``sim.md`` -> "Host default -- ``$KLT_SIM_BACKEND``""): a single unit does
not repay a Spot boot and stays on the local ``ngspice -b`` path; several
units go to the batch fleet; an explicit backend is never overridden.
:func:`route` is that rule and :func:`harness.runner.run_grid` consults it.
A Monte Carlo campaign is a deck list too -- one unit per (point, sample)
-- so it is routed by unit count like any other grid: a one-point,
n-sample campaign is a batch request.

Every batch submission carries ``--wait-for-capacity`` (and the request its
``batch.capacity_wait_s``), so a vCPU-budgeted burst waits with backoff
instead of failing the step (2am#6872).  A submission that fails is raised
as :class:`KltSimError`; the harness never falls back to running a grid
locally.  This module names the contract; the fleet, the S3 job and the
Spot instances stay ``klt sim``'s.

A deck list that would outlive the fleet's whole-job ceiling is split by
``klt sim`` itself when the request caps its jobs
(``batch.max_units_per_job``, optionally with ``batch.max_concurrent_jobs``
so a burst waits for the fleet's instance budget instead of being refused):
the per-shard reports come back merged into one report in request order,
so the harness reads a split run exactly as it reads a one-job run, and
:func:`dispatch_record` records every shard's job and worker.

**One thread per worker.**  Every request pins ngspice to one OpenMP thread
through ``options.ngspice_init`` (:data:`NGSPICE_INIT`).  A fleet worker
runs several decks at once, and an unpinned ``ngspice`` starts a thread per
logical CPU of the whole instance, so four workers on a 16-vCPU host set
64 threads spinning on 8 cores: measured on the fleet (2026-12-28, runner
klt 0.10.0), a deck that runs 310 ns in 100 s beside one neighbour did
6 ns in 400 s beside three, every tone deck of a 165-deck run timing out
with identical deck bytes.  ``klt`` pins its own pool when its runner is
new enough (``threads_per_worker``, 0.10.8) and the fleet image's runner
is older; the init line is the form every runner applies.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

#: The ``klt sim`` entry point, as a command on ``PATH`` (or a pinned
#: invocation such as ``uvx --from klayout-tools==X.Y.Z klt``).
KLT = "klt"
LOCAL = "local"
LOCAL_PARALLEL = "local-parallel"
BATCH = "batch"
BACKENDS: tuple[str, ...] = (LOCAL, BATCH)

#: Seconds a batch launch waits out a capacity refusal before it fails
#: (2am#6872).  On the command line as well as in the request: the flag
#: wins over any request value, and the request still says what was asked.
DEFAULT_CAPACITY_WAIT_S = 600

#: Per-run files: the submitted request (written beside the decks it names)
#: and the fleet's report; an evidence bundle keeps both.
REQUEST_FILENAME = "klt-request.json"
REPORT_FILENAME = "klt-report.json"

#: Reports saved beside a phase's request before retrying it or finishing
#: it with ``klt sim --resume``. They can be the only record of earlier jobs.
PRIOR_REPORTS = "klt-report-prior-*.json"

#: The ``.spiceinit`` lines every request declares (``options.ngspice_init``):
#: one OpenMP thread per ``ngspice``, so the workers sharing a fleet host do
#: not spin on each other's barriers (see the module docstring).
THREAD_PIN = "set num_threads=1"
NGSPICE_INIT: tuple[str, ...] = (THREAD_PIN,)

#: The job records ``klt sim`` keeps in its output directory from before each
#: launch: the shard map of a split run and the receipt of a one-job run.  When
#: no report arrived they are the only list of the jobs that may have run.
JOB_RECORDS = ("batch-shards*.json", "batch-receipt*.json")

#: ``klt sim``'s own output directory (its ``-o``) inside a run's scratch
#: workspace: every invocation owns one, and the unit trees land under it.
ARTIFACTS_DIRNAME = "klt"

#: Exit statuses of ``klt sim --format json`` that carry a report on stdout
#: (``0`` every unit passed, ``3`` a declared limit failed, ``4`` a unit
#: errored or timed out).  ``1`` is the error envelope on stderr and ``2``
#: argparse's usage diagnostic; neither is a report.
REPORT_EXITS = frozenset({0, 3, 4})

_ERROR_START = re.compile(r"(?m)^\{")


class KltSimError(RuntimeError):
    """``klt sim`` produced no report.  ``code`` is its exit status (127
    when the executable could not start), ``stderr`` its transcript and
    ``envelope`` the parsed exit-1 JSON error, or ``None``."""

    def __init__(
        self, message: str, *, code: int, stderr: str = "", envelope: dict | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.stderr = stderr
        self.envelope = envelope


class KltReplayError(KltSimError):
    """A report is ambiguous or cannot be replayed as this phase's."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code=0)


class KltInterrupted(KltSimError):
    """A report has decks that no fleet job ran, because their job was lost."""

    def __init__(self, unit_ids: list[str], report_path) -> None:
        super().__init__(
            f"{len(unit_ids)} deck(s) never ran because their fleet job was lost "
            f"({_some(unit_ids)}); stopping before any later phase is submitted. The report is "
            f"{report_path}. A bench with --resume runs this whole phase again; to run only the "
            f"unfinished decks, first {RECOVERY}",
            code=0,
        )


def _some(names) -> str:
    """The first few of ``names``, for a message."""
    names = list(names)
    return ", ".join(names[:3]) + (", ..." if len(names) > 3 else "")


#: How to finish a phase from ``klt``'s own job records, as error messages say it.
RECOVERY = (
    f"copy any {REPORT_FILENAME} in the phase's output directory to klt-report-prior-<n>.json "
    f"beside {REQUEST_FILENAME}, then run `klt sim <{REQUEST_FILENAME}> --resume` with -o on that output directory and "
    f"--report-out on its {REPORT_FILENAME}"
)


class KltMissing(KltSimError):
    """The ``klt sim`` entry point could not be started."""

    def __init__(self, executable: str, reason: str) -> None:
        super().__init__(
            f"klt not found on PATH: cannot start {executable} ({reason}); "
            "this backend needs the klt sim entry point",
            code=127,
            stderr=reason,
        )


@dataclass(frozen=True)
class DeckUnit:
    """One pre-composed deck of a deck-list request.

    ``id`` doubles as the unit's directory name under the output directory,
    so it must be a single path segment; ``deck`` is the deck's path,
    relative to the request file when not absolute; ``outputs`` are the
    unit-relative files the deck writes that must come back.
    """

    id: str
    deck: Path
    outputs: tuple[str, ...] = ()


@dataclass(frozen=True)
class Routing:
    """Where a grid runs: ``backend`` is what runs it, ``source`` is
    ``"flag"`` for an explicit backend and ``"default"`` for the unit-count
    rule, and ``requested`` the explicit backend when there is one."""

    backend: str
    source: str
    requested: str | None = None


def route(n_units: int, backend: str | None = None) -> Routing:
    """Decide where a grid of ``n_units`` decks runs.

    An explicit ``backend`` (``"local"`` / ``"batch"``) is honoured whatever
    the size.  Otherwise one unit stays local -- a debug probe, one
    operating point -- and two or more go to the batch fleet as one
    submission.  An unknown name is a ``ValueError`` before anything is
    staged.
    """
    if backend is not None and backend not in BACKENDS:
        raise ValueError(
            f"unknown backend {backend!r}; choose one of {', '.join(BACKENDS)} "
            "or None to route by unit count"
        )
    if backend is not None:
        return Routing(backend=backend, source="flag", requested=backend)
    if n_units > 1:
        return Routing(backend=BATCH, source="default")
    return Routing(backend=LOCAL, source="default")


def _is_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _check_unit_id(unit_id: str, seen: set[str]) -> None:
    if (
        not isinstance(unit_id, str)
        or not unit_id.strip()
        or "/" in unit_id
        or "\\" in unit_id
        or "\x00" in unit_id
        or unit_id in (".", "..")
    ):
        raise ValueError(
            f"deck unit id {unit_id!r} must be a single path segment "
            "(klt sim names the unit's directory after it)"
        )
    if unit_id in seen:
        raise ValueError(f"deck unit id {unit_id!r} duplicates an earlier deck")
    seen.add(unit_id)


def _check_output(name: str) -> None:
    parts = str(name).replace("\\", "/").split("/")
    if (
        not isinstance(name, str)
        or not name
        or os.path.isabs(name)
        or name.startswith("~")
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise ValueError(
            f"deck output {name!r} must be a relative, traversal-free path "
            "inside the unit's directory"
        )


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def build_request(
    units,
    *,
    pdk,
    timeout_s: float,
    capacity_wait_s: float = DEFAULT_CAPACITY_WAIT_S,
    max_units_per_job: int | None = None,
    max_concurrent_jobs: int | None = None,
    job_timeout_s: float | None = None,
) -> dict:
    """Compose one deck-list request for ``units`` (in order).

    ``pdk.variant`` selects the fleet image (``models.pdk``: the variant
    directory the image ships under its ``$PDK_ROOT``), ``timeout_s`` is the
    per-unit budget -- the same number the local path gives one
    ``ngspice -b`` -- and ``capacity_wait_s`` the request's own capacity
    wait.  ``max_units_per_job`` makes ``klt sim`` split the list into
    balanced batch jobs of at most that many decks (a list that fits stays
    one job), so no job needs to outlive the fleet's whole-job ceiling;
    ``max_concurrent_jobs`` bounds the shard jobs in flight at once, so a
    split waits for fleet capacity shard by shard.  ``job_timeout_s`` states
    one job's whole wall bound in place of ``klt``'s serial one (every deck's
    timeout added up), which a job that runs its decks side by side does not
    need; a capped list is refused when its bound exceeds the fleet's
    whole-job ceiling.  Every request declares
    :data:`NGSPICE_INIT`, one OpenMP thread per worker.  Every refusable
    condition is refused here, before a request file exists.  A pure
    function: nothing is read or written.
    """
    decks: list[dict] = []
    seen: set[str] = set()
    for unit in units:
        _check_unit_id(unit.id, seen)
        if not str(unit.deck).strip():
            raise ValueError(f"deck unit {unit.id!r} names no deck file")
        for name in unit.outputs:
            _check_output(name)
        entry: dict = {"id": unit.id, "deck": Path(unit.deck).as_posix()}
        if unit.outputs:
            entry["outputs"] = list(unit.outputs)
        decks.append(entry)
    if not decks:
        raise ValueError("a klt sim deck-list request needs at least one deck")
    if not _is_number(timeout_s) or timeout_s <= 0:
        raise ValueError(
            f"timeout_s must be a positive number of seconds, got {timeout_s!r}"
        )
    if not _is_number(capacity_wait_s) or capacity_wait_s < 0:
        raise ValueError(
            f"capacity_wait_s must be a non-negative number of seconds, "
            f"got {capacity_wait_s!r}"
        )
    batch: dict = {"capacity_wait_s": capacity_wait_s}
    if max_units_per_job is not None:
        batch["max_units_per_job"] = _positive_int(
            max_units_per_job, "max_units_per_job"
        )
    if max_concurrent_jobs is not None:
        batch["max_concurrent_jobs"] = _positive_int(
            max_concurrent_jobs, "max_concurrent_jobs"
        )
    if job_timeout_s is not None:
        if not _is_number(job_timeout_s) or job_timeout_s <= 0:
            raise ValueError(
                f"job_timeout_s must be a positive number of seconds, got {job_timeout_s!r}"
            )
        batch["job_timeout_s"] = job_timeout_s
    return {
        "backend": BATCH,
        "models": {"pdk": pdk.variant},
        "batch": batch,
        "options": {"timeout_s": timeout_s, "ngspice_init": list(NGSPICE_INIT)},
        "decks": decks,
    }


def request_text(request: dict) -> str:
    """The request as the file ``klt sim`` reads: indented JSON, one final
    newline, the same bytes for the same request."""
    return json.dumps(request, indent=2) + "\n"


def submit(
    request_path,
    *,
    backend: str,
    outdir,
    capacity_wait_s: float = DEFAULT_CAPACITY_WAIT_S,
    klt: str = KLT,
    pdk_root: Path | None = None,
) -> dict:
    """Run one request through ``klt sim`` and return its report.

    ``klt sim`` writes the report to stdout as JSON for every exit status
    that has one (:data:`REPORT_EXITS`), so the report's ``status`` -- never
    the exit status alone -- is the verdict, and a report whose units all
    errored is still returned for the caller to grade point by point.  Any
    other exit raises :class:`KltSimError` with the error envelope parsed
    off the transcript (``batch_no_capacity`` after the wait, a refused
    request, ...); a ``klt`` that cannot start raises :class:`KltMissing`.

    A batch run always passes ``--wait-for-capacity``: the flag overrides
    the request's ``batch.capacity_wait_s``, so the two are kept equal by
    the caller.  ``outdir`` is this invocation's own ``-o`` directory (two
    concurrent submissions of one request need two) and also receives the
    report file ``klt-report.json``.  stderr stays klt's transcript and is
    never parsed for the verdict. For local deck execution, ``pdk_root``
    points klt to the same PDK install the harness validated.
    """
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    argv = [*shlex.split(klt), "sim", str(request_path), "--backend", backend]
    if backend == BATCH:
        argv += ["--wait-for-capacity", str(capacity_wait_s)]
    argv += [
        "--format",
        "json",
        "-o",
        str(outdir),
        "--report-out",
        str(outdir / REPORT_FILENAME),
    ]
    environment = {"env": {**os.environ, "PDK_ROOT": str(pdk_root)}} if pdk_root else {}
    try:
        done = subprocess.run(argv, capture_output=True, text=True, check=False, **environment)
    except FileNotFoundError as exc:
        raise KltMissing(argv[0], str(exc)) from exc
    if done.returncode in REPORT_EXITS:
        try:
            return json.loads(done.stdout)
        except ValueError as exc:
            raise KltSimError(
                f"klt sim exited {done.returncode} without a JSON report on "
                f"stdout: {exc}",
                code=done.returncode,
                stderr=done.stderr,
            ) from exc
    envelope = _error_envelope(done.stderr)
    if envelope:
        detail = f"{envelope.get('code')}: {envelope.get('message')}"
    else:
        detail = done.stderr.strip()
    raise KltSimError(
        f"klt sim exited {done.returncode}: {detail}",
        code=done.returncode,
        stderr=done.stderr,
        envelope=envelope,
    )


def _error_envelope(stderr: str) -> dict | None:
    """The JSON error ``klt sim`` exits ``1`` with: the last document on
    stderr, after the batch backend's own progress lines."""
    start = _ERROR_START.search(stderr)
    if start is None:
        return None
    try:
        document, _ = json.JSONDecoder().raw_decode(stderr[start.start() :])
    except ValueError:
        return None
    if not isinstance(document, dict):
        return None
    error = document.get("error")
    return error if isinstance(error, dict) else document


def dispatch_record(
    routing: Routing,
    report: dict | None = None,
    *,
    capacity_wait_s: float | None = None,
) -> dict:
    """The evidence envelope's ``backend`` block for one grid.

    Shaped like ``klt sim``'s own ``environment.backend`` (``resolved`` /
    ``source`` / ``requested``) so a harness record and a klt report read
    the same way. A local-parallel run records the reported tool versions
    and worker count. A batch run adds the fleet's identity as the report
    states it -- the job id under ``environment.remote``, the runner's klt
    and engine versions and the worker's observed PDK -- and records
    ``None`` for whatever the report did not carry, never a guess.  The
    one exception is ``capacity_wait_s``: what the harness asked for (the
    ``--wait-for-capacity`` it passed) is evidence of its own, and a deck
    report need not echo it; the report's echo is used only when no request
    value is given.  The harness submits one deck list, so one job id --
    unless the request capped its jobs and ``klt sim`` split the list: a
    split report carries no single job or worker, so ``job_id`` and
    ``worker_pdk`` are ``None`` and the shards are recorded instead as
    ``job_ids``, ``shard_count`` and ``worker_pdks`` (one per shard, in
    shard order, ``None`` for a shard whose worker was not collected).
    """
    record: dict = {
        "resolved": routing.backend,
        "source": routing.source,
        "requested": routing.requested,
    }
    environment = (report or {}).get("environment") or {}
    if routing.backend == LOCAL_PARALLEL:
        record.update(
            klt_version=environment.get("klt_version"),
            engine_version=environment.get("engine_version"),
            max_workers=environment.get("max_workers"),
        )
    if routing.backend != BATCH:
        return record
    remote = environment.get("remote") or {}
    worker_environment = remote.get("worker_environment") or {}
    worker_pdk = worker_environment.get("pdk")
    capacity_wait = remote.get("capacity_wait") or {}
    if capacity_wait_s is None:
        capacity_wait_s = capacity_wait.get("requested_s")
    record.update(
        job_id=remote.get("job_id"),
        capacity_wait_s=capacity_wait_s,
        klt_version=environment.get("klt_version"),
        engine_version=environment.get("engine_version"),
        worker_pdk=worker_pdk if isinstance(worker_pdk, dict) else None,
    )
    shards = remote.get("shards")
    if remote.get("split") and isinstance(shards, list):
        record.update(
            job_id=None,
            worker_pdk=None,
            job_ids=[s.get("job_id") for s in shards if isinstance(s, dict)],
            shard_count=remote.get("shard_count", len(shards)),
            worker_pdks=_shard_pdks(shards),
        )
    return record


def job_times(report: dict | None) -> list[dict]:
    """What each fleet job of one report says it ran for: ``job_id``,
    ``instance_type`` and ``elapsed_seconds`` (the runner's clock, from its
    start to its last status write: no boot, and no earlier launch a Spot
    reclaim ended), one entry per shard of a split run.  A value the report
    does not carry is ``None``, never a guess."""
    remote = ((report or {}).get("environment") or {}).get("remote") or {}
    shards = remote.get("shards")
    jobs = []
    if remote.get("split") and isinstance(shards, list):
        for shard in shards:
            if isinstance(shard, dict):
                jobs.append({"job_id": shard.get("job_id"), **(shard.get("remote") or {})})
    elif remote:
        jobs.append(remote)
    out = []
    for job in jobs:
        elapsed = job.get("elapsed_seconds")
        out.append(
            {
                "job_id": job.get("job_id"),
                "instance_type": job.get("instance_type"),
                "elapsed_seconds": float(elapsed) if _is_number(elapsed) and elapsed >= 0 else None,
            }
        )
    return out


def _shard_pdks(shards) -> list:
    """Each shard's worker PDK, ``None`` where the shard reports none."""
    out = []
    for shard in shards:
        pdk = shard.get("worker_pdk") if isinstance(shard, dict) else None
        if pdk is None and isinstance(shard, dict):
            pdk = ((shard.get("remote") or {}).get("worker_environment") or {}).get("pdk")
        out.append(pdk if isinstance(pdk, dict) else None)
    return out


def worker_pdk_releases(dispatch: dict) -> list[str]:
    """The reported worker release(s) of one dispatch, with the install
    version preferred to the stamp: one per shard of a split run, else the
    one job's; ``unknown`` wherever the report carried none."""
    shards = dispatch.get("worker_pdks")
    if isinstance(shards, list) and shards:
        return [worker_pdk_release({"worker_pdk": pdk}) for pdk in shards]
    return [worker_pdk_release(dispatch)]


def worker_pdk_release(dispatch: dict) -> str:
    """Reported worker release, with the install version preferred to its stamp."""
    pdk = dispatch.get("worker_pdk") or {}
    install = pdk.get("install")
    version = install.get("version") if isinstance(install, dict) else None
    for candidate in (version, pdk.get("stamp_text")):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return "unknown"


@dataclass(frozen=True)
class UnitOutcome:
    """What the fleet reported and captured for one deck unit."""

    #: klt's own verdict on the process: ``pass`` (exit 0), ``error`` or
    #: ``timeout``.  The harness grades the output itself.
    status: str
    #: The engine's exit status, or ``None`` when the engine never launched.
    exit_code: int | None
    timed_out: bool
    #: Wall-clock seconds the unit took on the worker.
    seconds: float
    #: stdout then stderr, the way the local run captures one ``ngspice -b``.
    output: str
    #: The unit's first diagnostic (``code: message``), or ``""``.
    message: str
    #: SHA-256 of the deck the worker ran, as the report states it.
    deck_sha256: str
    #: Declared outputs that came back: unit-relative name -> collected path.
    outputs: dict[str, Path]
    #: Declared outputs the worker reported missing.
    missing_outputs: tuple[str, ...]


def _stream(outdir: Path, ref: object) -> str:
    if not isinstance(ref, str) or not ref:
        return ""
    try:
        data = (outdir / ref).read_bytes()
    except OSError:
        return ""
    return data.decode("utf-8", errors="replace")


def units_by_id(report: dict) -> dict[str, dict]:
    """Index a report once. A repeated ID makes its results ambiguous,
    even when one of the entries is a timeout."""
    entries = {}
    for unit in report.get("units") or []:
        if not isinstance(unit, dict) or not isinstance(unit.get("id"), str) or not unit["id"]:
            raise KltReplayError("invalid unit id in klt report")
        unit_id = unit["id"]
        if unit_id in entries:
            raise KltReplayError(f"duplicate unit id {unit_id} in klt report")
        entries[unit_id] = unit
    return entries


def read_unit(entries: dict[str, dict], outdir, unit_id: str) -> UnitOutcome | None:
    """One unit's report entry joined with its collected streams, or
    ``None`` when the report has no such unit (which the caller must treat
    as a point that did not run, never as a point to skip)."""
    entry = entries.get(unit_id)
    if entry is None:
        return None
    outdir = Path(outdir)
    unit_dir = outdir / unit_id
    diagnostics = entry.get("diagnostics") or []
    first = diagnostics[0] if diagnostics and isinstance(diagnostics[0], dict) else {}
    exit_code = entry.get("exit_code")
    seconds = entry.get("duration_s")
    stdout = _stream(outdir, entry.get("stdout"))
    stderr = _stream(outdir, entry.get("stderr"))
    return UnitOutcome(
        status=str(entry.get("status", "error")),
        exit_code=exit_code if isinstance(exit_code, int) else None,
        timed_out=bool(entry.get("timed_out")) or entry.get("status") == "timeout",
        seconds=float(seconds) if _is_number(seconds) else 0.0,
        output=f"{stdout}\n{stderr}",
        message=": ".join(
            str(part) for part in (first.get("code"), first.get("message")) if part
        ),
        deck_sha256=str(entry.get("deck_sha256") or ""),
        outputs={name: unit_dir / name for name in entry.get("outputs") or []},
        missing_outputs=tuple(entry.get("missing_outputs") or []),
    )


def _ran(entry: object) -> bool:
    """Whether a report entry carries an engine run's results."""
    return isinstance(entry, dict) and (
        isinstance(entry.get("exit_code"), int) or bool(entry.get("timed_out"))
    )


def replay_fault(
    entries: dict[str, dict], outdir, unit_id: str, *, deck_sha256: str, deck_dir, include: str
) -> str:
    """Why one unit's collected files may not be graded in a replay, or
    ``""``.  A fresh report is read moments after ``klt`` collected the files
    it describes; a retained one is read later, so every file the grading
    uses must still have the SHA-256 the report states: the deck, the
    stimulus it includes (``include``, relative to ``deck_dir``), the two
    streams and each delivered output.  A digest the report lacks is a fault
    too.  A unit whose engine gave no exit status is graded as an error
    whatever its files hold, so it has none."""
    entry = entries.get(unit_id)
    if entry is None or entry.get("timed_out") or not _ran(entry):
        return ""
    stated = entry.get("deck_sha256")
    if not stated:
        return "the report states no deck_sha256"
    if stated != deck_sha256:
        return f"klt sim ran a different deck: report deck_sha256 {stated}, this run's {deck_sha256}"
    outdir, deck_dir = Path(outdir), Path(deck_dir)
    includes = {include: None, **(entry.get("include_sha256") or {})}
    outputs = entry.get("output_sha256") or {}
    missing = entry.get("missing_outputs") or []
    files = [
        *((deck_dir / name, digest) for name, digest in includes.items()),
        *((deck_dir / name, digest) for name, digest in (entry.get("input_sha256") or {}).items()),
        *(
            (outdir / (entry.get(stream) or f"{unit_id}/{stream}"), entry.get(f"{stream}_sha256"))
            for stream in ("stdout", "stderr")
        ),
        *(
            (outdir / unit_id / name, outputs.get(name))
            for name in entry.get("outputs") or []
            if name not in missing
        ),
    ]
    for path, digest in files:
        if not digest:
            return f"the report states no sha256 for {path.name}"
        try:
            found = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            return f"{path.name} cannot be read ({exc.strerror})"
        if found != digest:
            return f"{path.name} changed since it was collected: report sha256 {digest}, file {found}"
    return ""


def _earlier_report(path: Path) -> dict:
    try:
        report = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise KltReplayError(f"{path}: unreadable earlier report ({exc})") from exc
    if not isinstance(report, dict):
        raise KltReplayError(f"{path}: not a klt sim report")
    return report


def prior_reports(request_path) -> dict[str, dict]:
    """The reports of a phase's earlier submissions by file name, in order
    (:data:`PRIOR_REPORTS` beside the request)."""
    return {
        path.name: _earlier_report(path)
        for path in sorted(Path(request_path).parent.glob(PRIOR_REPORTS))
    }


def _may_have_launched(row: dict) -> bool:
    """Whether the job of one shard-map row may have used fleet time.  Only
    two rows say that it did not: a job never submitted, and one whose last
    launch the fleet refused for capacity."""
    if row.get("launched_at") or row.get("launch_outcome_unknown"):
        return True
    return row.get("state") != "pending" and not (
        row.get("state") == "submitted" and row.get("last_capacity_refusal")
    )


def _recorded_jobs(outdir: Path) -> dict[str, str]:
    """The jobs ``klt``'s own records in ``outdir`` say may have launched:
    job id -> the record naming it."""
    jobs = {}
    for path in sorted(p for pattern in JOB_RECORDS for p in outdir.glob(pattern)):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise KltReplayError(f"{path}: unreadable job record ({exc})") from exc
        split = path.name.startswith("batch-shards")
        rows = record.get("shards") if split and isinstance(record, dict) else [record]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise KltReplayError(f"{path}: not a klt job record")
        for row in rows:
            if split and not _may_have_launched(row):
                continue
            job_id = row.get("job_id")
            if not isinstance(job_id, str) or not job_id:
                raise KltReplayError(f"{path}: a job that may have launched has no job_id")
            jobs[job_id] = path.name
    return jobs


def check_recorded_jobs(request_path) -> None:
    """Refuse a phase whose output directory records a job that no report on
    hand names.  That job may still be running and its time is unknown, so
    neither a replay nor a retry, which clears the directory, may drop it."""
    request_path = Path(request_path)
    outdir = request_path.parent / ARTIFACTS_DIRNAME
    recorded = _recorded_jobs(outdir)
    if not recorded:
        return
    reports = list(prior_reports(request_path).values())
    if (outdir / REPORT_FILENAME).is_file():
        reports.append(_earlier_report(outdir / REPORT_FILENAME))
    reported = {job["job_id"] for report in reports for job in job_times(report)}
    lost = {job_id: name for job_id, name in recorded.items() if job_id not in reported}
    if lost:
        raise KltReplayError(
            f"{outdir}: {len(lost)} fleet job(s) in {_some(sorted(set(lost.values())))} are in no "
            f"retained report ({_some(lost)}) and may still be running; nothing was cleared or "
            f"submitted. To collect them, {RECOVERY}"
        )


def preserve_attempt(request_path: Path) -> None:
    """Save the incomplete report before replacing its outputs. The old
    jobs still consumed fleet time even if every deck runs again. The error
    envelope of a refused launch ran nothing and is not an attempt; a job it
    could hide is :func:`check_recorded_jobs`'s to find."""
    previous = prior_reports(request_path)
    for report in previous.values():
        check_coverage(report)
    path = request_path.parent / ARTIFACTS_DIRNAME / REPORT_FILENAME
    if not path.is_file():
        return
    report = _earlier_report(path)
    if not isinstance(report.get("units"), list):
        return
    check_coverage(report)
    if report in previous.values():
        return
    n = 1
    while f"klt-report-prior-{n}.json" in previous:
        n += 1
    with (request_path.parent / f"klt-report-prior-{n}.json").open("xb") as saved:
        saved.write(path.read_bytes())


def _remote(report: dict) -> dict:
    return (report.get("environment") or {}).get("remote") or {}


def _job_units(report: dict, units: dict[str, dict], resumed: set[str]) -> set[str]:
    """The units a fleet job of ``report`` itself ran: the ones its shards
    list, or for a single job every unit not reused from before it."""
    remote = _remote(report)
    if remote.get("split"):
        return {
            unit_id
            for shard in remote.get("shards") or []
            if isinstance(shard, dict)
            for unit_id in shard.get("unit_ids") or []
        }
    if not remote:
        return set()
    return set(units) - resumed


def _shards(report: dict) -> list[dict] | None:
    """The shards of a split report, or ``None`` for a one-job report.  The
    list must be whole: a shard missing from it takes its worker and its time
    with it, and no deck or job may be listed twice."""
    remote = _remote(report)
    shards = remote.get("shards")
    if not remote.get("split"):
        if shards or remote.get("shard_count"):
            raise KltReplayError("klt report lists shards but is not marked split")
        return None
    if not isinstance(shards, list) or not all(isinstance(s, dict) for s in shards):
        raise KltReplayError("klt report is split but has no list of shards")
    count = remote.get("shard_count")
    if type(count) is not int or count != len(shards):
        raise KltReplayError(f"klt report states shard_count={count!r} but lists {len(shards)}")
    units, jobs = set(), set()
    for shard in shards:
        ids, job_id = shard.get("unit_ids"), shard.get("job_id")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise KltReplayError(f"shard {job_id} in klt report has no list of unit_ids")
        for unit_id in ids:
            if unit_id in units:
                raise KltReplayError(f"more than one shard in klt report claims {unit_id}")
            units.add(unit_id)
        if job_id is not None and job_id in jobs:
            raise KltReplayError(f"more than one shard in klt report is job {job_id}")
        jobs.add(job_id)
    return shards


def check_coverage(report: dict, units: dict[str, dict] | None = None) -> None:
    """Refuse a report that leaves the job of a result it holds unnamed.
    Every deck that ran is either reused, which :func:`unaccounted_units`
    traces to an earlier job, or in exactly one shard of a split report."""
    if units is None:
        units = units_by_id(report)
    resumed, shards = _resumed(report, units), _shards(report)
    if shards is None:
        return
    job_of = {unit_id: shard.get("job_id") for shard in shards for unit_id in shard["unit_ids"]}
    bare = [
        unit_id
        for unit_id, unit in units.items()
        if _ran(unit) and not job_of.get(unit_id) and (unit_id in job_of or unit_id not in resumed)
    ]
    if bare:
        raise KltReplayError(
            f"{len(bare)} deck(s) in klt report ran in no listed job ({_some(bare)}), so their "
            "worker and time are unknown"
        )


def lost_units(report: dict, units: dict[str, dict]) -> list[str]:
    """The decks that never ran because their fleet job was lost: ``klt``
    fills a lost job's place with an entry per deck, so a report can name
    every deck and still be incomplete.  A deck that timed out ran.  A deck
    whose engine did not start on a worker that reported back is a failed
    deck, not a lost one."""
    remote, resumed = _remote(report), _resumed(report, units)
    shards = _shards(report)
    if shards is None:
        pdk = (remote.get("worker_environment") or {}).get("pdk")
        back = set(units) if isinstance(pdk, dict) and not remote.get("interrupted") else set()
    else:
        back = {
            unit_id
            for shard, pdk in zip(shards, _shard_pdks(shards))
            if pdk and shard.get("state", "collected") == "collected"
            for unit_id in shard["unit_ids"]
        }

    def batch_failure(unit: dict) -> bool:
        return any(
            isinstance(d, dict) and str(d.get("code")).startswith("batch_")
            for d in unit.get("diagnostics") or []
        )

    return [
        unit_id
        for unit_id, unit in units.items()
        if not _ran(unit)
        and unit_id not in resumed
        and (unit_id not in back or batch_failure(unit))
    ]


def _resumed(report: dict, units: dict[str, dict]) -> set[str]:
    """Reconcile all the ways klt identifies reused units. An omitted
    list or omitted flags can be recovered from the other representation,
    but a count alone cannot identify the originating jobs."""
    resume = (report.get("environment") or {}).get("resume") or {}
    if not isinstance(resume, dict):
        raise KltReplayError("invalid resume metadata in klt report")
    ids = resume.get("resumed_ids", [])
    if not isinstance(ids, list) or any(not isinstance(i, str) or i not in units for i in ids):
        raise KltReplayError("invalid or unknown resumed_ids in klt report")
    reused = set(ids)
    if len(reused) != len(ids):
        raise KltReplayError("duplicate resumed_ids in klt report")
    for unit_id, unit in units.items():
        if "resumed" not in unit:
            continue
        if not isinstance(unit["resumed"], bool):
            raise KltReplayError(f"invalid resumed flag for {unit_id}")
        if "resumed_ids" in resume and unit["resumed"] != (unit_id in reused):
            raise KltReplayError(f"resumed_ids disagree with the resumed flag for {unit_id}")
        if unit["resumed"]:
            reused.add(unit_id)
    if "resumed_units" in resume:
        count = resume["resumed_units"]
        if type(count) is not int or count != len(reused):
            raise KltReplayError(f"resumed_units={count!r} but identified {len(reused)} reused units")
    return reused


def unaccounted_units(report: dict, priors, *, units=None) -> list[str]:
    """The units ``report`` reuses from an earlier submission that no fleet
    job on hand is shown to have run: neither a shard the report still lists
    nor a job of one of the ``priors``, whose entry must state the same deck,
    stimulus, inputs, streams and outputs. Their worker is unknown."""
    same = (
        "deck_sha256", "include_sha256", "input_sha256",
        "stdout_sha256", "stderr_sha256", "output_sha256",
    )
    if units is None:
        units = units_by_id(report)
    left = _resumed(report, units)
    if _remote(report).get("split"):
        left -= _job_units(report, units, left)
    for prior in priors:
        entries = units_by_id(prior)
        ran = _job_units(prior, entries, _resumed(prior, entries))
        left = {
            unit_id
            for unit_id in left
            if not (
                unit_id in ran
                and _ran(entries.get(unit_id))
                and all(entries[unit_id].get(k) == units[unit_id].get(k) for k in same)
            )
        }
    return sorted(left)


def supplied_pdks(report: dict) -> list:
    """The worker PDK of every job of an earlier submission that returned
    results, ``None`` where such a job reports none.  A job is left out only
    when it reports no PDK and the report shows that none of its units ran
    (a Spot reclaim): there is no worker to hold then."""
    units, remote = units_by_id(report), _remote(report)
    shards = remote.get("shards")
    if remote.get("split") and isinstance(shards, list):
        jobs = [
            (pdk, shard.get("unit_ids") if isinstance(shard, dict) else None)
            for pdk, shard in zip(_shard_pdks(shards), shards)
        ]
    else:
        pdk = (remote.get("worker_environment") or {}).get("pdk")
        jobs = [(pdk if isinstance(pdk, dict) else None, set(units) - _resumed(report, units))]
    return [
        pdk
        for pdk, ids in jobs
        if pdk
        or not ids
        or any(unit_id not in units or _ran(units[unit_id]) for unit_id in ids)
    ]


def retained_report(request_path, unit_ids) -> dict | None:
    """The report ``klt sim`` left for an earlier submission of this phase,
    read back for a resumed run -- or ``None`` when there is none worth
    replaying: no request file, no report file, a report that does not
    parse, or one that lacks any of ``unit_ids`` (a submission the fleet
    refused part-way, or another request's report).  Only a report with an
    entry for every deck of the phase is replayed; anything else is run."""
    request_path = Path(request_path)
    if not request_path.is_file():
        return None
    report_path = request_path.parent / ARTIFACTS_DIRNAME / REPORT_FILENAME
    if not report_path.is_file():
        return None
    try:
        report = json.loads(report_path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(report, dict) or not isinstance(report.get("units"), list):
        return None
    reported = {u.get("id") for u in report["units"] if isinstance(u, dict)}
    if any(unit_id not in reported for unit_id in unit_ids):
        return None
    return report

"""Fragment-based ngspice deck composition and execution for one PVT point.

GENERIC CORE: :func:`compose_deck` assembles a complete, self-contained
ngspice deck from a testbench's netlist *fragment* (see testbench.py) plus
the PDK models and corner sections for one :class:`corners.PvtPoint`. Every
line the harness itself owns (models, corner ``.lib`` sections, ``.temp``,
the ``.control`` measurement block) is generated here; the fragment supplies
only the circuit. :func:`run_point` / :func:`run_grid` invoke ngspice on the
composed deck and parse its ``print`` output back into named measurements.

EXTENSION POINT -- ``extra_subckts``: a callable ``(pdk) -> list[str]`` a
block passes to :func:`compose_deck` to inject block-specific subckt
wrappers ahead of the testbench include -- gf180-sar-adc's harness uses
exactly this shape (there named ``mim_wrapper_subckts``) to bind a
PDK-variant-specific MIM capacitor model to a stable subckt name a CDAC
testbench can instantiate without hardcoding a metal-stack assumption. A
block with no such need passes nothing; the generic core never assumes one
exists.

STATISTICAL DRAWS -- ``seed``: a deck whose model cards call ngspice's random
functions (``agauss``, ``gauss``, ``aunif``, ``unif``: a mismatch or Monte
Carlo corner) draws once per device instance while ngspice expands the
circuit, and an unseeded ngspice seeds its generator from the process id, so
no two runs of the same deck draw the same values. :func:`compose_deck` with
a ``seed`` writes ``.options seed=<N> seedinfo`` into the deck: ngspice
applies ``.option seed=N`` while it collects the options, before any
subcircuit is expanded (ngspice-47, ``src/frontend/inp.c`` ``eval_opt``),
and ``seedinfo`` makes it print the seed it applied. The ``rndseed`` shell
variable (``set rndseed=N``, ``pre_set rndseed=N``, ``.spiceinit``) does not
reach these functions: only the control-language random functions call
``checkseed`` (``src/maths/cmaths/cmath2.c``), so it is deliberately not
used here. A seeded deck also runs ``listing e``, which prints the expanded
circuit with every parameter evaluated -- the draw set -- into the log.
:func:`run_point` refuses to call a seeded point ``ok`` unless the
acknowledgement and that listing are both in the output, and records the
seed and a digest of the draw set on the :class:`PointResult`.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable

from .corners import PvtPoint, check_unique_artifact_ids
from .pdk import Pdk
from .testbench import (
    _reserved_param_message,
    Testbench,
    reserved_param_collisions,
    validate_fragment_param_ownership,
)

NGSPICE = "ngspice"
DEFAULT_TIMEOUT_S = 300

#: Seeds ngspice accepts. ``.option seed=N`` is read with ``atoi`` into a C
#: ``int`` and ``setseed N`` refuses anything outside 1 .. INT_MAX
#: (ngspice-47: ``inp.c`` ``eval_opt``, ``randnumb.c`` ``com_sseed``); 0 and
#: negatives are skipped with a warning, which would leave the point unseeded
#: with nothing in the deck to show for it.
SEED_MIN = 1
SEED_MAX = 2**31 - 1

#: What ngspice prints when it applies a seed (``randnumb.c`` ``com_sseed``).
_SEED_ACK = "Seed value for random number generator is set to {}"
_SEED_ACK_RE = re.compile(
    r"^Seed value for random number generator is set to (-?\d+)\s*$", re.MULTILINE
)

#: One card of the expanded listing ``listing e`` prints: ``%6d : <card>``
#: (``inp.c`` ``inp_list``, ``LS_LOGICAL``). Dot-cards are directives; every
#: other card is a device instance with its parameters evaluated.
_LISTING_CARD_RE = re.compile(r"^\s*\d+ : (.*)$")

#: ``seed=`` inside a manifest ``options`` entry. ngspice's own test for a
#: seed on an ``.option`` line is ``strstr(line, "seed=")``; the harness
#: case-folds so a capitalised spelling cannot slip past it.
_SEED_OPTION_RE = re.compile(r"seed=", re.IGNORECASE)

# `print` output for a length-1 vector: "m_vout = 6.9043645202e-01"
_MEAS_RE = re.compile(r"^\s*m_(\w+)\s*=\s*([-+]?[0-9.]+(?:[eE][-+]?[0-9]+)?)\s*$")
# Fatal/error diagnostics. Ordinary "Warning ..." lines are deliberately NOT
# matched. `: no such command available` is what `-b` prints (still exiting 0)
# when the control block has an unknown command, i.e. the analysis never ran.
_ERROR_RE = re.compile(
    r"^\s*(?:Error|ERROR|Fatal|fatal error|doAnalyses:|.*: no such command available)",
    re.MULTILINE,
)

# Exit codes `ngspice -b` may return for a run to count as completed.
# Verified against ngspice-46: a clean batch run exits 0; a netlist/parse
# error ("Error: ...", "Simulation interrupted due to error!") exits 1; an
# explicit `quit N` in the control block exits N. Only 0 is success; there is
# no documented benign nonzero exit, so none is whitelisted.
ACCEPTED_EXIT_CODES = frozenset({0})

ExtraSubckts = Callable[[Pdk], list[str]]


def absolute_path(path: Path | str) -> Path:
    """Absolute form of ``path``, anchored at the caller's current directory.

    Lexically normalised (``..`` collapsed) but symlinks are not followed.
    Needed at the subprocess boundary: ngspice is spawned with ``cwd=workdir``,
    so a relative deck path in argv would be re-resolved against that cwd.
    """
    return Path(os.path.abspath(os.fspath(path)))


class NgspiceMissing(RuntimeError):
    pass


def ngspice_version() -> str:
    exe = shutil.which(NGSPICE)
    if not exe:
        raise NgspiceMissing(
            "ngspice not found on PATH.\n"
            "  macOS:  brew install ngspice\n"
            "  Debian: apt-get install ngspice\n"
        )
    out = subprocess.run(
        [exe, "--version"], capture_output=True, text=True, check=False
    ).stdout
    for line in out.splitlines():
        if "ngspice-" in line:
            return line.strip().lstrip("* ").strip()
    return out.strip().splitlines()[0] if out.strip() else "unknown"


def validate_seed(seed: int | None) -> int | None:
    """``seed`` when it is ``None`` or an integer ngspice accepts, else ValueError.

    ``None`` is an unseeded run. Anything else must be an ``int`` (not a
    bool, a float or a numeric string) in :data:`SEED_MIN` .. :data:`SEED_MAX`.
    """
    if seed is None:
        return None
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError(
            f"seed must be an integer from {SEED_MIN} to {SEED_MAX}, got {seed!r}"
        )
    if not SEED_MIN <= seed <= SEED_MAX:
        raise ValueError(
            f"seed {seed} is outside the range ngspice accepts "
            f"({SEED_MIN} to {SEED_MAX})"
        )
    return seed


def seed_option(seed: int) -> str:
    """The deck line that seeds a point, with ngspice's acknowledgement on."""
    return f".options seed={seed} seedinfo"


def check_seed_options(tb: Testbench, seed: int | None) -> None:
    """Refuse a manifest ``options`` entry that sets ``seed=`` while the
    harness seeds with ``seed``: two definitions of one seed would compete
    in the deck, and only the harness's is recorded with the point. Raises
    ValueError naming the testbench and the entries; a no-op without a seed.
    """
    if seed is None:
        return
    competing = [option for option in tb.options if _SEED_OPTION_RE.search(option)]
    if competing:
        raise ValueError(
            f"{tb.name}: options {', '.join(map(repr, competing))} set a seed; "
            f"pass it as the harness's seed={seed!r} instead, so the deck, the log "
            "and the record all state the seed the point was simulated with"
        )


def seed_acknowledged(text: str, seed: int) -> bool:
    """Does ngspice's output say it applied ``seed``? (:data:`_SEED_ACK`)"""
    return str(seed) in _SEED_ACK_RE.findall(text)


def expanded_devices(text: str) -> tuple[str, ...]:
    """Device cards of the expanded listing (``listing e``) in ngspice output.

    Every listed card with its parameters evaluated, in deck order, with the
    directives dropped and the listing's closing ``.end`` ending it: for a
    seeded deck these cards are the values the statistical functions drew,
    as ngspice prints them. Empty when the output holds no listing.
    """
    devices: list[str] = []
    for line in text.splitlines():
        match = _LISTING_CARD_RE.match(line)
        if not match:
            continue
        card = match.group(1).strip()
        if card.casefold() == ".end":
            break
        if not card.startswith("."):
            devices.append(card)
    return tuple(devices)


def draw_set_sha256(devices: tuple[str, ...]) -> str:
    """Digest of a draw set (:func:`expanded_devices`); empty for none."""
    if not devices:
        return ""
    return hashlib.sha256("\n".join(devices).encode("utf-8")).hexdigest()


def seed_convention(seed: int) -> str:
    """The statistical-convention statement of a record whose run used ``seed``."""
    return (
        f"ngspice `{seed_option(seed)}` in every point's deck: each point is its own "
        f"ngspice process seeded with {seed} before any subcircuit is expanded, so the "
        "netlist random functions (agauss, gauss, aunif, unif) redraw the same values "
        "for the same deck on the same ngspice build. Each point's log holds ngspice's "
        "seed acknowledgement and the expanded deck (`listing e`) with every draw "
        "evaluated; the point's `draw_set_sha256` digests those device cards. An "
        "unseeded run is seeded from the process id and cannot be re-derived."
    )


def compose_deck(
    tb: Testbench,
    pdk: Pdk,
    point: PvtPoint,
    num_threads: int = 0,
    extra_subckts: ExtraSubckts | None = None,
    seed: int | None = None,
) -> str:
    """Build the complete, self-contained ngspice deck for one PVT point.

    ``num_threads`` (0 = leave ngspice's default alone) emits ``set
    num_threads=N`` at the top of the control block. It is a scheduling
    knob, not a circuit one -- an OpenMP-built ngspice defaults to one
    thread per processor, which on a busy host makes several concurrent
    points fight over the same cores. Grid throughput comes from the
    caller's ``jobs`` (see :func:`run_grid`), not from ngspice's internal
    threads; ``num_threads=1`` is usually the faster setting on a
    contended host.

    ``extra_subckts`` -- see the module docstring's EXTENSION POINT.

    ``seed`` -- see STATISTICAL DRAWS in the module docstring. ``None``
    (default) composes exactly the deck it always did; an integer adds
    ``.options seed=<N> seedinfo`` ahead of the manifest's own options and
    ``listing e`` as the control block's first command. A manifest
    ``options`` entry that sets ``seed=`` competes with it and is refused.

    Composition refuses competing definitions of the harness-owned PVT
    parameters from either side: a ``params`` collision or a fragment
    top-level ``.param`` assignment to a reserved name (product#287)
    raises here as well as at manifest load, so a hand-built Testbench
    cannot bypass the validation.
    """
    for key in reserved_param_collisions(tb.params):
        raise ValueError(f"{tb.name}: {_reserved_param_message(key)}")
    # The fragment include follows the harness's own .param lines, so a
    # fragment-level assignment to a reserved name would compete with them;
    # checked here as well so a hand-built Testbench cannot bypass the
    # load-time validation.
    validate_fragment_param_ownership(tb)
    seed = validate_seed(seed)
    check_seed_options(tb, seed)
    lines: list[str] = [
        f"* {tb.name} @ {point.corner_id} -- GENERATED by sim/harness, do not edit",
        f"* corner={point.corner.name} ({point.corner.description})",
        f"* temp={point.temp_c} C  vdd={point.vdd} V  pdk={pdk.variant}@{pdk.version}",
        "",
        "* ---- PVT parameters -------------------------------------------------",
        f".param vdd_nom={tb.nominal_supply_v!r}",
        f".param vdd_val={point.vdd!r}",
        f".param temp_c={point.temp_c!r}",
    ]
    for key, value in tb.params.items():
        lines.append(f".param {key}={value}")

    lines += ["", f"* ---- {pdk.name} models -----------------------------------------------"]
    if pdk.design_include is not None:
        lines.append(f'.include "{absolute_path(pdk.design_include)}"')
    for section in point.corner.sections:
        lines.append(f'.lib "{absolute_path(pdk.model_lib)}" {section}')

    if extra_subckts is not None:
        lines += ["", *extra_subckts(pdk)]

    lines += [
        "",
        f".temp {point.temp_c!r}",
    ]
    if seed is not None:
        lines += [
            "",
            "* ---- statistical draws " + "-" * 44,
            "* .options seed=N is applied while ngspice collects the options, before",
            "* any subcircuit is expanded, so it pins agauss/gauss/aunif/unif, and",
            "* seedinfo makes ngspice print the seed it applied; `listing e` in the",
            "* control block prints the expanded deck: every draw, evaluated.",
            seed_option(seed),
        ]
    for option in tb.options:
        lines.append(f".options {option}")

    lines += [
        "",
        "* ---- testbench ------------------------------------------------------",
        f'.include "{absolute_path(tb.include_path)}"',
        "",
        "* ---- measurement ----------------------------------------------------",
        ".control",
        "set numdgt=10",
        "set noaskquit",
    ]
    if num_threads:
        lines.append(f"set num_threads={num_threads}")
    if seed is not None:
        lines.append("listing e")
    lines += [f"  {analysis}" for analysis in tb.analyses]
    for name, expr in tb.measure.items():
        lines.append(f"  let m_{name} = {expr}")
    for name in tb.measure:
        lines.append(f"  print m_{name}")
    lines += [".endc", ".end", ""]
    return "\n".join(lines)


@dataclass
class PointResult:
    point: PvtPoint
    status: str                                   # "ok" | "failed" | "error"
    measurements: dict[str, float] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    seconds: float = 0.0
    deck: str = ""
    log: str = ""
    message: str = ""
    #: Absolute locations of the files named by ``deck`` / ``log`` (which stay
    #: bare basenames for backward compatibility). Not serialised as-is;
    #: :meth:`as_dict` turns them into ``base``-relative references.
    deck_path: Path | None = field(default=None, repr=False, compare=False)
    log_path: Path | None = field(default=None, repr=False, compare=False)
    #: The seed this point's deck carried (``None``: unseeded), and the
    #: device cards of the expanded listing ngspice printed for it -- the
    #: values its statistical functions drew (:func:`expanded_devices`).
    seed: int | None = None
    draw_set: tuple[str, ...] = field(default=(), repr=False, compare=False)

    @property
    def draw_set_sha256(self) -> str:
        """Digest of :attr:`draw_set`; empty when nothing was drawn or listed."""
        return draw_set_sha256(self.draw_set)

    @property
    def draw_set_devices(self) -> int:
        """Number of device cards in :attr:`draw_set`."""
        return len(self.draw_set)

    @staticmethod
    def _ref(name: str, path: Path | None, base: Path | None) -> str:
        """``path`` relative to ``base`` (POSIX form) when it lies under it,
        else the bare basename ``name`` -- never an absolute host path."""
        if base is None or path is None:
            return name
        try:
            return absolute_path(path).relative_to(absolute_path(base)).as_posix()
        except ValueError:
            return name

    def as_dict(self, base: Path | None = None) -> dict:
        """Serialisable form. ``base`` (normally the experiment directory)
        turns ``deck`` / ``log`` into references relative to it that still
        resolve after scratch space is cleared, rather than bare file names."""
        record = self.point.as_dict()
        record.update(
            {
                "status": self.status,
                "measurements": self.measurements,
                "seconds": round(self.seconds, 3),
                "deck": self._ref(self.deck, self.deck_path, base),
                "log": self._ref(self.log, self.log_path, base),
            }
        )
        if self.missing:
            record["missing_measurements"] = self.missing
        if self.message:
            record["message"] = self.message
        if self.seed is not None:
            record["seed"] = self.seed
        if self.draw_set:
            record["draw_set_sha256"] = self.draw_set_sha256
            record["draw_set_devices"] = self.draw_set_devices
        return record


def parse_measurements(text: str) -> dict[str, float]:
    found: dict[str, float] = {}
    for line in text.splitlines():
        match = _MEAS_RE.match(line)
        if match:
            try:
                found[match.group(1)] = float(match.group(2))
            except ValueError:  # pragma: no cover - regex already constrains this
                continue
    return found


def _timeout_stream(data) -> str:
    """Normalize a TimeoutExpired stream (bytes, str or None) to text."""
    if data is None:
        return ""
    if isinstance(data, (bytes, bytearray)):
        return bytes(data).decode("utf-8", errors="replace")
    return str(data)


def run_point(
    tb: Testbench,
    pdk: Pdk,
    point: PvtPoint,
    workdir: Path,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    log_dir: Path | None = None,
    num_threads: int = 0,
    extra_subckts: ExtraSubckts | None = None,
    seed: int | None = None,
) -> PointResult:
    """Simulate one PVT point. Never raises for simulation failure.

    ``workdir`` holds the generated deck (scratch, disposable) and is
    ngspice's cwd. ``log_dir`` -- when given -- is where the raw ngspice
    output lands as ``<corner-id>.log``; that is the
    ``sim/<slug>/corners/<record-id>/`` directory a block's evidence
    convention should use. When it differs from ``workdir`` the composed
    deck is also retained there as ``<corner-id>.spice`` (a netlist snapshot
    alone does not freeze the generated model sections, ``.temp``,
    parameters and control block), and the result's ``deck`` names that
    retained copy. ``log_dir`` defaults to ``workdir`` so a throwaway run
    does not touch the evidence tree.

    ``seed`` -- see STATISTICAL DRAWS in the module docstring. A seeded
    point is ``ok`` only when ngspice acknowledged the seed and printed the
    expanded deck; otherwise it is ``failed`` with a message saying which is
    missing, because its draws could not be re-derived. An invalid seed
    raises ValueError before any directory is created.
    """
    seed = validate_seed(seed)
    workdir = absolute_path(workdir)
    log_dir = workdir if log_dir is None else absolute_path(log_dir)
    workdir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    deck_path = workdir / f"{point.corner_id}.spice"
    log_path = log_dir / f"{point.corner_id}.log"
    deck_text = compose_deck(
        tb, pdk, point, num_threads=num_threads, extra_subckts=extra_subckts, seed=seed
    )
    deck_path.write_text(deck_text)
    kept_deck = deck_path
    if log_dir != workdir:
        kept_deck = log_dir / deck_path.name
        kept_deck.write_text(deck_text)
    refs = {
        "deck": kept_deck.name, "log": log_path.name,
        "deck_path": kept_deck, "log_path": log_path,
    }

    started = time.monotonic()
    try:
        proc = subprocess.run(
            [NGSPICE, "-b", str(deck_path)],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            cwd=workdir,
            check=False,
        )
        output = proc.stdout + "\n" + proc.stderr
        returncode = proc.returncode
    except FileNotFoundError as exc:
        raise NgspiceMissing(str(exc)) from exc
    except subprocess.TimeoutExpired as exc:
        elapsed = time.monotonic() - started
        # Keep whatever the simulator emitted before it was killed; the
        # exception's streams may be bytes (even with text=True), str or None.
        partial = "".join(
            chunk if chunk.endswith("\n") else chunk + "\n"
            for chunk in (
                _timeout_stream(exc.stdout), _timeout_stream(exc.stderr)
            )
            if chunk
        )
        log_path.write_text(partial + f"TIMEOUT after {timeout_s}s\n")
        return PointResult(
            point=point,
            status="error",
            seconds=elapsed,
            seed=seed,
            **refs,
            message=f"ngspice timed out after {timeout_s}s",
        )
    elapsed = time.monotonic() - started
    log_path.write_text(output)

    measurements = parse_measurements(output)
    missing = [name for name in tb.measure if name not in measurements]
    first_error = next(
        (line.strip() for line in output.splitlines() if _ERROR_RE.match(line)), ""
    )
    bad_exit = returncode not in ACCEPTED_EXIT_CODES
    # float() accepts overflow such as "1e999" -> inf; a nonfinite measurement
    # is never a result. Kept in `measurements` (and the raw log) for debugging.
    nonfinite = [n for n, v in measurements.items() if not math.isfinite(v)]
    # A seeded point is reproducible evidence only if the simulator said it
    # applied the seed and printed the deck the draws were evaluated in.
    devices = expanded_devices(output) if seed is not None else ()
    seed_problem = ""
    if seed is not None and not seed_acknowledged(output, seed):
        seed_problem = (
            f"ngspice did not acknowledge seed {seed} "
            f"(no '{_SEED_ACK.format(seed)}' line): the point's random draws "
            "cannot be re-derived"
        )
    elif seed is not None and not devices:
        seed_problem = (
            f"ngspice printed no expanded deck for seed {seed} ('listing e' listed no "
            "device): the draw set was not captured"
        )

    if missing or bad_exit or first_error or nonfinite or seed_problem:
        # Raw log and any parsed measurements stay available for debugging,
        # but the point is never "ok": complete measurements do not excuse a
        # failed process or a fatal diagnostic.
        if first_error:
            message = first_error
            if bad_exit:
                message = f"ngspice exit {returncode}: {first_error}"
        elif bad_exit:
            message = f"ngspice exit {returncode}"
            if missing:
                message += ", measurements missing: " + ", ".join(missing)
        elif seed_problem:
            message = seed_problem
        else:
            message = f"ngspice exit {returncode}, no measurements parsed"
        if nonfinite and not (first_error or bad_exit):
            message = "nonfinite measurement(s): " + ", ".join(
                f"{n}={measurements[n]!r}" for n in nonfinite
            )
        elif nonfinite:
            message += "; nonfinite measurement(s): " + ", ".join(nonfinite)
        return PointResult(
            point=point,
            status="failed",
            measurements=measurements,
            missing=missing,
            seconds=elapsed,
            seed=seed,
            draw_set=devices,
            **refs,
            message=message,
        )

    return PointResult(
        point=point,
        status="ok",
        measurements=measurements,
        seconds=elapsed,
        seed=seed,
        draw_set=devices,
        **refs,
    )


def run_grid(
    tb: Testbench,
    pdk: Pdk,
    points: list[PvtPoint],
    workdir: Path,
    jobs: int = 1,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    on_result=None,
    log_dir: Path | None = None,
    num_threads: int = 0,
    extra_subckts: ExtraSubckts | None = None,
    seed: int | None = None,
) -> list[PointResult]:
    """Run every PVT point; results come back in grid order regardless of jobs.

    ``seed`` is passed to every point: each point is its own ngspice process,
    so one seed makes the whole grid reproducible. A Monte Carlo campaign
    over one point is one :func:`run_point` call per sample with its own
    seed, not a ``seed`` per grid.
    """
    # Refuse before any worker starts: points sharing an id would overwrite
    # each other's deck/log in the shared workdir and evidence directory.
    check_unique_artifact_ids(points)
    seed = validate_seed(seed)
    # Resolve once, up front, so every worker agrees on the same directories.
    workdir = absolute_path(workdir)
    log_dir = None if log_dir is None else absolute_path(log_dir)
    results: list[PointResult | None] = [None] * len(points)

    def _one(index_point):
        index, point = index_point
        result = run_point(
            tb, pdk, point, workdir, timeout_s=timeout_s, log_dir=log_dir,
            num_threads=num_threads, extra_subckts=extra_subckts, seed=seed,
        )
        results[index] = result
        if on_result is not None:
            on_result(result)
        return result

    if jobs <= 1:
        for item in enumerate(points):
            _one(item)
    else:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            list(pool.map(_one, enumerate(points)))

    return [r for r in results if r is not None]

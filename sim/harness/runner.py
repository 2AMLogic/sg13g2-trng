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

DISPATCH: :func:`run_grid` runs a one-point grid on this host, as before,
and hands a multi-point grid to the batch fleet as one ``klt sim`` deck-list
request (:mod:`harness.klt_request` holds the routing rule, the request and
the report contract).  Both backends mint their results through the same
:func:`result_from_output` -- so a seeded point is held to the same
acknowledgement and listing wherever it ran -- from the same deck
:func:`stage_point` composed; the fleet's report's job id rides every result
as ``dispatch`` into the record's ``environment.backend``.  A deck bound for
the fleet is composed ``portable`` (see :func:`compose_deck``); a failed
submission raises and is never replaced by a local run.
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
from dataclasses import dataclass, field, replace
from pathlib import Path
from collections.abc import Callable

from . import klt_request
from .corners import PvtPoint, check_unique_artifact_ids
from .pdk import Pdk
from .testbench import (
    FROZEN_DIRNAME,
    _reserved_param_message,
    Testbench,
    reserved_param_collisions,
    validate_fragment_param_ownership,
)

NGSPICE = "ngspice"
DEFAULT_TIMEOUT_S = 300

#: The environment variable a portable deck names the PDK root through.
PDK_ROOT_VAR = "PDK_ROOT"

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


def runner_ref(pdk: Pdk, rel: Path | str) -> str:
    """``$PDK_ROOT/<variant>/<rel>``: how a portable deck names a PDK file.

    ``klt sim`` ships a deck byte-for-byte and refuses an absolute PDK path
    it cannot stage (measured on klt 0.10.6: ``absolute `.lib` target ...
    cannot be staged without modifying the deck``), but leaves a ``$VAR``
    target to the executing host, which expands ``$PDK_ROOT`` in the
    sidecar copy it runs.  The variant directory is what the fleet image
    ships under its own ``$PDK_ROOT`` -- the same name ``models.pdk``
    selects -- so the deck stays valid wherever that layout holds.
    """
    return f"${PDK_ROOT_VAR}/{pdk.variant}/{Path(rel).as_posix()}"


def _hook_lines(lines: list[str], pdk: Pdk, portable: bool) -> list[str]:
    """``extra_subckts`` output, with the install's own directory respelled
    ``$PDK_ROOT/<variant>`` for a portable deck.  The hook keeps its one
    argument; a ``pre_osdi`` line it spelled against ``pdk.path`` therefore
    follows the ``.lib`` cards onto the fleet unchanged otherwise."""
    if not portable:
        return lines
    local = f"{absolute_path(pdk.path)}/"
    rooted = f"${PDK_ROOT_VAR}/{pdk.variant}/"
    return [line.replace(local, rooted) for line in lines]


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
    portable: bool = False,
    freeze_fragment: bool = False,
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

    ``portable`` changes only how the deck spells its file paths, so
    ``klt sim`` can ship it to the fleet byte-for-byte: the PDK's model
    library, its design include and every PDK path in the hook's lines
    become ``$PDK_ROOT/<variant>/...`` (:func:`runner_ref`), which the
    worker expands, and the testbench fragment is included under the relative
    ``frozen/`` directory (:func:`stage_point` puts the captured fragment
    there; ``klt sim`` stages it with the deck's closure). Every
    other line is identical to the absolute form this host runs.
    ``freeze_fragment`` uses the same relative stimulus include while keeping
    the installed PDK paths for a native ngspice run.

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

    def _pdk_file(path: Path, rel: str) -> str:
        return runner_ref(pdk, rel) if portable else str(absolute_path(path))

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
        design = _pdk_file(pdk.design_include, pdk.design_include_rel)
        lines.append(f'.include "{design}"')
    for section in point.corner.sections:
        model_lib = _pdk_file(pdk.model_lib, pdk.model_lib_rel)
        lines.append(f'.lib "{model_lib}" {section}')

    if extra_subckts is not None:
        lines += ["", *_hook_lines(extra_subckts(pdk), pdk, portable)]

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

    fragment = (
        f"{FROZEN_DIRNAME}/{tb.netlist.name}"
        if portable or freeze_fragment
        else absolute_path(tb.include_path)
    )
    lines += [
        "",
        "* ---- testbench ------------------------------------------------------",
        f'.include "{fragment}"',
        *tb.deck_lines,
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
    #: Where this point ran, as :func:`klt_request.dispatch_record` states
    #: it: empty until a grid dispatch filled it in.  A record reads the
    #: grid's one dispatch from its results (``report.build_record``); it is
    #: not repeated per point in ``as_dict``.
    dispatch: dict = field(default_factory=dict, repr=False, compare=False)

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


@dataclass
class StagedDeck:
    """A composed deck on disk, waiting for an engine -- this host's
    ``ngspice -b`` or a fleet worker -- to run it."""

    point: PvtPoint
    workdir: Path
    deck_path: Path
    #: The copy an evidence bundle keeps (``deck_path`` itself when the run
    #: is disposable).
    kept_deck: Path
    log_path: Path
    #: SHA-256 of the deck as written; a fleet report's ``deck_sha256`` is
    #: compared against it.
    deck_sha256: str
    measure_names: tuple[str, ...] = ()
    #: The seed the deck carries (``None``: unseeded); see STATISTICAL DRAWS.
    seed: int | None = None

    @property
    def refs(self) -> dict:
        return {
            "deck": self.kept_deck.name, "log": self.log_path.name,
            "deck_path": self.kept_deck, "log_path": self.log_path,
        }


def stage_point(
    tb: Testbench,
    pdk: Pdk,
    point: PvtPoint,
    workdir: Path,
    *,
    log_dir: Path | None = None,
    num_threads: int = 0,
    extra_subckts: ExtraSubckts | None = None,
    seed: int | None = None,
    portable: bool = False,
    freeze_fragment: bool = False,
) -> StagedDeck:
    """Compose one PVT point's deck and write it; run nothing.

    ``workdir`` holds the generated deck (scratch, disposable).
    ``log_dir`` -- when given -- is where the raw output lands as
    ``<corner-id>.log``; that is the ``sim/<slug>/corners/<record-id>/``
    directory a block's evidence convention should use. When it differs
    from ``workdir`` the composed deck is also retained there as
    ``<corner-id>.spice`` (a netlist snapshot alone does not freeze the
    generated model sections, ``.temp``, parameters and control block), and
    the result's ``deck`` names that retained copy. ``log_dir`` defaults to
    ``workdir`` so a throwaway run does not touch the evidence tree.

    ``seed`` -- see STATISTICAL DRAWS in the module docstring; an invalid
    seed raises ValueError before any directory is created.

    With ``portable`` or ``freeze_fragment``, stage the captured testbench
    fragment under ``frozen/`` beside both copies of the deck.
    """
    seed = validate_seed(seed)
    workdir = absolute_path(workdir)
    log_dir = workdir if log_dir is None else absolute_path(log_dir)
    deck_path = workdir / f"{point.corner_id}.spice"
    workdir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{point.corner_id}.log"
    if portable or freeze_fragment:
        tb = replace(tb, netlist_bytes=tb.captured_netlist())
    deck_text = compose_deck(
        tb, pdk, point, num_threads=num_threads, extra_subckts=extra_subckts,
        seed=seed, portable=portable, freeze_fragment=freeze_fragment,
    )
    if portable or freeze_fragment:
        contents = tb.captured_netlist()
        for directory in {workdir, log_dir}:
            fragment = directory / FROZEN_DIRNAME / tb.netlist.name
            fragment.parent.mkdir(exist_ok=True)
            if not fragment.exists():
                fragment.write_bytes(contents)
            elif fragment.read_bytes() != contents:
                raise ValueError(f"{tb.name}: retained fragment differs at {fragment}")
    deck_path.write_text(deck_text)
    kept_deck = deck_path
    if log_dir != workdir:
        kept_deck = log_dir / deck_path.name
        kept_deck.write_text(deck_text)
    return StagedDeck(
        point=point,
        workdir=workdir,
        deck_path=deck_path,
        kept_deck=kept_deck,
        log_path=log_path,
        deck_sha256=hashlib.sha256(deck_path.read_bytes()).hexdigest(),
        measure_names=tuple(tb.measure),
        seed=seed,
    )


def result_from_output(
    staged: StagedDeck, output: str, returncode: int, seconds: float
) -> PointResult:
    """Grade one run of ``staged``'s deck from what the engine printed.

    The one grading every backend shares: the local ``ngspice -b`` and a
    fleet worker's captured streams go through it alike, so a measurement
    means the same thing wherever it was taken and a seeded point is held
    to the same acknowledgement and listing.  ``output`` is the engine's
    stdout then stderr, which is also kept as the point's log. Never raises
    for simulation failure.
    """
    staged.log_path.write_text(output)
    point = staged.point
    seed = staged.seed
    measurements = parse_measurements(output)
    missing = [name for name in staged.measure_names if name not in measurements]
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
            seconds=seconds,
            seed=seed,
            draw_set=devices,
            **staged.refs,
            message=message,
        )

    return PointResult(
        point=point,
        status="ok",
        measurements=measurements,
        seconds=seconds,
        seed=seed,
        draw_set=devices,
        **staged.refs,
    )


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
    *,
    freeze_fragment: bool = False,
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
    ``freeze_fragment`` stages the stimulus beside both deck copies.

    ``seed`` -- see STATISTICAL DRAWS in the module docstring. A seeded
    point is ``ok`` only when ngspice acknowledged the seed and printed the
    expanded deck; otherwise it is ``failed`` with a message saying which is
    missing, because its draws could not be re-derived. An invalid seed
    raises ValueError before any directory is created.
    """
    staged = stage_point(
        tb, pdk, point, workdir, log_dir=log_dir, num_threads=num_threads,
        extra_subckts=extra_subckts, seed=seed, freeze_fragment=freeze_fragment,
    )

    started = time.monotonic()
    try:
        proc = subprocess.run(
            [NGSPICE, "-b", str(staged.deck_path)],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            cwd=staged.workdir,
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
        staged.log_path.write_text(partial + f"TIMEOUT after {timeout_s}s\n")
        return PointResult(
            point=staged.point,
            status="error",
            seconds=elapsed,
            seed=staged.seed,
            **staged.refs,
            message=f"ngspice timed out after {timeout_s}s",
        )
    elapsed = time.monotonic() - started
    return result_from_output(staged, output, returncode, elapsed)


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
    backend: str | None = None,
    outputs: tuple[str, ...] = (),
    submitter=None,
    *,
    monte_carlo_seeds: tuple[int, ...] | None = None,
) -> list[PointResult]:
    """Run every PVT point; results come back in grid order regardless of jobs.

    ``seed`` is passed to every PVT point. For a Monte Carlo campaign, pass
    ``monte_carlo_seeds`` instead: each point gets one deck per distinct seed
    in the given order, with a seed suffix on the artifact and unit ID.
    Routing counts the expanded decks. Batch sends the entire campaign in
    one request.

    ``backend`` selects where the grid runs (:func:`klt_request.route`):
    ``None`` keeps a one-point grid on this host's ``ngspice -b`` and sends
    a multi-point grid to the batch fleet as one ``klt sim`` deck-list
    request; ``"local"`` / ``"batch"`` say so explicitly.  ``jobs`` applies
    to the local path only -- the fleet's worker pool is the fleet's.
    ``outputs`` names the unit-relative files the decks write that must come
    back from the fleet; each is collected into ``<workdir>/<corner-id>/``.
    ``submitter`` replaces ``klt_request.submit`` (tests inject one); a
    failed submission raises :class:`klt_request.KltSimError` and nothing
    runs locally instead.  Every result carries the grid's dispatch record
    as ``dispatch``.  Local runs are unchanged: one ``ngspice -b`` per
    point, ``timeout_s`` each.
    """
    # Refuse before any worker starts: points sharing an id would overwrite
    # each other's deck/log in the shared workdir and evidence directory.
    check_unique_artifact_ids(points)
    seed = validate_seed(seed)
    if monte_carlo_seeds is not None:
        if seed is not None:
            raise ValueError("choose either seed or monte_carlo_seeds")
        if not monte_carlo_seeds or None in monte_carlo_seeds:
            raise ValueError("monte_carlo_seeds must contain at least one integer seed")
        for sample_seed in monte_carlo_seeds:
            validate_seed(sample_seed)
        if len(set(monte_carlo_seeds)) != len(monte_carlo_seeds):
            raise ValueError("monte_carlo_seeds must be distinct")
        points = [
            replace(point, sample_seed=sample_seed)
            for point in points
            for sample_seed in monte_carlo_seeds
        ]
    routing = klt_request.route(len(points), backend)
    # Resolve once, up front, so every worker agrees on the same directories.
    workdir = absolute_path(workdir)
    log_dir = None if log_dir is None else absolute_path(log_dir)
    if routing.backend == klt_request.BATCH:
        return _run_on_fleet(
            tb, pdk, points, workdir, timeout_s=timeout_s, on_result=on_result,
            log_dir=log_dir, num_threads=num_threads, extra_subckts=extra_subckts,
            seed=seed, outputs=outputs, submitter=submitter, routing=routing,
        )
    results: list[PointResult | None] = [None] * len(points)

    def _one(index_point):
        index, point = index_point
        point_workdir = (
            workdir / point.corner_id if point.sample_seed is not None else workdir
        )
        result = run_point(
            tb, pdk, point, point_workdir, timeout_s=timeout_s,
            log_dir=log_dir or workdir, num_threads=num_threads, extra_subckts=extra_subckts,
            seed=point.sample_seed if point.sample_seed is not None else seed,
        )
        result.dispatch = klt_request.dispatch_record(routing)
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


def _run_on_fleet(
    tb: Testbench,
    pdk: Pdk,
    points: list[PvtPoint],
    workdir: Path,
    *,
    timeout_s: int,
    on_result,
    log_dir: Path | None,
    num_threads: int,
    extra_subckts: ExtraSubckts | None,
    seed: int | None,
    outputs: tuple[str, ...],
    submitter,
    routing: "klt_request.Routing",
) -> list[PointResult]:
    """Stage every point's portable deck, submit the grid as one request,
    then grade each unit from the streams the fleet captured."""
    staged = [
        stage_point(
            tb, pdk, point, workdir, log_dir=log_dir, num_threads=num_threads,
            extra_subckts=extra_subckts, portable=True,
            seed=point.sample_seed if point.sample_seed is not None else seed,
        )
        for point in points
    ]
    units = [
        klt_request.DeckUnit(deck.point.corner_id, Path(deck.deck_path.name), outputs)
        for deck in staged
    ]
    request = klt_request.build_request(units, pdk=pdk, timeout_s=timeout_s)
    request_path = workdir / klt_request.REQUEST_FILENAME
    request_path.write_text(klt_request.request_text(request))
    outdir = workdir / klt_request.ARTIFACTS_DIRNAME
    submit = klt_request.submit if submitter is None else submitter
    report = submit(
        request_path,
        backend=klt_request.BATCH,
        outdir=outdir,
        capacity_wait_s=klt_request.DEFAULT_CAPACITY_WAIT_S,
    )
    dispatch = klt_request.dispatch_record(
        routing, report, capacity_wait_s=klt_request.DEFAULT_CAPACITY_WAIT_S
    )
    if log_dir is not None and log_dir != workdir:
        report_path = outdir / klt_request.REPORT_FILENAME
        shutil.copyfile(request_path, log_dir / klt_request.REQUEST_FILENAME)
        if report_path.is_file():
            shutil.copyfile(report_path, log_dir / klt_request.REPORT_FILENAME)

    results: list[PointResult] = []
    entries = klt_request.units_by_id(report)
    for deck, unit in zip(staged, units):
        outcome = klt_request.read_unit(entries, outdir, unit.id)
        result = _fleet_point_result(deck, outcome, timeout_s, workdir, unit.outputs)
        result.dispatch = dict(dispatch)
        if on_result is not None:
            on_result(result)
        results.append(result)
    return results


def _fleet_point_result(
    staged: StagedDeck,
    outcome: "klt_request.UnitOutcome | None",
    timeout_s: int,
    workdir: Path,
    outputs: tuple[str, ...],
) -> PointResult:
    """One point's result from its fleet unit; a point that did not run is
    an ``error`` result, never a missing one."""
    corner_id = staged.point.corner_id

    def _error(message: str, seconds: float = 0.0) -> PointResult:
        return PointResult(
            point=staged.point, status="error", seconds=seconds, seed=staged.seed,
            **staged.refs, message=message,
        )

    if outcome is None:
        return _error(f"klt sim report has no unit for {corner_id}")
    if outcome.deck_sha256 and outcome.deck_sha256 != staged.deck_sha256:
        staged.log_path.write_text(outcome.output)
        return _error(
            f"the fleet ran a different deck for {corner_id}: report deck_sha256 "
            f"{outcome.deck_sha256}, retained deck {staged.deck_sha256}"
        )
    if outcome.timed_out:
        staged.log_path.write_text(outcome.output + f"TIMEOUT after {timeout_s}s\n")
        result = _error(f"ngspice timed out after {timeout_s}s", outcome.seconds)
    elif outcome.exit_code is None:
        staged.log_path.write_text(outcome.output)
        why = outcome.message or "engine never launched"
        result = _error(f"klt sim did not run {corner_id}: {why}", outcome.seconds)
    else:
        result = result_from_output(
            staged, outcome.output, outcome.exit_code, outcome.seconds
        )

    missing = []
    errors = []
    for name in outputs:
        path = outcome.outputs.get(name)
        if path is None or name in outcome.missing_outputs:
            missing.append(name)
            continue
        collected = workdir / corner_id / name
        try:
            collected.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, collected)
        except FileNotFoundError:
            missing.append(name)
        except OSError as exc:
            errors.append(f"could not collect output {name}: {exc}")
    if missing:
        errors.append("missing requested output(s): " + ", ".join(missing))
    if errors:
        result.status = "error"
        result.message = "; ".join(filter(None, [result.message, *errors]))
    return result

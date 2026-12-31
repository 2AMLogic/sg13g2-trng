"""SG13G2 binding for the generic harness core.

BLOCK-SPECIFIC. The generic core (:mod:`harness.pdk`, :mod:`harness.corners`,
:mod:`harness.runner`) knows nothing about IHP-Open-PDK beyond a ``.lib``
whose sections it selects by corner name.  This module supplies the three
things an SG13G2 deck needs that the core cannot know in advance, each
through a documented extension point rather than an edit to the core:

1. **Corner section names.**  ``cornerMOSlv.lib`` names its sections
   ``mos_tt`` / ``mos_ff`` / ``mos_ss`` / ``mos_fs`` / ``mos_sf`` and ships a
   ``*_mismatch`` twin of each that additionally includes the ``agauss``
   mismatch libraries.  :func:`register_corners` rebinds the built-in
   ``tt``/``ff``/``ss``/``fs``/``sf`` corners to those sections
   (:func:`corners.register_corner`) and registers the mismatch twins,
   marked ``statistical`` because every device in them draws ``agauss``
   values, plus the ``mos_mismatch`` and ``smoke`` sets.
2. **The release marker.**  The core reads a ``SOURCES`` file for the PDK
   revision; IHP-Open-PDK installs record theirs in ``.fetched-version``.
   :class:`Sg13g2Pdk` subclasses :class:`harness.pdk.Pdk` so ``version`` is
   the release the ``pdk_version`` pin in ``sim/toolchain.json`` compares
   against.
3. **OSDI.**  SG13G2's MOS, resistor and varactor models are Verilog-A and
   load from OSDI shared libraries that ngspice must ``pre_osdi`` before the
   circuit is parsed.  :func:`osdi_prelude` is the ``extra_subckts`` hook
   that injects those commands ahead of the testbench, and
   :func:`ngspice_osdi_support` probes whether the installed ngspice has the
   command at all.

Patterns carried over from the sibling SG13G2 canaries
(``2AMLogic/sg13g2-comparator/sim/harness/{pdk,runner}.py``,
``2AMLogic/sg13g2-ldo/sim/ldo-cmos5l-monte-carlo/runner-preamble.cir``): the
four-model OSDI list, ``.fetched-version`` as the release marker, the
ngspice floor of 46, and ``pre_osdi`` as the first control-block command
with an unquoted path.

Measured on ngspice-47 (2026-12-15): ``pre_`` commands run in a first pass
over every control block, before the circuit is parsed, wherever the block
sits in the deck; ``pre_osdi`` in ``.spiceinit`` or ``spinit`` is rejected
("no such command available") and does nothing.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import corners
from . import pdk as pdk_mod
from .runner import NGSPICE, NgspiceMissing

#: The open_pdks-shaped variant directory name (``PDK_ROOT/ihp-sg13g2``).
VARIANT = "ihp-sg13g2"

#: ``.lib`` sections of ``cornerMOSlv.lib`` for the sg13_lv (1.2 V) devices.
LV_SECTIONS: dict[str, str] = {
    "tt": "mos_tt",
    "ff": "mos_ff",
    "ss": "mos_ss",
    "fs": "mos_fs",
    "sf": "mos_sf",
}

#: OSDI models ``sg13_lv_nmos`` / ``sg13_lv_pmos`` load (PSP 103.6).
PSP103_OSDI: tuple[str, ...] = ("psp103.osdi", "psp103_nqs.osdi")

#: Every OSDI model the PDK's ngspice decks can need: the PSP103 pair, the
#: ``r3_cmc`` resistor model and the ``mosvar`` varactor model.
REQUIRED_OSDI: tuple[str, ...] = PSP103_OSDI + ("r3_cmc.osdi", "mosvar.osdi")

OSDI_DIR_REL = "libs.tech/ngspice/osdi"
RELEASE_MARKER = ".fetched-version"
MISMATCH_SUFFIX = "_mismatch"

#: Corner sets this module registers, by name.
SMOKE_SET = "smoke"
SMOKE_CORNERS: tuple[str, ...] = ("tt", "ss", "tt_mismatch")

_NO_SUCH_COMMAND = "no such command available"
_PROBE_DECK = """* sim/harness/sg13g2.py -- ngspice OSDI capability probe (no circuit is solved)
V1 1 0 1
R1 1 0 1k
.control
pre_osdi sg13g2-osdi-capability-probe.osdi
quit
.endc
.end
"""


class PrerequisiteMissing(Exception):
    """SG13G2 cannot be simulated here; ``reason`` says what is absent."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def register_corners() -> None:
    """Bind the generic process corners to SG13G2's ``sg13_lv`` sections and
    register the mismatch twins and this block's corner sets.  Idempotent."""
    for name, section in LV_SECTIONS.items():
        corners.register_corner(name, (section,), f"sg13g2 sg13_lv {section}")
    corners.register_corner_set("mos", tuple(LV_SECTIONS))
    for name, section in LV_SECTIONS.items():
        corners.register_corner(
            f"{name}{MISMATCH_SUFFIX}",
            (f"{section}{MISMATCH_SUFFIX}",),
            f"sg13g2 sg13_lv {section} with mismatch (agauss) includes",
            statistical=True,
        )
    corners.register_corner_set(
        "mos_mismatch", tuple(f"{name}{MISMATCH_SUFFIX}" for name in LV_SECTIONS)
    )
    corners.register_corner_set(SMOKE_SET, SMOKE_CORNERS)


@dataclass(frozen=True)
class Sg13g2Pdk(pdk_mod.Pdk):
    """A located IHP-Open-PDK install as this block's decks need it."""

    #: Release recorded by the install's marker file (``"unknown"`` if none).
    release: str = "unknown"
    osdi_names: tuple[str, ...] = REQUIRED_OSDI

    @property
    def version(self) -> str:
        """The install's release -- what the ``pdk_version`` pin compares."""
        return self.release

    @property
    def osdi_dir(self) -> Path:
        return self.path / OSDI_DIR_REL

    def missing_osdi(self) -> list[str]:
        """Configured OSDI models absent from the install, in order."""
        return [
            name for name in self.osdi_names if not (self.osdi_dir / name).is_file()
        ]

    def pre_osdi_lines(self) -> list[str]:
        """A ``pre_osdi`` control command for every configured model.

        Paths stay unquoted: ``pre_osdi "/path"`` silently fails ngspice's
        argument parsing for this command (sg13g2-comparator, issue #8).
        """
        return [f"pre_osdi {self.osdi_dir / name}" for name in self.osdi_names]


def osdi_prelude(pdk: Sg13g2Pdk) -> list[str]:
    """``extra_subckts`` hook for ``runner.compose_deck`` / ``run_point``.

    Returns a ``.control`` block holding only :meth:`Sg13g2Pdk.pre_osdi_lines`.
    ngspice executes ``pre_`` commands in a first pass over each control
    block, before the circuit is parsed, wherever the block sits in the deck,
    so this block -- which the harness places among the model lines, ahead of
    the testbench include -- loads the OSDI models before the first
    ``sg13_lv_*`` subcircuit is expanded.  An empty list when the PDK
    config names no OSDI model.
    """
    lines = pdk.pre_osdi_lines()
    return [".control", *lines, ".endc"] if lines else []


def _names(value: object, source: Path) -> tuple[str, ...]:
    if value is None:
        return REQUIRED_OSDI
    if not isinstance(value, list) or not all(
        isinstance(v, str) and v.strip() for v in value
    ):
        raise pdk_mod.PdkConfigError(
            f"{source}: 'osdi' must be an array of non-blank strings"
        )
    return tuple(value)


def read_release(path: Path, marker: str = RELEASE_MARKER) -> str:
    """Release a variant directory records in ``marker`` (first line), or
    ``"unknown"`` when the marker is missing or blank."""
    try:
        text = (Path(path) / marker).read_text().strip()
    except (OSError, UnicodeDecodeError):
        return "unknown"
    return text.splitlines()[0].strip() if text else "unknown"


def find_sg13g2_pdk(sim_dir: Path | None = None) -> Sg13g2Pdk:
    """Locate the PDK through the core's resolution order and bind it to SG13G2."""
    sim_dir = Path(sim_dir or pdk_mod.SIM_DIR)
    config = pdk_mod._load_config(sim_dir)
    osdi_names = _names(config.get("osdi"), sim_dir / pdk_mod.CONFIG_FILENAME)
    marker = config.get("release_marker", RELEASE_MARKER)
    if not isinstance(marker, str) or not marker.strip():
        raise pdk_mod.PdkConfigError(
            f"{sim_dir}: 'release_marker' must be a non-blank string"
        )
    base = pdk_mod.find_pdk(sim_dir)
    return Sg13g2Pdk(
        name=base.name,
        path=base.path,
        variant=base.variant,
        source=base.source,
        model_lib_rel=base.model_lib_rel,
        design_include_rel=base.design_include_rel,
        release=read_release(base.path, marker),
        osdi_names=osdi_names,
    )


def ngspice_osdi_support(
    *,
    which=shutil.which,
    run=subprocess.run,
    timeout_s: int = 60,
) -> tuple[bool, str]:
    """Does the installed ngspice have the ``pre_osdi`` command?

    Returns ``(supported, detail)``.  A missing simulator raises
    :class:`harness.runner.NgspiceMissing`.  The probe runs a two-element
    deck whose control block issues ``pre_osdi`` on a nonexistent file and
    quits: an ngspice built without OSDI answers ``pre_osdi: no such command
    available``, whatever file is named; one built with it reports the
    missing file instead (or loads nothing and exits).
    """
    exe = which(NGSPICE)
    if not exe:
        raise NgspiceMissing(f"{NGSPICE} not found on PATH")
    with tempfile.TemporaryDirectory() as scratch:
        deck = Path(scratch) / "osdi_probe.sp"
        deck.write_text(_PROBE_DECK)
        try:
            proc = run(
                [exe, "-b", str(deck)],
                capture_output=True,
                text=True,
                timeout=timeout_s,
                cwd=scratch,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"ngspice OSDI capability probe timed out after {timeout_s}s"
            ) from exc
    for line in f"{proc.stdout}\n{proc.stderr}".splitlines():
        if "pre_osdi" in line and _NO_SUCH_COMMAND in line:
            return False, line.strip()
    return True, f"pre_osdi command available (exit {proc.returncode})"


def osdi_status(pdk: Sg13g2Pdk, support: tuple[bool, str]) -> list[str]:
    """Reasons this PDK cannot be simulated on this ngspice (empty: it can)."""
    problems: list[str] = []
    missing = pdk.missing_osdi()
    if missing:
        problems.append(
            f"PDK {pdk.path} lacks OSDI model(s) {', '.join(missing)} under {pdk.osdi_dir}"
        )
    if not support[0]:
        problems.append(
            "the installed ngspice has no pre_osdi command, so it cannot load SG13G2's "
            f"Verilog-A device models ({support[1]})"
        )
    return problems


def prerequisites(
    sim_dir: Path,
    *,
    which=shutil.which,
    pdk_finder=find_sg13g2_pdk,
    osdi_support=None,
) -> dict:
    """Resolve everything an SG13G2 analog runner needs, or raise
    :class:`PrerequisiteMissing`.

    A missing simulator and a missing PDK are reported together.  A malformed
    PDK configuration raises :class:`harness.pdk.PdkConfigError` whether or not
    the simulator is present.  OSDI support is probed only once both resolve.
    """
    missing = []
    if not which(NGSPICE):
        missing.append(f"{NGSPICE} not found on PATH")
    try:
        pdk = pdk_finder(sim_dir)
    except pdk_mod.PdkNotFound as exc:
        missing.append(f"the IHP-Open-PDK sg13g2 install was not located: {exc}")
    if missing:
        raise PrerequisiteMissing("; ".join(missing))
    support = osdi_support() if osdi_support is not None else ngspice_osdi_support()
    problems = osdi_status(pdk, support)
    if problems:
        raise PrerequisiteMissing("; ".join(problems))
    return {"pdk": pdk, "osdi_support": support}


__all__ = [
    "LV_SECTIONS",
    "PSP103_OSDI",
    "PrerequisiteMissing",
    "REQUIRED_OSDI",
    "SMOKE_CORNERS",
    "SMOKE_SET",
    "Sg13g2Pdk",
    "find_sg13g2_pdk",
    "ngspice_osdi_support",
    "osdi_prelude",
    "osdi_status",
    "prerequisites",
    "read_release",
    "register_corners",
]

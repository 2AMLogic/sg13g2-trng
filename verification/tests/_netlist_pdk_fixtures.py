"""Fixtures shared by ``test_gate_level.py`` and ``test_throughput.py``.

Not a test module (the name must not match ``test*.py``). The gate-level
and the throughput runner bind the same netlist, resolve the same PDK
release and cell models and read the same ``klt`` and ``vvp`` versions
before anything is simulated, so both test modules pin their refusals to
the same inputs: the files the netlist binding reads, a temporary PDK
install, a ``which`` that finds every tool, and the tools' version output.
They live here so that one edit reaches both suites.

The six paths are spelled out, not read from ``gate_level.py``, and the
repository root is resolved from this file's location. ``fake_pdk`` takes
the PDK names from ``verification/gate_level.py``, so the importing test
module puts ``verification/`` on ``sys.path`` first.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import gate_level as gl

REPO_ROOT = Path(__file__).resolve().parents[2]
BOUND_TREE = (
    "flow/synthesize-request.json",
    "flow/synthesize-report.json",
    "flow/trng_digital_synth.v",
    "rtl/trng_digital.v",
    "rtl/trng_conditioner.v",
    "rtl/trng_health_test.v",
)
FOUND = lambda name: f"/usr/bin/{name}"  # noqa: E731


def copy_tree(tmp: Path) -> Path:
    """A copy of the files the netlist binding reads, under ``tmp``."""
    for rel in BOUND_TREE:
        (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / rel, tmp / rel)
    return tmp


def fake_run(argv, **kwargs) -> subprocess.CompletedProcess:
    kind = "runtime " if Path(argv[0]).name == "vvp" else ""
    line = f"Icarus Verilog {kind}version 13.0 (stable) (v13_0)\n" if argv[1] == "-V" else "klt 0.10.10\n"
    return subprocess.CompletedProcess(argv, 0, stdout=line, stderr="")


def fake_pdk(tmp: Path, release: str = "0.3.0") -> Path:
    """A PDK root holding an ``ihp-sg13g2`` variant with the release marker
    and the two cell-model files."""
    variant = tmp / "pdk" / gl.PDK_VARIANT
    models = variant / "libs.ref" / gl.CELL_LIBRARY / "verilog"
    models.mkdir(parents=True)
    for name in gl.CELL_MODELS:
        (models / name).write_text(f"// {name}\n")
    if release is not None:
        (variant / gl.RELEASE_MARKER).write_text(release + "\n")
    return tmp / "pdk"

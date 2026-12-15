"""A fake IHP-Open-PDK tree for hermetic tests of the SG13G2 binding.

The fake mirrors the real install's file names, ``.lib`` section names and
nested relative includes (``cornerMOSlv.lib`` -> ``sg13g2_moslv_mod.lib`` ->
``sg13g2_moslv_parm.lib``, and the ``*_mismatch`` twins), so the same deck
the real PDK composes against composes and runs here -- but every device is
an ordinary level-1 MOSFET, so no OSDI model is needed.  The corner sections
scale the threshold voltage so the process corners and the ``agauss``
mismatch includes really move the ring period.
"""

from __future__ import annotations

import os
from pathlib import Path

VARIANT = "ihp-sg13g2"
MODELS = "libs.tech/ngspice/models"
OSDI = "libs.tech/ngspice/osdi"

_LEVELS = {"tt": 1.0, "ss": 1.4, "ff": 0.8, "fs": 0.85, "sf": 1.3}

_MOD = """.param SWSOA = 0
.subckt sg13_lv_nmos d g s b
+ w=0.35u l=0.34u ng=1 m=1 mm_ok=1 as=0 ad=0 pd=0 ps=0
.include sg13g2_moslv_parm.lib
MN d g s b sg13g2_lv_nmos_psp w='w' l='l' m='m'
.ends

.subckt sg13_lv_pmos d g s b
+ w=0.35u l=0.28u ng=1 m=1 mm_ok=1 as=0 ad=0 pd=0 ps=0
.include sg13g2_moslv_parm.lib
MP d g s b sg13g2_lv_pmos_psp w='w' l='l' m='m'
.ends
"""

_MOD_MISMATCH = """.param SWSOA = 0
.subckt sg13_lv_nmos d g s b
+ w=0.35u l=0.34u ng=1 m=1 mm_ok=1 as=0 ad=0 pd=0 ps=0
.include sg13g2_moslv_parm.lib
MN d g s b sg13g2_lv_nmos_psp w='agauss(w, sg13g2_lv_nmos_dw_mm, (mm_ok != 1 ? 0 : 1))'
+ l='agauss(l, sg13g2_lv_nmos_dl_mm, (mm_ok != 1 ? 0 : 1))' m='m'
.ends

.subckt sg13_lv_pmos d g s b
+ w=0.35u l=0.28u ng=1 m=1 mm_ok=1 as=0 ad=0 pd=0 ps=0
.include sg13g2_moslv_parm.lib
MP d g s b sg13g2_lv_pmos_psp w='agauss(w, sg13g2_lv_pmos_dw_mm, (mm_ok != 1 ? 0 : 1))'
+ l='agauss(l, sg13g2_lv_pmos_dl_mm, (mm_ok != 1 ? 0 : 1))' m='m'
.ends
"""

_MISMATCH = """.param sg13g2_lv_nmos_delvto_mm = 0.02
.param sg13g2_lv_nmos_dw_mm = 40e-9
.param sg13g2_lv_nmos_dl_mm = 20e-9
.param sg13g2_lv_pmos_delvto_mm = 0.02
.param sg13g2_lv_pmos_dw_mm = 40e-9
.param sg13g2_lv_pmos_dl_mm = 20e-9
"""

#: Level-1 stand-ins with gate-overlap and junction capacitances, so every
#: ring node has a capacitance to charge (an ideal level-1 ring has none and
#: ngspice refuses its first transient timepoint).
_PARM = """.model sg13g2_lv_nmos_psp nmos level=1 vto='0.45*sg13g2_lv_nmos_ctl' kp=300u lambda=0.1 gamma=0.6 phi=0.8
+ cgso=200p cgdo=200p cgbo=100p cj=1m mj=0.5 cjsw=300u mjsw=0.5
.model sg13g2_lv_pmos_psp pmos level=1 vto='-0.45*sg13g2_lv_pmos_ctl' kp=150u lambda=0.2 gamma=0.6 phi=0.8
+ cgso=200p cgdo=200p cgbo=100p cj=1m mj=0.5 cjsw=300u mjsw=0.5
"""


def _corner_lib() -> str:
    out = []
    for name, scale in _LEVELS.items():
        for suffix, includes in (
            ("", ["sg13g2_moslv_mod.lib"]),
            (
                "_mismatch",
                ["sg13g2_moslv_mismatch.lib", "sg13g2_moslv_mod_mismatch.lib"],
            ),
        ):
            out.append(f".LIB mos_{name}{suffix}")
            out.append(f"  .param sg13g2_lv_nmos_ctl = {scale}")
            out.append(f"  .param sg13g2_lv_pmos_ctl = {1.0 + (scale - 1.0) * 0.5}")
            out += [f"  .include {inc}" for inc in includes]
            out.append(f".ENDL mos_{name}{suffix}")
    return "\n".join(out) + "\n"


def write_fake_pdk(
    root: Path,
    *,
    release: str = "0.3.0",
    osdi=("psp103.osdi", "psp103_nqs.osdi", "r3_cmc.osdi", "mosvar.osdi"),
) -> Path:
    """Write the fake install under ``root`` and return its variant directory."""
    variant = Path(root) / VARIANT
    models = variant / MODELS
    models.mkdir(parents=True)
    (models / "cornerMOSlv.lib").write_text(_corner_lib())
    (models / "sg13g2_moslv_mod.lib").write_text(_MOD)
    (models / "sg13g2_moslv_mod_mismatch.lib").write_text(_MOD_MISMATCH)
    (models / "sg13g2_moslv_mismatch.lib").write_text(_MISMATCH)
    (models / "sg13g2_moslv_parm.lib").write_text(_PARM)
    if release:
        (variant / ".fetched-version").write_text(release + "\n")
    if osdi:
        osdi_dir = variant / OSDI
        osdi_dir.mkdir(parents=True)
        for name in osdi:
            (osdi_dir / name).write_bytes(b"not a real osdi library\n")
    return variant


class env:
    """Context manager pinning the fake install as ``SG13G2_PDK_PATH`` and
    clearing the other discovery variables the core would consult."""

    def __init__(self, variant: Path) -> None:
        self.variant = variant
        self._saved: dict[str, str | None] = {}

    def __enter__(self) -> Path:
        for key in ("SG13G2_PDK_PATH", "PDK_ROOT", "PDK"):
            self._saved[key] = os.environ.pop(key, None)
        os.environ["SG13G2_PDK_PATH"] = str(self.variant)
        return self.variant

    def __exit__(self, *exc) -> None:
        os.environ.pop("SG13G2_PDK_PATH", None)
        for key, value in self._saved.items():
            if value is not None:
                os.environ[key] = value

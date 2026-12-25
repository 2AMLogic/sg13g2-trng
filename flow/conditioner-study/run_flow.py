#!/usr/bin/env python3
"""Regenerate the study's synthesis and STA records (issue #82).

Run from anywhere; needs the IHP PDK, Yosys, OpenROAD and ``uvx``:

    python3 flow/conditioner-study/run_flow.py

For each configuration it writes ``requests/<name>.{synthesize,sta}.json``,
runs them with the ``klt`` commit pinned in ``layout/toolchain.json``, and
writes ``reports/`` and ``netlists/``. The synthesis settings are those of
``flow/synthesize-request.json`` and the timing constraints those of
``flow/sta-request.json``, except the wire-load model, which is picked from
the mapped area by the library's own ``4_metls_routing`` table -- the rule the
existing request records.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

STUDY = Path(__file__).resolve().parent
REPO = STUDY.parent.parent
BUILD = REPO / "flow" / "build" / "conditioner-study"
STUDY_REL = STUDY.relative_to(REPO).as_posix()

# name -> (top module, sources relative to requests/)
CONFIGS = {
    "trng_conditioner": ("trng_conditioner", ["../../../rtl/trng_conditioner.v"]),
    **{
        f"aes_cbcmac_{width}_{sbox}": (
            f"aes_cbcmac_{width}",
            [f"../rtl/aes_cbcmac_{width}.v", "../rtl/aes_common.v", f"../rtl/aes_sbox_{sbox}.v"],
        )
        for width in ("w8", "w32")
        for sbox in ("composite", "table")
    },
}

# Upper area bound (um^2) of each model, from wire_load_selection("4_metls_routing").
WIRE_LOADS = (
    (635, "0_1k"), (3175, "0_5k"), (6350, "1k"), (12701, "2k"), 
    (31752, "5k"), (63504, "10k"), (190512, "30k"),
)


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n")


def main() -> int:
    pin = json.loads((REPO / "layout" / "toolchain.json").read_text())["klt_install"]
    klt = ["uvx", "--from", pin, "klt"]
    env = dict(os.environ)
    env.setdefault("PDK_ROOT", str(Path.home() / "share" / "pdk"))
    base = json.loads((REPO / "flow" / "synthesize-request.json").read_text())
    base_sta = json.loads((REPO / "flow" / "sta-request.json").read_text())
    for directory in ("requests", "reports", "netlists"):
        (STUDY / directory).mkdir(exist_ok=True)

    def run(command: str, request: Path) -> dict:
        done = subprocess.run(
            [*klt, command, request.relative_to(REPO).as_posix(), "--format", "json"],
            cwd=REPO, env=env, capture_output=True, text=True,
        )
        if done.returncode:
            raise SystemExit(f"klt {command} {request.name}: exit {done.returncode}\n{done.stdout}{done.stderr}")
        (STUDY / "reports" / f"{request.stem}.json").write_text(done.stdout)
        return json.loads(done.stdout)

    for name, (top, sources) in CONFIGS.items():
        request = STUDY / "requests" / f"{name}.synthesize.json"
        output = BUILD / name
        write_json(request, {
            **{k: v for k, v in base.items() if k != "_comment"},
            "sources": sources,
            "hdl_toplevel": top,
            "outputs": {"dir": os.path.relpath(output, request.parent)},
        })
        shutil.rmtree(output, ignore_errors=True)
        report = run("synthesize", request)
        netlist = STUDY / "netlists" / f"{name}_synth.v"
        shutil.copyfile(output / f"{top}_synth.v", netlist)

        area = report["area_um2"]
        model = next(m for bound, m in WIRE_LOADS if area < bound)
        sta = STUDY / "requests" / f"{name}.sta.json"
        write_json(sta, {
            **base_sta,
            "verilog": f"../netlists/{netlist.name}",
            "hdl_toplevel": top,
            "constraints": {**base_sta["constraints"], "wire_load_model": model},
        })
        timing = run("sta", sta)
        print(name, report["status"], report["instance_count"], area, model, timing["status"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

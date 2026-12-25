#!/usr/bin/env python3
"""Place and route ``trng_digital`` and read the routed result (issue #80).

One command, from the repository root::

    python3 flow/par/run.py

It runs, with the ``klt`` commit pinned in ``layout/toolchain.json`` (through
``uvx``, never the ``klt`` on ``PATH``): place-and-route of
``flow/trng_digital_synth.v`` with the ``sg13g2`` power preset, post-route
STA at the three library corners, extraction, gate-level LVS, the ERC supply
and tie read and DRC, then the two negative controls that need the tools (a
route with no ``power`` block, and an ERC tie declaration that nothing can
satisfy). The routed artifacts and reports are committed under ``flow/par/``;
``record.json`` binds them by SHA-256, and ``check_record.py`` judges them.

The run needs IHP-Open-PDK ``ihp-sg13g2`` (the release in
``sim/toolchain.json``) and an ``openroad`` on ``PATH``. Routing is one
single-threaded local job of about five minutes, twice (with and without the
power grid). Standard library only.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import check_record

PAR_DIR = Path(__file__).resolve().parent
ROOT = PAR_DIR.parents[1]
BUILD = ROOT / "flow" / "build" / "par"
TOP = "trng_digital"

#: Committed routed artifacts, by the name place-and-route gives them.
ARTIFACTS = (
    f"{TOP}.def",
    f"{TOP}.gds",
    f"{TOP}.v",
    f"{TOP}_route.spef",
)


def main() -> int:
    pin = json.loads((ROOT / "layout" / "toolchain.json").read_text())["klt_install"]
    env = dict(os.environ)

    def klt(args: list[str], ok: tuple[int, ...] = (0,)) -> str:
        cmd = ["uvx", "--from", pin, "klt", *args]
        print("+ klt", " ".join(args), file=sys.stderr, flush=True)
        done = subprocess.run(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True)
        if done.returncode not in ok:
            sys.stderr.write(done.stdout[-4000:])
            raise SystemExit(f"klt {args[0]} exited {done.returncode}, expected {ok}")
        return done.stdout

    if not env.get("PDK_ROOT"):
        found = klt(["pdk", "find", "--pdk", "ihp-sg13g2", "--format", "json"])
        env["PDK_ROOT"] = json.loads(found)["root"]

    def write_report(name: str, text: str, replace: tuple[tuple[str, str], ...] = ()) -> None:
        # Host paths only: repository paths become repo-relative.
        for old, new in (*replace, (str(ROOT) + "/", ""), (env["PDK_ROOT"], "$PDK_ROOT")):
            text = text.replace(old, new)
        (PAR_DIR / name).write_text(text if text.endswith("\n") else text + "\n")

    # place-and-route refuses a populated outputs.dir.
    shutil.rmtree(BUILD, ignore_errors=True)
    shutil.rmtree(PAR_DIR / "route", ignore_errors=True)
    BUILD.mkdir(parents=True)
    (PAR_DIR / "route").mkdir()

    par = klt(["place-and-route", "flow/par/request-par.json", "--format", "json"])
    for name in ARTIFACTS:
        shutil.copyfile(BUILD / "route" / name, PAR_DIR / "route" / name)
    scratch = [(f"{BUILD}/route/{name}", f"flow/par/route/{name}") for name in ARTIFACTS]
    write_report("par.json", par, tuple(scratch))

    write_report("sta.json", klt(["sta", "flow/par/request-sta.json", "--format", "json"]))
    write_report(
        "extract.json",
        klt([
            "extract", f"flow/par/route/{TOP}.gds", "--deck", "sg13g2",
            "--abstract-cells", "sg13g2_*", "--def-net-names",
            "-o", f"flow/par/route/{TOP}.gate.spice", "--format", "json",
        ]),
    )
    write_report("lvs.json", klt(["lvs", "flow/par/request-lvs.json", "--format", "json"]))

    # --findings-only skips the antenna half, so a clean run exits 4 (antenna
    # not graded) and a connectivity finding exits 3; both write the report.
    def erc(spec: str, out: str) -> None:
        klt([
            "erc", f"flow/par/route/{TOP}.gds", spec, "--top", TOP,
            "--findings-only", "--compact", "-o", out, "--format", "json",
        ], ok=(3, 4))

    erc("flow/par/erc-spec.json", str(BUILD / "erc.json"))
    write_report("erc.json", (BUILD / "erc.json").read_text())
    write_report(
        "drc.json",
        klt(["drc", f"flow/par/route/{TOP}.gds", "--deck", "sg13g2", "--format", "json"]),
    )

    # Negative control: the same request without the power block.
    nopower = klt(["place-and-route", "flow/par/request-par-nopower.json", "--format", "json"])
    write_report("control-nopower.json", nopower)

    # Negative control: the tie read is not vacuous. An n-well tap required to
    # sit under a layer the design never draws cannot exist.
    spec = json.loads((PAR_DIR / "erc-spec.json").read_text())
    for tie in spec["ties"]:
        if tie["name"] == "nwell_vdd":
            tie["tap_requires"] = ["31/0", "250/0"]
    (BUILD / "erc-spec-notie.json").write_text(json.dumps(spec))
    erc(str(BUILD / "erc-spec-notie.json"), str(BUILD / "erc-notie.json"))
    write_report("control-erc-notie.json", (BUILD / "erc-notie.json").read_text())

    check_record.write_record(ROOT)
    return check_record.main([])


if __name__ == "__main__":
    sys.exit(main())

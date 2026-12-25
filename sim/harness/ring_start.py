"""The start condition of a ring whose ``out`` pin is not a loop node.

The stimulus fragments that drive ``Xr ... sro_ring`` break the ring's
symmetry with ``.ic v(out)=0``.  Behind an output stage ``out`` is outside
the loop, so that line reaches no loop node and the noise-free ring may sit at
its metastable point.  The node to force is read from the netlist itself, not
declared beside it, so no ring can be benched with a start that misses its
loop (the sampler bench takes any netlist by path).
"""

from __future__ import annotations


def start_lines(netlist: str) -> tuple[str, ...]:
    """The deck lines a ring netlist needs beyond ``.ic v(out)=0``: none when
    a delay cell of ``sro_ring`` drives ``out``, otherwise an ``.ic`` on the
    first cell's output inside the instance ``Xr``.  A netlist with no delay
    cell in ``sro_ring`` is refused."""
    outputs: list[str] = []
    inside = False
    for line in netlist.splitlines():
        tokens = line.lower().split()
        if not tokens:
            continue
        if tokens[0] == ".subckt":
            inside = tokens[1:2] == ["sro_ring"]
        elif tokens[0] == ".ends":
            inside = False
        elif inside and tokens[0].startswith("x") and "sro_cell" in tokens[4:5]:
            outputs.append(tokens[1])
    if not outputs:
        raise ValueError("sro_ring holds no sro_cell stage: there is no loop node to start")
    return () if "out" in outputs else (f".ic v(xr.{outputs[0]})=0",)

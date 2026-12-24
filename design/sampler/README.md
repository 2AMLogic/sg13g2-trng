# Sampler cell

Candidate per-ring sampler for the XOR-combined starved-ring array of
[`DR-0001`](../../spec/decision-records/DR-0001-target-spec.md), committed
as a hand-written SPICE netlist so the paired setup/hold aperture bench
(`sim/sampler-aperture/`, issue #31) has a cell to measure. It is a
**characterization target, not a ratified design**: no xschem schematic, no
layout and no spec row stands behind it yet.

[`sampler.sp`](sampler.sp) defines one subcircuit, `sampler d clk q vdd PARAMS:
mm_ok=1`: a transmission-gate master-slave D flip-flop with its own data
input buffer, clock input buffer and output buffer, 28 `sg13_lv` devices, the
only device family [`DR-0001` §9](../../spec/decision-records/DR-0001-target-spec.md)
allows. One raw sample is taken per rising edge of `clk`; `q` is the sampled
bit. `mm_ok` (default 1, the PDK's own) reaches every device: under a
`*_mismatch` model section 1 lets each device draw its local-mismatch values
and 0 holds them at nominal, which is how the bench's mismatch mode
([below](#what-the-bench-measures)) draws this cell and not the ring.

## Why a custom cell, and why this one

- **The spec asks for one.** The sizing law's second constraint,
  `T₀ ≥ 2 · A_s · margin`, takes `A_s` from "the chosen sampler cell", and
  the baseline "uses a custom sampler" (`DR-0001` §3). Whether the library
  flip-flop `sg13g2_dfrbp_1` would serve "remains open pending equivalent
  paired timing evidence"; swapping it in would not answer the spec's open
  item 2, so it is not evaluated here.
- **A static latch, not a dynamic one.** The sample clock is 8.0 MHz, so a
  captured value is held for 125 ns between edges at up to 125 °C. A dynamic
  or true-single-phase-clock stage would hold that value on leakage; two
  static transmission-gate latches hold it through a feedback gate. The
  price is two devices per gate and both clock phases, which the clock
  buffer below provides.
- **An input buffer in front of the latch.** The ring node it samples is a
  series-starved inverter output that slews for 0.3–0.7 ns (10–90 %), and
  the starved cell drives it weakly. A minimum-size inverter is the smallest
  load that still isolates the latch: the ring sees one gate, the same as
  one ring stage sees, and no latch charge flows back into the ring through
  a transmission gate. Its gain also sharpens the slow edge before the
  latch's input gate sees it.

## Stages and device sizes

All lengths are 0.15 µm; a width is nMOS / pMOS.

| Stage | Devices | Size | What it does, and why this size |
|---|---|---|---|
| Data input buffer | 1 inverter | 0.15 / 0.30 µm | `di = NOT d`. Minimum size: it is the whole load the cell puts on the ring node, and its own delay is part of the setup time, so nothing is gained by making it larger. |
| Clock buffer, stage 1 | 1 inverter | 0.15 / 0.30 µm | `ca = NOT clk`. Minimum size so the CLK pin presents one gate to the clock tree; the spec allows an input at most 5 fF, and every ring has its own sampler on that tree. |
| Clock buffer, stage 2 | 1 inverter | 0.30 / 0.60 µm | `c0 = NOT ca`, the buffered clock with the pin's polarity. Double width: it drives four transmission-gate gates and stage 3, and turns the pin's 1 ns input slew into an edge of about 0.1 ns. |
| Clock buffer, stage 3 | 1 inverter | 0.30 / 0.60 µm | `c1 = NOT c0`, the complement, re-timed from `c0` so both phases leave a full-size stage with the same edge rate. It lags `c0` by one inverter delay; taking the complement from stage 1 instead would leave one phase with the pin's slow ramp. |
| Master latch | 2 transmission gates, 2 inverters | gates 0.15 / 0.30 µm, inverters 0.15 / 0.30 µm | Tracks `di` while `c0` is low through the input gate, holds through the feedback gate while `c0` is high. Minimum size throughout: the aperture is set by the hand-over between the two gates, not by drive, and minimum gates are the smallest load on the clock buffer. |
| Slave latch | 2 transmission gates, 2 inverters | as the master | Takes the master's output while `c0` is high, holds while `c0` is low. The slave's storage node `sa` carries the captured bit; the bench reads it as the cell's clock-to-Q. |
| Output buffer, stage 1 | 1 inverter | 0.30 / 0.60 µm | `q1 = NOT sc`. Its gate is the only load the buffer puts on the slave latch. |
| Output buffer, stage 2 | 1 inverter | 0.60 / 1.20 µm | `q = NOT q1 = sc`, the captured bit. Four times the minimum width to drive the spec's 50 fF output load in about 0.35 ns at the nominal tuple. |

Captured-bit path: `di = NOT d`, `ma = di`, `mb = NOT ma` (so `mb = d`),
`mc = NOT mb`, `sa = mb = d`, `sb = NOT sa`, `sc = NOT sb = d`,
`q = sc = d`. The master's input gate is on while `c1` is high and `c0`
low; its feedback gate, and the slave's input gate, are on while `c0` is
high; the slave's feedback gate is on while `c0` is low.

## Loading presented to the ring

The data pin is one minimum-size inverter gate and nothing else: no
transmission-gate junctions sit on the ring node, and no latch charge flows
back through the gate. What does change with the clock phase is the load
behind that gate, since the master's input gate connects the buffer's output
to the master while the clock is low and disconnects it while high, and with
it the ring edge's timing by a few picoseconds. The bench measures that shift
at every swept offset and bounds it (5 ps; the largest seen in
`sim/sampler-aperture/records/` is 4.2 ps, at the fast cold tuple). The
pin's load is measured three ways at each tuple: the ring's period with the
cell attached against the bare ring's, the charge the data source delivers
per full-swing transition when the pin is driven at the loaded ring node's
edge rates, and the power the cell draws from its own supply while its
master tracks the ring with the clock parked.

## What the bench measures

`sim/sampler-aperture/` drives the real five-stage ring (`design/starved-ring/`)
into the cell, sweeps the ring edge's arrival against one clock edge for a
rising and a falling data edge, and extracts, per fixed PVT tuple, the paired
setup and hold times, the resolution window `A_s` and the loaded ring period
`T₀`, then compares `T₀` with `2 · A_s · margin`. Its append-only records are
under `sim/sampler-aperture/records/`.

The clock pin is driven at the spec's slowest allowed input slew (1 ns,
10–90 %). That slew is why the clock buffer has three stages: it is the
worst case the boundary allows, and the cell has to work at it.

The bench's **mismatch mode** (issue #68, `--mismatch`) measures how the
local mismatch of these 28 minimum-size devices moves the window: seeded
draws under the corner's `mos_*_mismatch` section, with the ring held at
`mm_ok = 0` so the spread is the cell's alone, each window found by a
bracketing search instead of the 100-deck sweep, against a mismatch-off
control that must reproduce the record above and an `mm_ok = 0` negative
control. Its records sit beside the nominal ones under
`sim/sampler-aperture/records/`.

## Not decided here

The final sizing against local mismatch: the mismatch mode is a first
campaign of a few hundred draws at most and does not replace the 1000-draw
Monte Carlo the `CORNERS` row requires. Also not decided: the layout, the
comparison with the library flip-flop, the clock tree that fans `clk` out to
N samplers, and `N` itself. The bench characterizes the cell; it accepts
nothing.

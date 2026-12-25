# Starved delay cell and ring

Candidate delay cell for the XOR-combined starved-ring array of
[`DR-0001`](../../spec/decision-records/DR-0001-target-spec.md), committed
as a hand-written SPICE netlist fragment so the jitter-energy bench
(`sim/jitter-energy/`, issue #24) has a cell to measure. It is a
**characterization target, not a ratified design**: no xschem schematic, no
layout and no spec row stands behind it yet.

`[sro_ring.sp`](sro_ring.sp) defines two subcircuits:

| Subcircuit | What it is |
|---|---|
| `sro_cell in out vdd PARAMS: mm_ok=1` | The delay cell: one `sg13_lv` inverter with a weak nMOS in series with its pull-down and a weak pMOS in series with its pull-up |
| `sro_ring out vdd PARAMS: na=0 nt=2p mm_ok=1` | Five `sro_cell` in a loop, one noise source per node |

`mm_ok` (default 1, the PDK's own) reaches every device: under a `*_mismatch`
model section 1 lets each device draw its local-mismatch values and 0 holds
them at nominal. The sampler-aperture bench's mismatch mode
([`sim/sampler-aperture/`](../../sim/sampler-aperture/), issue #68) passes 0,
so the window spread it measures is the sampler's alone.

## Device sizes and the reason for each

| Device | Size (W / L) | Reason |
|---|---|---|
| `XMN`, `sg13_lv_nmos`, the inverter's nMOS | 0.15 µm / 0.15 µm | Minimum drawn width and length. The energy switched per cycle enters the sizing law squared (`Q_array ∝ 1 / E_cycle²`), and the switched capacitance is what sets `E_cycle`, so the switching devices are as small as the PDK draws. |
| `XMP`, `sg13_lv_pmos`, the inverter's pMOS | 0.30 µm / 0.15 µm | Twice the nMOS width: at roughly half the electron mobility this balances the rise and the fall, so both transitions cross the threshold at about the same slew and one noise amplitude per node serves both. |
| `XMSN`, `sg13_lv_nmos`, the pull-down starve | 0.15 µm / 0.50 µm, gate at `VDD` | The series starve. Minimum width and a 0.5 µm channel cut the pull-down current to about a fifth of the plain inverter's, which slows the edge. At fixed switched capacitance and supply a slower edge raises the jitter-energy constant `a` (more timing jitter for the same energy per cycle), and `a` is the constant the RATE row needs. The gate sits at the rail: the block has no bias generator, so the starve ratio is set by geometry alone. |
| `XMSP`, `sg13_lv_pmos`, the pull-up starve | 0.15 µm / 0.50 µm, gate at `VSS` | The same starve on the pull-up side, for the same reason and with the same size so the cell stays symmetric. |

A 1.0 µm starve was tried and set aside: at `mos_ss` / 125 °C / 1.08 V the
ring then runs slower than 2.7 ns per period, further from any sampler than
the design needs.

## Stage count: five

- **Five** is the stage count of `DR-0001` "First-cut sizing", the row the
  planning window is stated for. It is odd, so the ring has no stable state.
- **Not three, when the cell was committed.** A three-stage starved ring
  only oscillates if the cell's small-signal gain sustains it; gf180-trng's
  did not (its first-cut sizing in `DR-0001` records why it shipped eleven
  stages). Five keeps the loop gain margin that a starved cell gives up, and
  was checked to start and run at all three fixed tuples.
- **Measured since.** On SG13G2 a three-stage ring of this cell starts with
  no forced initial condition at all three fixed tuples, noise-free and with
  the calibrated noise, and needs 3 to 4 rings for the 8.0 MHz floor where
  the five-stage ring needs 12. It is not the committed cell because, loaded
  by the candidate sampler, its output reaches only 80 to 87 % of VDD, so no
  aperture can be measured for it. The sweep and what it proposes are in
  [`DR-0002`](../../spec/decision-records/DR-0002-starved-ring-resize.md)
  (proposed); the candidates are below.
- **Not more.** Extra stages, like added load, buy period at the same
  `E_cycle` per cycle and each ring must still be slow enough for its
  sampler (sizing-law constraint 2). A slower ring period is bought with
  ring count, not with stage count.

## What it does

Measured in bring-up on ngspice-47 with IHP-Open-PDK 0.3.0 (2026-12-19),
noise-free, started with `.ic v(out)=0`; the recorded evidence is under
`sim/jitter-energy/records/`.

| Tuple | Period | Output high / low |
|---|---|---|
| `mos_tt` / 25 °C / 1.20 V | 1.01 ns | reaches both rails |
| `mos_ss` / 125 °C / 1.08 V | 1.79 ns | reaches both rails |
| `mos_ff` / −40 °C / 1.32 V | 0.64 ns | reaches both rails |

For comparison the smoke fixture's plain five-stage `sg13_lv` ring runs at
0.32 ns at the nominal point.

## The noise sources are the bench's, not the design's

A plain ngspice transient of the PSP models carries no device noise, so the
bench injects its own calibrated equivalent: one shunt-current `trnoise`
source per node, each in series with a 0 V sense source the bench reads the
delivered noise current from. `na` is that amplitude and `nt` its interval.
With `na=0`, the default, the sources are off and this netlist is the
physical, noise-free ring. The sources are part of the fragment because
they must sit on the ring's own nodes; they are documented in
`sim/harness/jitter_energy.py` and everything about them is recorded with
each run.

## Re-sizing candidates (issue #67)

[`candidates/`](candidates/) holds eight further cells with the same
interface, each a design netlist the jitter-energy bench measures unchanged
with `python3 -m harness.jitter_energy --candidate <name>` from `sim/`:

| Candidate | Stages | Starves (W / L) | What it varies | Rings at 8.0 MHz, nominal / slow-hot-low / fast-cold-high |
|---|---|---|---|---|
| `committed` | 5 | 0.15 / 0.50 µm | the cell above: the sweep's control | 12 / 12 / 12 |
| `l035-5s` | 5 | 0.15 / 0.35 µm | a shorter starve: a faster ring | 10 / 11 / 11 (the last record fails the white-band check) |
| `l050-3s` | 3 | 0.15 / 0.50 µm | the stage count alone | 3 / 4 / 3 |
| `l035-3s` | 3 | 0.15 / 0.35 µm | the stage count and the shorter starve | 3 / 3 / 3 (the last record fails the white-band check) |
| `l070-5s` | 5 | 0.15 / 0.70 µm | a longer starve: a slower ring | not measured |
| `l100w030-5s` | 5 | 0.30 / 1.00 µm | the 1.0 µm channel widened back to about the committed current | not measured |
| `l050-3s-ob` | 3 + output inverter | 0.15 / 0.50 µm | an unstarved minimum-size inverter drives `out` (issue #79) | not measured |
| `l050-3s-puw030` | 3 | nMOS 0.15 / 0.50, pMOS 0.30 / 0.50 µm | a wider pull-up starve (issue #79) | not measured |
| `l050-3s-puw090` | 3 | nMOS 0.15 / 0.50, pMOS 0.90 / 0.50 µm | the second pull-up size (issue #79) | not measured |

Behind the output inverter of `l050-3s-ob`, `out` is not a loop node, so the
forced-start decks of both benches also set `.ic` on a loop node
([`sim/harness/ring_start.py`](../../sim/harness/ring_start.py)). Its
inverter's own device noise is not modelled.

Four of the cells are measured at the three fixed tuples, one
[`sim/jitter-energy/records/`](../../sim/jitter-energy/records/) record per
cell and tuple (2026-12-24). In the sizing law's measured form the ring
count goes as `E_cycle · T₀ / a`, so it fell with the stage count, which
scales both, and hardly at all with the starve length alone. Every measured
ring started with no forced initial condition at every tuple. The two
three-stage cells cannot drive the candidate sampler
([`design/sampler/`](../sampler/)): loaded by it they reach 80 to 90 % of
VDD, so the sampler-aperture bench measured no aperture for them and recorded
why. **The committed cell stands**: `DR-0002` proposes `l050-3s` only as the
base for a cell with an output stage, to be measured with both benches.

## Not decided here

`N`, the sampler cell, the final starve ratio (this is one candidate point
on that ratio, not an optimum) and the layout. The bench characterizes the
cell; it accepts nothing.

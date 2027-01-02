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

## Supply ripple: does the ring lock? (issue #114)

A ring that locks to a tone on its supply stops being random, so the
supply-ripple bench asks whether this cell's five-stage ring locks to the
`INJ` row's sinusoidal ripple. Record
[`20261228-181720-76955c9`](../../sim/supply-ripple/records/20261228-181720-76955c9.md)
(ngspice-47, IHP-Open-PDK 0.3.0, `mos_tt` / 25 °C / 1.20 V, the calibrated
noise, 167 decks on the batch fleet) answers for that tuple only and
**accepts nothing**: the `INJ` row is still proposed, and a ring that reads
free here is not thereby random.

- **At the spec's 30 mV the ring is free at every tested tone**: 30 points
  over `f`, `f/2`, `2f` and the in-band `f/5` to `f/7`, at offsets from
  −8 % to +8 %, each noise-on (the verdict, against a 4.49° bound) with its
  noise-free twin beside it. At exactly zero detuning the tone pulls the
  ring (peak beat-phase deviation 9° to 23° instead of the ~180° of a free
  run) without holding it inside the bound; at every other offset the phase
  walks the full circle.
- **No amplitude tested locks it**: the noise-free lock range against
  amplitude is empty at 15, 30, 60 and 120 mV on the `f/2` and `f/5` grids.
- **The controls split, and the record says so.** The ring without ripple
  reads free (11.7° against 4.49°), the noise-free control sits at the
  numerical floor (0.0015°), and halving the time step changes none of the
  60 verdicts; but the large-tone positive control, 120 mV at `f/2` −1 %,
  0 and +1 %, reads **free** (54° at zero detuning), so the check
  `large_tone_locks` fails and the record's status is `fail`. The bench has
  not shown a lock it can detect on this ring: the 30 mV verdicts are free
  by a criterion whose positive control is unproven here, which is why this
  is characterization and not an `INJ` result.
- **Health tests**: with no locked deck anywhere, the record carries the
  free case alone (RCT and APT: no trip, longest run 2, ones 0.507) and
  says no locked case was available.
- **Cost**: a 310 ns deck takes 171 to 196 s on a fleet worker with the
  worker pinned to one thread; the row's full sweep at that rate is 675
  points, 5400 decks, about 294 CPU-hours, and its low decades are not
  reachable by a transient deck of this length.

What was not characterized: the other 44 tuples, amplitudes above 120 mV,
ratios beyond order 7, a longer window, and the spec's 10 kHz to 200 MHz
sweep. The positive control's failure is a finding for the `INJ` row's
method, to be settled before that sweep is spent: either a tone that locks
this ring is found and the criterion is demonstrated, or the row's test is
reconsidered by a decision record. Neither is done here.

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
| `l050-3s-ob` | 3 + output inverter | 0.15 / 0.50 µm | an unstarved minimum-size inverter drives `out` (issue #79) | 5 / 5 / 4 |
| `l050-3s-puw030` | 3 | nMOS 0.15 / 0.50, pMOS 0.30 / 0.50 µm | a wider pull-up starve (issue #79) | 3 / 3 / 3 |
| `l050-3s-puw090` | 3 | nMOS 0.15 / 0.50, pMOS 0.90 / 0.50 µm | the second pull-up size (issue #79) | 3 / 3 / 3 (the last record fails the white-band check) |

Behind the output inverter of `l050-3s-ob`, `out` is not a loop node, so the
forced-start decks of both benches also set `.ic` on a loop node
([`sim/harness/ring_start.py`](../../sim/harness/ring_start.py)). Its
inverter's own device noise is not modelled.

Four of the cells were measured at the three fixed tuples on 2026-12-24, one
[`sim/jitter-energy/records/`](../../sim/jitter-energy/records/) record per
cell and tuple. In the sizing law's measured form the ring count goes as
`E_cycle · T₀ / a`, so it fell with the stage count, which scales both, and
hardly at all with the starve length alone. Every measured ring started with
no forced initial condition at every tuple. The two three-stage cells of
that sweep cannot drive the candidate sampler ([`design/sampler/`](../sampler/)):
loaded by it they reach 80 to 90 % of VDD, so the sampler-aperture bench
measured no aperture for them and recorded why. That is the lack
`DR-0002` asked an output stage to mend; the three output-stage candidates
are measured on both benches below.

### The output-stage candidates on both benches (issue #103)

The three cells `DR-0002` named were measured on 2026-12-28 at the three
fixed tuples with both benches: one jitter-energy record per cell and
tuple, and the sampler-aperture bench with `--ring`, which ran plain
`l050-3s` again in the same campaign as the control. The control reproduces
its recorded loaded swing exactly, 0.841, 0.868 and 0.803 of VDD at
nominal, slow/hot/low and fast/cold/high (`20261228-005707-843c4a1`); the
last four candidate sampler tuples were run in a second pass after the
fleet refused their first launches (`batch_no_capacity` outlasted a
2700 s wait). Every record is append-only under
[`sim/jitter-energy/records/`](../../sim/jitter-energy/records/) and
[`sim/sampler-aperture/records/`](../../sim/sampler-aperture/records/).
"Rings" is the count at the mean `a`, with the count over `a`'s 95 %
interval in brackets; the loaded swing is the high side of `out` under the
sampler's load, as a fraction of VDD.

| Cell | Tuple | `a` | `E_cycle` | period, `out` unloaded | rings at 8.0 MHz | loaded swing | `A_s` union | `T₀` / (2 `A_s`) | jitter record | sampler record |
|---|---|---|---|---|---|---|---|---|---|---|
| `l050-3s`, control | nominal | 11.51 | 5.497 fJ | 528.7 ps | 3 [3 to 4] | 0.841 | not measured | no swing to search | `20261224-222300-2f74c8c` | `20261228-005707-843c4a1` |
| | slow/hot/low | 11.54 | 4.389 fJ | 949.5 ps | 4 [3 to 4] | 0.868 | not measured | no swing to search | `20261224-214840-2f74c8c` | `20261228-005707-843c4a1` |
| | fast/cold/high | 15.60 | 6.880 fJ | 328.7 ps | 3 [2 to 3] | 0.803 | not measured | no swing to search | `20261224-214852-2f74c8c` | `20261228-005707-843c4a1` |
| `l050-3s-ob` | nominal | 13.47 | 7.771 fJ | 658.3 ps | 5 [5] | 1.015 | 53.95 ps | 5.95 (holds) | `20261228-002950-843c4a1` | `20261228-171600-d20d7d2` |
| | slow/hot/low | 14.24 | 6.089 fJ | 1170.8 ps | 5 [4 to 6] | 1.014 | 83.02 ps | 6.90 (holds) | `20261228-002948-843c4a1` | `20261228-022623-ea04159` |
| | fast/cold/high | 16.03 | 10.326 fJ | 414.0 ps | 4 [4 to 5] | 1.014 | 34.90 ps | 5.76 (holds) | `20261228-002954-843c4a1` | `20261228-171600-d20d7d2` |
| `l050-3s-puw030` | nominal | 9.16 | 5.670 fJ | 417.8 ps | 3 [3 to 4] | 0.895 | not measured | no swing to search | `20261228-002955-843c4a1` | `20261228-011208-843c4a1` |
| | slow/hot/low | 9.66 | 4.550 fJ | 722.7 ps | 3 [3 to 4] | 0.930 | 29.04 ps | 14.53 (holds) | `20261228-002951-843c4a1` | `20261228-011208-843c4a1` |
| | fast/cold/high | 10.27 | 7.039 fJ | 262.9 ps | 3 [3 to 4] | 0.858 | not measured | no swing to search | `20261228-002949-843c4a1` | `20261228-011208-843c4a1` |
| `l050-3s-puw090` | nominal | 10.20 | 5.877 fJ | 322.0 ps | 3 [2 to 3] | 0.960 | not resolved (neither window bracketed) | n/a | `20261228-002947-843c4a1` | `20261228-022620-ea04159` |
| | slow/hot/low | 10.92 | 4.673 fJ | 556.4 ps | 3 [2 to 3] | 0.986 | not resolved (`up` 10.00 ps; `down` not bracketed) | n/a | `20261228-002952-843c4a1` | `20261228-012735-843c4a1` |
| | fast/cold/high | 9.32 (fails `pull_up_band_is_white`) | 7.293 fJ | 202.9 ps | 3 [3] | 0.932 | not resolved (neither window bracketed) | n/a | `20261228-002953-843c4a1` | `20261228-022622-ea04159` |

Readings, from the records:

- **At the tuple level two cells clear every check on both benches at
  slow/hot/low, and since the sampler sweep was limited to the ring's own
  half-period (issue #115) `l050-3s-ob` clears every check on both benches
  at all three tuples; which cell stands is left to a decision record.** At
  slow/hot/low `l050-3s-ob` (5 rings) and `l050-3s-puw030` (3 rings) both
  pass every jitter-energy and sampler check. Both `l050-3s-ob` records there
  are characterized. The `l050-3s-puw030` jitter
  record is too, but its sampler record covers all three tuples and has
  status `fail` (`20261228-011208-843c4a1`: no swing to search at nominal
  and fast/cold/high), so at record level, issue #103's measure, it is not a
  pass. `l050-3s-ob` passes every jitter-energy check at every tuple, needs
  **5, 5 and 4 rings** and drives the sampler to its rails at every tuple.
  Its first sampler records failed at nominal (`window_bracketed_down`,
  `20261228-012736-843c4a1`) and bracketed no window at fast/cold/high
  (`20261228-022621-ea04159`), because the fixed ±200 ps sweep met the
  ring's next edge (below); with each sweep limited to the ring's own
  half-period, `20261228-171600-d20d7d2` resolves both windows at every
  tuple and passes every check, so at record level too, reproducing the
  slow/hot/low record exactly. `l050-3s-puw030` needs 3, 3 and 3 rings and
  is measured on both benches at every tuple.
  `l050-3s-puw090` needs 3, 3 and 3 rings: its jitter record passes at
  nominal and slow/hot/low and fails at fast/cold/high
  (`pull_up_band_is_white`), and its sampler record fails at every tuple.
  Adoption is left to a decision record.
- **Energy: with the sampler pin added as an estimate, `l050-3s-ob`'s
  increment is inside `DR-0002`'s 3 to 4 fJ at nominal only.** Measured
  with `out` unloaded on both cells, `l050-3s-ob` has `E_cycle` 7.771, 6.089
  and 10.326 fJ where `l050-3s` has 5.497, 4.389 and 6.880 fJ: the output
  inverter adds a measured 2.27, 1.70 and 3.45 fJ per cycle at nominal,
  slow/hot/low and fast/cold/high. `DR-0002`'s allowance (at an assumed 2 to
  2.5 fF) also covers the sampler's pin, which the jitter bench does not
  load. Adding `C · VDD²` for the pin's rising-edge load from the
  `l050-3s-ob` sampler records (0.97, 0.92 and 1.02 fF; `20261228-171600-d20d7d2`
  measures the same three) gives **estimated**
  total increments of about 3.7 fJ at nominal (inside the range), 2.8 fJ at
  slow/hot/low (below it) and 5.2 fJ at fast/cold/high (above it).
  The ring counts in the
  table are from the unloaded `E_cycle`: 5, 5 and 4 at the mean `a` (5, 4
  to 6 and 4 to 5 over the interval), where `DR-0002` put it at about 4 to
  6, and 6 or 7 at the slow/hot/low lower end. The inverter costs in a
  second way that `DR-0002` did not assume ("the ring itself is
  unchanged"): its gate, about 0.8 fF, loads the ring's third node, a
  starved one, so the period lengthens by 25, 23 and 26 % and `a` rises by
  17, 23 and 3 %. The count goes as `E_cycle · T₀ / a`, so the longer
  period (and the added energy) raises it and the higher `a` offsets part
  of that rise.
- **The wider pull-up starve keeps the ring count and buys speed the
  sampler cannot use.** Both sizes need 3 rings at every tuple that passes,
  with periods 20 to 41 % shorter than `l050-3s`'s. `l050-3s-puw090` fails
  the white-band check at fast/cold/high (its pull-up density falls 1.60×
  across the calibration band, limit 1.5), as the 0.35 µm starves did in
  `DR-0002`, so its `a` there is not characterized.
- **Start-up and the noise-off control.** Every candidate at every tuple
  started with no `.ic`, noise-free and with the calibrated noise, and every
  record's noise-off control shows no accumulated jitter. The `l050-3s-ob`
  output inverter's own device noise is not modelled (above), so its `a` is
  the ring's, read at the inverter's output.
- **Sampler.** `l050-3s-ob` drives the sampler to its rails at every tuple
  (1.015, 1.014, 1.014), and with each sweep limited to the ring's own
  half-period (issue #115) the bench resolves both windows at every tuple,
  every check passing (`20261228-171600-d20d7d2`). At nominal `up` is 1.00 ps
  at 105.9 to 106.9 ps and `down` 1.00 ps at 53.0 to 54.0 ps, union `A_s`
  53.95 ps at a loaded 642 ps, `T₀ / (2 A_s)` 5.95 against the margin 1.5;
  at slow/hot/low `up` 2.00 ps, `down` 1.00 ps, union `A_s` 83.02 ps at a
  loaded 1145 ps, `T₀ / (2 A_s)` 6.90, the same edges as
  `20261228-022623-ea04159`; at fast/cold/high (loaded 402 ps) `up` is
  0.99 ps at 52.9 to 53.9 ps and `down` 1.00 ps at 19.0 to 20.0 ps, union
  `A_s` 34.90 ps, `T₀ / (2 A_s)` 5.76. These sweeps used a setup-plateau
  nominal clock-to-Q. [The settled-data control check](../../sim/sampler-aperture/records/20261229-010314-af2adc0.md)
  re-graded all 267 offsets with independently measured clock-to-Q values
  and recovered the same endpoints. The earlier records stand as written:
  at nominal (`20261228-012736-843c4a1`) the rising-edge window was bracketed
  by the coarse grid alone (`up` 9.96 ps, from 100 to 110 ps), the
  falling-edge one was not bracketed, so `window_bracketed_down` failed and
  no fine pass ran; at fast/cold/high (`20261228-022621-ea04159`) neither
  window was bracketed. `l050-3s-puw030` reaches 0.9
  of VDD only at slow/hot/low (0.930; 0.895 at nominal, 0.858 at
  fast/cold/high), and there the bench resolved both windows: `A_s` 29.04 ps
  at a loaded 843.7 ps, `T₀ / (2 A_s)` 14.5. `l050-3s-puw090` reaches the
  rails at every tuple (0.960, 0.986, 0.932) and resolves nothing: at
  slow/hot/low the rising-edge window is resolved (`up` 10.00 ps) and the
  falling-edge one is not bracketed, and at nominal and fast/cold/high
  (loaded 375 ps and 237 ps) neither is.
- **Why the windows were missed: the sweep outran the ring's half-period
  (a bench limit, mended in issue #115).**
  In the two records that failed only `window_bracketed_down`, a falling edge
  150 ps or more ahead of the clock pin's crossing was not captured. The
  loaded ring's low half-period (284 ps of 642 ps for `l050-3s-ob` at
  nominal, whose output inverter is driven by a starved node; 321 ps of
  645 ps for `l050-3s-puw090` at slow/hot/low; read from the retained ring
  decks' waveforms) is shorter than the clock buffer's delay plus the
  sweep, so the latch met the next rising edge instead. The fixed sweep
  presumed the next edge was out of reach; the committed five-stage ring's
  loaded half-periods (333 to 1045 ps over the three tuples,
  `20261228-161601-d20d7d2`) satisfy that, and `l050-3s-ob`'s 177 to 357 ps
  at nominal and fast/cold/high do not: at a loaded 237 to 402 ps
  (`l050-3s-puw090` at nominal and fast/cold/high, `l050-3s-ob` at
  fast/cold/high) the ±200 ps sweep spans most of a half-period and brackets
  nothing. So the misses were the bench's limit, not the cell's. The bench
  now measures each direction's clock delay at the latch with a probe deck
  and sweeps a direction only where it estimates that the ring's next edge
  reaches the latch 30 ps or more after the clock and its previous edge 50 ps
  or more before it, inside the same ±200 ps: `l050-3s-ob`'s `up` and `down` sweeps run
  −200 to 200 and −100 to 200 ps at nominal, the whole extent at
  slow/hot/low, and −130 to 180 and −60 to 200 ps at fast/cold/high, and
  its windows sit inside them. The committed ring's sweeps keep the whole
  extent at every tuple and its window edges are unchanged
  (`20261228-161601-d20d7d2` reproduces `20261220-030837-0cbe769` to the
  picosecond). `l050-3s-puw090` has not been re-measured.
- **The 30 and 50 ps clearances are design targets, not verified
  separations.** A limit is calculated from the clock delay measured at
  offset 0, and the delay at the limit differs from it. At fast/cold/high,
  `up`, the −130 ps lower limit of `l050-3s-ob` measures **28.555 ps** from
  `c0` to the next rising `di` edge (that sweep deck with `v(xs.di)` also
  exported, ngspice 47, IHP-Open-PDK 0.3.0), 1.4 ps short of the target.
  Record `20261228-171600-d20d7d2` says "30 ps after the clock" there; read it
  as this estimate. That tuple's `up` window (52.91 to 53.90 ps) is far from
  the limit. The other limits' separations have not been measured.

### The two finalists across the full analog grid (issue #153)

On 2027-01-02 `l050-3s-ob` and `l050-3s-puw030` ran the jitter-energy bench
at all 45 points of the analog grid (`--grid full`: `tt`, `ff`, `ss`, `fs`,
`sf` x −40, 25, 125 °C x 1.08, 1.20, 1.32 V), with the same eight trials,
per-tuple noise calibration and checks as before. This is characterization
only: no cell is adopted, and `N`, the liveness cutoffs and every spec row
stand as they were. "Rings" is the count the 8.0 MHz raw floor needs at the
mean `a` and one ring's measured power, with the count over `a`'s 95 %
interval in brackets. Each record tabulates all 45 tuples.

| Cell | Tuple | `a` [95 % interval] | `E_cycle` | period | rings |
|---|---|---|---|---|---|
| `l050-3s-ob` | **most rings**: `mos_sf` / −40 °C / 1.08 V | 11.95 [10.63, 13.27] | 6.255 fJ | 773.6 ps | 6 [6 to 7] |
| | expected by the spec: `mos_ss` / 125 °C / 1.08 V | 16.28 [13.62, 18.94] | 6.090 fJ | 1170.6 ps | 4 [4 to 5] |
| `l050-3s-puw030` | **most rings**: `mos_ss` / −40 °C / 1.08 V | 9.86 [7.86, 11.86] | 4.730 fJ | 644.4 ps | 5 [4 to 6] |
| | expected by the spec: `mos_ss` / 125 °C / 1.08 V | 10.98 [9.15, 12.82] | 4.549 fJ | 722.6 ps | 3 [3 to 4] |

- **The most rings are needed cold, not hot.** Neither cell's count peaks at
  the spec's expected `mos_ss` / +125 °C / 1.08 V (open item 3). The count
  goes as `E_cycle · T₀ / (a · T)`: at `mos_ss` / 1.08 V, from −40 to 125 °C,
  the period grows by 19 % (`l050-3s-ob`) and 12 % (`l050-3s-puw030`) and
  `E_cycle` hardly moves, while the absolute temperature grows by 71 %. No
  tuple at 125 °C needs more than 4 rings (`l050-3s-ob`) or 3
  (`l050-3s-puw030`).
- **Which cold tuple binds is not resolved.** With eight trials the interval
  of `a` is wide. Six other tuples of `l050-3s-ob` (`mos_ss` at −40 °C at
  all three supplies, `mos_ss` / 25 °C / 1.32 V and `mos_sf` / −40 °C at 1.20
  and 1.32 V) and five of `l050-3s-puw030` (`mos_ss` / −40 °C at 1.20 and
  1.32 V, `mos_ss` / 25 °C at 1.20 and 1.32 V and `mos_sf` / −40 °C / 1.08 V)
  reach the named tuple's count within their own intervals. The expected hot
  tuple does not, for either cell.
- **The three fixed tuples understate the count.** They need 4, 4 and 5 rings
  (`l050-3s-ob`) and 3, 3 and 3 (`l050-3s-puw030`) at nominal, slow/hot/low
  and fast/cold/high in these records, against 6 and 5 over the grid. At the
  lower end of `a`'s interval `l050-3s-ob` needs 7, above the `N ≤ 6` the
  `HT` row's false-alarm budget is stated for.
- **Checks.** `l050-3s-ob` passes every check at all 45 tuples
  ([`20270102-172247-0a41545`](../../sim/jitter-energy/records/20270102-172247-0a41545.md),
  status `characterized`). `l050-3s-puw030` passes at 44 and fails
  `oscillates_rail_to_rail` at `mos_ff` / 125 °C / 1.32 V, so its record
  ([`20270102-162457-55b3ef9`](../../sim/jitter-energy/records/20270102-162457-55b3ef9.md))
  has status `fail`: the noise-off run peaks at 0.89995 of VDD against a
  limit of 0.9, with `out` unloaded. That tuple needs 2 rings, so it does not
  bear on the binding tuple.
- **What this leaves out.** Local mismatch, the sampler's load and aperture
  away from the three fixed tuples, flicker noise and the `l050-3s-ob` output
  inverter's own noise. The entropy-binding corner of the spec rests on those
  as well, so open item 3 stays open; this result says the ring's part of it
  points at the cold, slow end.
- **Cost.** 0.88 instance-hours for `l050-3s-puw030` and at least 1.35 for
  `l050-3s-ob`, on `m6i.4xlarge`. A Spot reclaim ended one `l050-3s-ob` job;
  its report carries no time, and the fleet's job status put it at 296 s.
  Its 56 decks ran again in a new job, and the 394 decks already finished
  were kept.

## Not decided here

`N`, the sampler cell, the final starve ratio (this is one candidate point
on that ratio, not an optimum) and the layout. The bench characterizes the
cell; it accepts nothing.

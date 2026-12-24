---
dr: DR-0002-starved-ring-resize
title: Re-size the starved ring cell so the entropy floor needs six rings or fewer — the measured candidate sweep, its sampler check, and the cell proposed as the base for the next step
status: PROPOSED
date: 2026-12-24
deciders: Drafted by the Builder agent on issue #67. It changes no row or bound of spec/target-spec.md, so by `CLAUDE.md` it is a record without a spec row or bound and needs the EE review of its ratifying PR; whether its classification is clear enough to need no market review is left to the operator.
supersedes: n/a
superseded_by: n/a
related: "issue #67 (origin), #24 (jitter-energy bench; first record 20261219-023203-028e888), #31 (sampler-aperture bench; record 20261220-030837-0cbe769); DR-0001 §3 (sizing law) and First-cut sizing; spec/target-spec.md (sizing law, HT row); design/starved-ring/README.md; ROADMAP.md open direction questions 1 and 2"
---

# DR-0002: Re-size the starved ring cell

## Status

- 2026-12-24: Drafted as `proposed` by the Builder on issue #67.
- **It binds nothing yet.** No row of `spec/target-spec.md` is changed, claimed
  met or relabelled. The entropy numbers it quotes stay **planning
  estimates** (`Q_H₀`, `M` and the rate table they feed: spec open item 8).
  The committed cell stands unchanged at `design/starved-ring/sro_ring.sp`,
  and the ring count `N` stays open.

## Context

The first jitter-energy record
([`20261219-023203-028e888`](../../sim/jitter-energy/records/20261219-023203-028e888.md))
reports that the committed five-stage starved ring needs 12, 12 and 13 rings
to reach the 8.0 MHz entropy floor at the three fixed tuples. The `HT` row
states its false-alarm budget for `N ≤ 6`, and the RTL is built at `N = 3`.
`ROADMAP.md` open direction question 1 asks whether to accept more rings or
to re-size the cell first, and question 2 whether the 45-point grid should be
spent on the cell as it stands.

The sizing law in its measured form answers the first question's shape. With
`Q_array = a · k_B · T · T_s · P_rings / E_cycle²` and `P_rings = N · E_cycle / T₀`,

```
N = M · Q_H₀ · E_cycle · T₀ / (a · k_B · T · T_s)
```

so the ring count goes as `E_cycle · T₀ / a`. In the first record
`a · k_B · T / (E_cycle · T₀)` is 4.00, 4.02 and 3.84 × 10³ s⁻¹ at the three
tuples: nearly constant while the period moved 2.8×. The starve ratio alone
was therefore not expected to move `N` much, while the stage count scales
both `E_cycle` and `T₀`. The sampler bounds `T₀` from below
(`T₀ ≥ 2 · A_s · M`, with the committed cell at 47, 22 and 179 against the
margin 1.5), so a much faster ring is allowed by that constraint, and
`design/starved-ring/README.md` calls the starve ratio "one candidate point
on that ratio, not an optimum".

This record reports the sweep that issue #67 asked for, at the three fixed
tuples, with the existing jitter-energy bench and its calibration.

## What was measured

### The cells

Four cells, each a design netlist under `design/starved-ring/` with the
committed interface (`sro_cell`, `sro_ring`), so the same decks and the same
calibration measure all of them:

| Cell | Stages | Starves (W / L) | What it varies |
|---|---|---|---|
| `committed` | 5 | 0.15 / 0.50 µm | nothing: the cell on `main`, the sweep's control |
| `l050-3s` | 3 | 0.15 / 0.50 µm | the stage count alone |
| `l035-3s` | 3 | 0.15 / 0.35 µm | the stage count and a shorter starve |
| `l035-5s` | 5 | 0.15 / 0.35 µm | a shorter starve alone |

Two further candidates in `design/starved-ring/candidates/`, `l070-5s` (a
longer starve) and `l100w030-5s` (the 1.0 µm channel widened back to about
the committed current), were **not measured**: they are the slowest rings and
so the longest decks, and the batch fleet's capacity in the sweep's window
went to the four above. The issue asks for at least four cells including the
committed one; these two remain unmeasured candidates.

### How

- **Bench**: `python3 -m harness.jitter_energy --candidate <name> --tuples
  <tuple> --max-workers 2` from `sim/`, on the `klt sim` batch backend. Per
  tuple: the calibration decks, the sense deck, two unforced start-up decks,
  a noise-off control and 8 fresh-process transient-noise trials whose
  transient holds 250 unforced periods. The same noise equivalent as the
  first record: one white `trnoise` current source per node, calibrated
  against the cell's `.noise` band integral over 100 MHz to 5 GHz.
- **One record per cell and tuple.** A contended fleet made a nine-launch
  run per cell too slow to finish, so each cell ran as three chains of three
  fleet launches, one record per cell and tuple. The claim of each of those
  records says "at three fixed tuples" where it covers one; the matrix lines
  beneath it state the other two tuples as absent. The claim text is
  corrected in the harness for later records; these stand as written.
- **The control's account, stated before the sweep ran** (in
  `bench.json`, commit `44471ac`): the control must reproduce the first
  record's `E_cycle` and period within **0.5 %**; because `trnoise` is
  unseeded its `a` is not held to a tolerance but must fall in the first
  record's 95 % interval; and no cell's noise-off run may show more than 10×
  the first record's noise-off `sigma_1` at that tuple.

### Ring count

Each cell at each tuple, from its record. "Rings" is `N` at the mean `a`;
"over the interval" is `N` at both ends of `a`'s 95 % Student-t interval
over the 8 trials. Ring power at the count is `N` times the measured power
of one ring.

<!-- DR-0002 table 1: generated from the evidence bundles by the sweep's
     table script; do not edit by hand. -->
| Cell (stages, starve L) | Tuple | Record | `a` | `a` 95 % interval | `E_cycle` | period | ring power | `E_cycle·T₀/a` vs committed | rings at 8.0 MHz, mean `a` | rings over the interval | ring power at that count | failed checks |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `committed`, control (5, 0.50 µm) | `tt` / 25 C / 1.20 V | `20261224-214844-2f74c8c` (characterized) | 11.59 | [9.81, 13.37] | 11.300 fJ | 1011.0 ps | 11.177 µW | 1.000 | 12 | 10 to 14 | 134.1 µW | none |
| `committed`, control (5, 0.50 µm) | `ss` / 125 C / 1.08 V | `20261224-214839-2f74c8c` (characterized) | 11.46 | [9.65, 13.28] | 8.824 fJ | 1789.9 ps | 4.930 µW | 1.000 | 12 | 11 to 15 | 59.2 µW | none |
| `committed`, control (5, 0.50 µm) | `ff` / −40 C / 1.32 V | `20261224-224335-2f74c8c` (characterized) | 12.54 | [10.65, 14.43] | 14.597 fJ | 644.0 ps | 22.667 µW | 1.000 | 12 | 10 to 14 | 272.0 µW | none |
| `l050-3s` (3, 0.50 µm) | `tt` / 25 C / 1.20 V | `20261224-214846-2f74c8c` (fail; superseded) | 13.30 | [11.18, 15.42] | 5.497 fJ | 528.7 ps | 10.398 µW | 0.222 | 3 | 3 to 4 | 31.2 µW | `calibration_reproduces_noise_band` |
| `l050-3s` (3, 0.50 µm) | `tt` / 25 C / 1.20 V | `20261224-222300-2f74c8c` (characterized) | 11.51 | [9.63, 13.39] | 5.497 fJ | 528.7 ps | 10.398 µW | 0.256 | 3 | 3 to 4 | 31.2 µW | none |
| `l050-3s` (3, 0.50 µm) | `ss` / 125 C / 1.08 V | `20261224-214840-2f74c8c` (characterized) | 11.54 | [9.57, 13.51] | 4.389 fJ | 949.5 ps | 4.622 µW | 0.262 | 4 | 3 to 4 | 18.5 µW | none |
| `l050-3s` (3, 0.50 µm) | `ff` / −40 C / 1.32 V | `20261224-214852-2f74c8c` (characterized) | 15.60 | [13.36, 17.84] | 6.880 fJ | 328.7 ps | 20.931 µW | 0.193 | 3 | 2 to 3 | 62.8 µW | none |
| `l035-3s` (3, 0.35 µm) | `tt` / 25 C / 1.20 V | `20261224-214848-2f74c8c` (characterized) | 10.70 | [9.18, 12.21] | 5.697 fJ | 441.9 ps | 12.892 µW | 0.239 | 3 | 3 to 4 | 38.7 µW | none |
| `l035-3s` (3, 0.35 µm) | `ss` / 125 C / 1.08 V | `20261224-214842-2f74c8c` (characterized) | 11.04 | [9.69, 12.40] | 4.534 fJ | 780.6 ps | 5.809 µW | 0.233 | 3 | 3 to 4 | 17.4 µW | none |
| `l035-3s` (3, 0.35 µm) | `ff` / −40 C / 1.32 V | `20261224-214854-2f74c8c` (fail) | 11.40 | [8.50, 14.30] | 7.138 fJ | 278.9 ps | 25.592 µW | 0.233 | 3 | 3 to 4 | 76.8 µW | `pull_up_band_is_white` |
| `l035-5s` (5, 0.35 µm) | `tt` / 25 C / 1.20 V | `20261224-214900-2f74c8c` (characterized) | 11.57 | [10.15, 12.99] | 11.285 fJ | 823.3 ps | 13.707 µW | 0.815 | 10 | 9 to 11 | 137.1 µW | none |
| `l035-5s` (5, 0.35 µm) | `ss` / 125 C / 1.08 V | `20261224-214858-2f74c8c` (characterized) | 10.11 | [8.92, 11.30] | 8.819 fJ | 1436.8 ps | 6.138 µW | 0.910 | 11 | 10 to 13 | 67.5 µW | none |
| `l035-5s` (5, 0.35 µm) | `ff` / −40 C / 1.32 V | `20261224-214902-2f74c8c` (fail) | 10.34 | [8.81, 11.87] | 14.503 fJ | 529.8 ps | 27.374 µW | 0.991 | 11 | 10 to 13 | 301.1 µW | `pull_up_band_is_white` |


Readings:

- **The ring count follows `E_cycle · T₀`.** A three-stage ring of the
  committed delay cell (`l050-3s`) needs **3, 4 and 3 rings** at nominal,
  slow/hot/low and fast/cold/high, 3 to 4, 3 to 4 and 2 to 3 over the
  intervals, where the committed cell needs 12 at each. Its
  `E_cycle · T₀ / a` is about a quarter of the committed cell's. `a` stayed
  where the first record had it at nominal and slow/hot/low (11.5 at both)
  and rose to 15.6 at fast/cold/high.
- **The starve length alone moves the count by less.** `l035-5s` cuts the
  period by 18 to 20 % and leaves `E_cycle` where it was, so it needs 10 to
  13 rings: its ring power at the count is no lower than the committed
  cell's, as the law says (total ring power goes as `E_cycle² / a`).
- **Total ring power at the needed count** falls with the three-stage cells:
  18 to 63 µW for `l050-3s` against 59 to 272 µW for the committed cell at
  the three tuples.

### Start-up and the noise-off control

Every cell at every tuple also ran with **no `.ic`**, its supply ramping up
from 0 V over 5 ns: once noise-free and once with the calibrated noise.

<!-- DR-0002 table 2: generated from the evidence bundles; do not edit by hand. -->
and the noise-off control
| Cell | Tuple | Starts with no `.ic`, calibrated noise | Noise-free | noise-off `sigma_1` | first record's | ratio | `a` in the first record's interval |
|---|---|---|---|---|---|---|---|
| `committed` | `tt` / 25 C / 1.20 V | yes, first edge 5.4 ns, swing 1.080 / -0.052 of VDD | yes, 5.6 ns | 1.215e-16 s | 1.215e-16 s | 1.00 | yes (11.59) |
| `committed` | `ss` / 125 C / 1.08 V | yes, first edge 6.7 ns, swing 1.079 / -0.052 of VDD | yes, 7.4 ns | 6.770e-17 s | 6.767e-17 s | 1.00 | yes (11.46) |
| `committed` | `ff` / −40 C / 1.32 V | yes, first edge 5.5 ns, swing 1.068 / -0.047 of VDD | yes, 5.0 ns | 1.754e-16 s | 1.781e-16 s | 0.98 | yes (12.54) |
| `l050-3s` | `tt` / 25 C / 1.20 V | yes, first edge 5.4 ns, swing 0.958 / -0.029 of VDD | yes, 6.2 ns | 1.156e-16 s | 1.215e-16 s | 0.95 | — |
| `l050-3s` | `tt` / 25 C / 1.20 V | yes, first edge 5.3 ns, swing 0.959 / -0.029 of VDD | yes, 6.2 ns | 1.156e-16 s | 1.215e-16 s | 0.95 | — |
| `l050-3s` | `ss` / 125 C / 1.08 V | yes, first edge 5.1 ns, swing 0.978 / -0.030 of VDD | yes, 8.3 ns | 4.801e-17 s | 6.767e-17 s | 0.71 | — |
| `l050-3s` | `ff` / −40 C / 1.32 V | yes, first edge 5.3 ns, swing 0.921 / -0.022 of VDD | yes, 5.2 ns | 2.386e-16 s | 1.781e-16 s | 1.34 | — |
| `l035-3s` | `tt` / 25 C / 1.20 V | yes, first edge 5.3 ns, swing 0.989 / -0.034 of VDD | yes, 5.9 ns | 1.790e-16 s | 1.215e-16 s | 1.47 | — |
| `l035-3s` | `ss` / 125 C / 1.08 V | yes, first edge 5.3 ns, swing 1.005 / -0.035 of VDD | yes, 7.7 ns | 8.094e-17 s | 6.767e-17 s | 1.20 | — |
| `l035-3s` | `ff` / −40 C / 1.32 V | yes, first edge 5.1 ns, swing 0.959 / -0.027 of VDD | yes, 5.2 ns | 2.587e-16 s | 1.781e-16 s | 1.45 | — |
| `l035-5s` | `tt` / 25 C / 1.20 V | yes, first edge 5.2 ns, swing 1.085 / -0.057 of VDD | yes, 5.5 ns | 1.525e-16 s | 1.215e-16 s | 1.26 | — |
| `l035-5s` | `ss` / 125 C / 1.08 V | yes, first edge 5.3 ns, swing 1.083 / -0.060 of VDD | yes, 6.5 ns | 6.648e-17 s | 6.767e-17 s | 0.98 | — |
| `l035-5s` | `ff` / −40 C / 1.32 V | yes, first edge 5.5 ns, swing 1.077 / -0.052 of VDD | yes, 5.5 ns | 2.446e-16 s | 1.781e-16 s | 1.37 | — |


- **Every ring started without a forced initial condition, at every tuple,
  noise-free and with the noise.** No cell needs one. On SG13G2 a
  three-stage starved ring starts, where gf180-trng's did not.
- **The noise-off runs show no accumulated jitter.** Each record's own
  control passes `noise_off_no_accumulated_jitter` (its `sigma_1` at most
  0.05 × the trials' median), and no noise-off level is above 1.5 × the
  first record's at its tuple, against the 10× allowance.

### The control

<!-- DR-0002 table 3: generated from the evidence bundles; do not edit by hand. -->
| Tuple | `E_cycle` | recorded | deviation | period | recorded | deviation | within 0.5 % |
|---|---|---|---|---|---|---|---|
| `tt` / 25 C / 1.20 V | 11.300 fJ | 11.301 fJ | -0.008% | 1010.988 ps | 1011.006 ps | -0.002% | yes |
| `ss` / 125 C / 1.08 V | 8.824 fJ | 8.822 fJ | +0.021% | 1789.921 ps | 1789.716 ps | +0.011% | yes |
| `ff` / −40 C / 1.32 V | 14.597 fJ | 14.597 fJ | +0.003% | 643.999 ps | 643.975 ps | +0.004% | yes |


The control reproduces the first record's `E_cycle` and period at all three
tuples to within 0.03 %, well inside the stated 0.5 %, and its `a` falls
inside the first record's 95 % interval at each. The bench, the calibration
and the fleet toolchain are measuring the same thing the first record
measured.

### Records that fail a check

Three records state a failed check and stand as written; a record is not
removed, only superseded by a later one that says why.

- **`l035-3s` and `l035-5s` at fast/cold/high fail `pull_up_band_is_white`**:
  the pull-up equivalent noise density falls 1.64× across the 100 MHz to
  5 GHz calibration band (the bench allows 1.5). A 0.35 µm pMOS starve at
  −40 °C and 1.32 V has its flicker corner high enough to reach into the
  band, so a white source does not reproduce that cell's noise there, and
  the `a` these two records report at that tuple is not characterized by the
  bench's own criterion. The same cells pass at the other two tuples.
- **`l050-3s` at nominal, first run (`20261224-214846-2f74c8c`), failed
  `calibration_reproduces_noise_band`**: the delivered noise was 6 to 11 %
  above its target (worst 0.112 against 0.10) after the one-shot amplitude
  correction, which overshoot. That inflates `a`, and so lowers the ring
  count, by up to 23 % at that tuple (`a` goes as the square of the injected
  amplitude). The tuple was run once more
  (`20261224-222300-2f74c8c`, which supersedes the first run): it passes,
  with `a` = 11.51 against 13.30, and the same ring count of 3.

### The sampler check

The two three-stage cells were driven into the candidate sampler
(`design/sampler/sampler.sp`) with the sampler-aperture bench, `--ring`.

<!-- DR-0002 table 4: generated from the evidence bundles; do not edit by hand. -->
| Cell | Tuple | `T₀` bare | `T₀` loaded by the sampler | loaded output high, of VDD | `A_s` union | `T₀` / (2 `A_s`) | vs margin 1.5 | Record |
|---|---|---|---|---|---|---|---|---|
| `committed` (control) | `tt` / 25 C / 1.20 V | 1010.91 ps | 1131.36 ps | 1.244 V (1.036) | 11.96 ps | 47.30 | holds | `20261220-030837-0cbe769` (characterized) |
| `committed` (control) | `ss` / 125 C / 1.08 V | 1789.85 ps | 1996.03 ps | 1.127 V (1.043) | 44.97 ps | 22.19 | holds | `20261220-030837-0cbe769` (characterized) |
| `committed` (control) | `ff` / −40 C / 1.32 V | 643.96 ps | 723.39 ps | 1.345 V (1.019) | 2.02 ps | 178.68 | holds | `20261220-030837-0cbe769` (characterized) |
| `l035-5s` | `tt` / 25 C / 1.20 V | 823.30 ps | 917.13 ps | 1.258 V (1.048) | 2.00 ps | 229.30 | holds | `20261224-220412-2f74c8c` (characterized) |
| `l035-5s` | `ss` / 125 C / 1.08 V | 1436.76 ps | 1595.62 ps | 1.137 V (1.053) | 22.96 ps | 34.74 | holds | `20261224-220412-2f74c8c` (characterized) |
| `l035-5s` | `ff` / −40 C / 1.32 V | 529.81 ps | 592.07 ps | 1.365 V (1.034) | 6.01 ps | 49.27 | holds | `20261224-220412-2f74c8c` (characterized) |
| `l050-3s` | `tt` / 25 C / 1.20 V | 528.67 ps | 627.16 ps | 1.010 V (0.841) | not measured | n/a | no swing to search | `20261224-221853-2f74c8c` (fail) |
| `l050-3s` | `ss` / 125 C / 1.08 V | 949.48 ps | 1121.41 ps | 0.937 V (0.868) | not measured | n/a | no swing to search | `20261224-221853-2f74c8c` (fail) |
| `l050-3s` | `ff` / −40 C / 1.32 V | 328.71 ps | 391.68 ps | 1.060 V (0.803) | not measured | n/a | no swing to search | `20261224-221853-2f74c8c` (fail) |
| `l035-3s` | `tt` / 25 C / 1.20 V | 441.86 ps | 519.17 ps | 1.047 V (0.873) | not measured | n/a | no swing to search | `20261224-221855-2f74c8c` (fail) |
| `l035-3s` | `ss` / 125 C / 1.08 V | 780.58 ps | 913.67 ps | 0.970 V (0.898) | not measured | n/a | no swing to search | `20261224-221855-2f74c8c` (fail) |
| `l035-3s` | `ff` / −40 C / 1.32 V | 278.92 ps | 328.92 ps | 1.105 V (0.837) | not measured | n/a | no swing to search | `20261224-221855-2f74c8c` (fail) |


**Neither three-stage cell can drive the candidate sampler.** Loaded by it,
the ring output reaches only 80 to 87 % of VDD (`l050-3s`) and 84 to 90 %
(`l035-3s`) before the next edge begins, against the bench's 90 %; bare, the
same rings reach 93 to 100 %. The bench therefore ran no offset sweep and
measured no `A_s` for either cell: there is no data edge to sweep a sampling
clock against. The sizing law's `T₀ ≥ 2 · A_s · M` is not reached for them;
they fail its precondition.

The five-stage shorter-starve cell `l035-5s` does drive the sampler, and the bench
measured its aperture: `A_s` is 2.00, 22.96 and 6.01 ps at the three tuples, and
`T₀ / (2 · A_s)` is 229, 35 and 49 against the margin 1.5
([`20261224-220412-2f74c8c`](../../sim/sampler-aperture/records/20261224-220412-2f74c8c.md)).
It needs 10 to 13 rings, though. Its windows are narrower than the committed
cell's (2.00 ps against 11.96 ps at nominal): a faster edge does change `A_s`, as
the issue anticipated.

## Decision (proposed)

1. **No measured cell both needs six rings or fewer and drives the candidate
   sampler. The closest is `l050-3s`**, three stages of the committed delay
   cell: 3, 4 and 3 rings at the three tuples (3 to 4, 3 to 4 and 2 to 3 over
   the intervals), every jitter-energy check passing at every tuple, and an
   unforced start at every tuple. It fails only the sampler's input swing.
2. **`l050-3s` is proposed as the base cell for the next re-sizing step, not
   yet as the design cell.** What it lacks is drive: its 0.15 / 0.50 µm
   pull-up starve cannot charge the sampler's input (about 1 fF) to 90 % of
   VDD in the half-period its loaded period allows. The next cell adds an
   output to it, and two forms are worth one measurement each:
   - an unstarved minimum-size inverter between the ring and the sampler
     pin, so the ring itself is unchanged and only the sampler's node is
     driven hard; and
   - the same three stages with a wider pull-up starve.
   Either must be measured with **both** benches before it is proposed, since
   the output's switched energy adds to `E_cycle`.
3. **The 45-point grid should not be spent on the committed five-stage cell
   as it stands** (ROADMAP open direction question 2). At the three tuples it
   needs 12 rings at each (10 to 15 over the intervals) where a three-stage
   ring of the same cell needs 3 to 4, and the candidate is expected to
   change.
4. **ROADMAP open direction question 1 is answered in its second branch.** A
   ring count above six is not forced by the cell on this PDK: re-sizing
   brings the count to 3 to 4 at the measured tuples, inside the `N ≤ 6`
   for which the `HT` row states its budget. Whether that count survives the
   output stage the sampler needs is open until item 2 is measured.
5. **`l035-3s` and `l035-5s` are set aside.** The 0.35 µm starve reaches 3
   to 4 rings in three stages too, but its calibration fails the bench's
   white-band check at fast/cold/high, and in five stages it needs 10 to 13
   rings.

## Consequences

- **Nothing in `spec/target-spec.md` changes**, and no row is claimed met.
  `N` is still chosen by a later record once a cell passes both benches and
  the full grid has run on it (ROADMAP "Next" 1 and 4). The count quoted
  here is at three of the 45 points, though they include the corner expected
  to bind (`mos_ss` / 125 °C / 1.08 V).
- **The first record stands as the committed cell's record.** It is not
  superseded: the control reproduces it, and the cells measured here are
  different cells.
- **"Not three" in `design/starved-ring/README.md` is superseded on SG13G2
  by measurement**: a three-stage starved ring starts unforced at all three
  tuples, noise-free and with the noise. The README says so.
- **What an output stage is expected to cost, by arithmetic and not by
  measurement.** `N` goes as `E_cycle`, so an output that switches
  `C_out` at `VDD` adds `C_out · VDD²` to `E_cycle`. At an assumed 2 to
  2.5 fF (a minimum-size inverter's diffusion and gate, and the sampler's
  pin) that is 3 to 4 fJ per cycle on 4.4 to 6.9 fJ, which would put the
  three-stage cell at about 4 to 6 rings at the mean `a`, and at 6 or 7 at
  the lower end of the interval at slow/hot/low. The margin is thin there, so
  the output must stay minimum-size, and this is the number the next sweep
  has to measure rather than assume.
- **A faster ring is still far from the sampler's aperture.** The
  committed cell's sampler shows an aperture of 2 to 45 ps at these tuples;
  the loaded three-stage rings run at 329 to 1121 ps per period, so
  `T₀ ≥ 2 · A_s · M` has room once the ring drives the sampler to its rails.
- **Limits of this evidence**, carried from the bench: 8 trials per tuple and
  statistical intervals only (they do not carry the calibration tolerance,
  spec open item 12); no `trnoise` seed, so no trial replays (spec open item
  5); hand-written netlists with no layout, so no wiring capacitance in
  `E_cycle`; and two candidates unmeasured.

## Alternatives considered

- **Keep the committed cell and re-derive the `HT` arithmetic for more than
  six rings.** Not proposed. It leaves 12 rings at the measured tuples when
  the stage count alone brings the count to 3 to 4, at a third of the total
  ring power.
- **A shorter starve alone (`l035-5s`).** Not proposed. It needs 10 to 13
  rings and its fast/cold record fails the white-band check.
- **A longer starve (`l070-5s`) or a wide 1.0 µm starve (`l100w030-5s`).**
  Not measured. Both make the ring slower at about the committed
  `E_cycle`, which by the law raises the count; they remain the weaker bet.
- **A three-stage ring with a 0.35 µm starve (`l035-3s`).** Set aside: the
  same ring count as `l050-3s`, a shorter period (279 to 781 ps) that is
  farther from the sampler's needs, more ring power at fast/cold, and a
  failed white-band check at that tuple.
- **Adopt `l050-3s` as the design cell now.** Not proposed. It cannot be
  sampled by the candidate cell as it stands.

## Evidence and reproduction

Jitter-energy records, one per cell and tuple, under
`sim/jitter-energy/records/` with their bundles under `corners/`:

<!-- DR-0002 record list: generated from the evidence bundles; do not edit by hand. -->
- `committed`, `ff` / −40 C / 1.32 V: `20261224-224335-2f74c8c` (characterized, wall 670.35s, 3 batch jobs at two workers);
  `a` = 12.54 [10.65, 14.43], `E_cycle` 14.597 fJ, period 644.0 ps, 12 rings
- `committed`, `tt` / 25 C / 1.20 V: `20261224-214844-2f74c8c` (characterized, wall 1822.37s, 3 batch jobs at two workers);
  `a` = 11.59 [9.81, 13.37], `E_cycle` 11.300 fJ, period 1011.0 ps, 12 rings
- `committed`, `ss` / 125 C / 1.08 V: `20261224-214839-2f74c8c` (characterized, wall 1869.92s, 3 batch jobs at two workers);
  `a` = 11.46 [9.65, 13.28], `E_cycle` 8.824 fJ, period 1789.9 ps, 12 rings
- `l050-3s`, `ff` / −40 C / 1.32 V: `20261224-214852-2f74c8c` (characterized, wall 819.0s, 3 batch jobs at two workers);
  `a` = 15.60 [13.36, 17.84], `E_cycle` 6.880 fJ, period 328.7 ps, 3 rings
- `l050-3s`, `tt` / 25 C / 1.20 V: `20261224-214846-2f74c8c` (fail, wall 1915.21s, 3 batch jobs at two workers);
  `a` = 13.30 [11.18, 15.42], `E_cycle` 5.497 fJ, period 528.7 ps, 3 rings; fails `calibration_reproduces_noise_band`
- `l050-3s`, `tt` / 25 C / 1.20 V: `20261224-222300-2f74c8c` (characterized, wall 643.31s, 3 batch jobs at two workers, supersedes `20261224-214846-2f74c8c`);
  `a` = 11.51 [9.63, 13.39], `E_cycle` 5.497 fJ, period 528.7 ps, 3 rings
- `l050-3s`, `ss` / 125 C / 1.08 V: `20261224-214840-2f74c8c` (characterized, wall 1696.51s, 3 batch jobs at two workers);
  `a` = 11.54 [9.57, 13.51], `E_cycle` 4.389 fJ, period 949.5 ps, 4 rings
- `l035-3s`, `ff` / −40 C / 1.32 V: `20261224-214854-2f74c8c` (fail, wall 1696.3s, 3 batch jobs at two workers);
  `a` = 11.40 [8.50, 14.30], `E_cycle` 7.138 fJ, period 278.9 ps, 3 rings; fails `pull_up_band_is_white`
- `l035-3s`, `tt` / 25 C / 1.20 V: `20261224-214848-2f74c8c` (characterized, wall 1334.35s, 3 batch jobs at two workers);
  `a` = 10.70 [9.18, 12.21], `E_cycle` 5.697 fJ, period 441.9 ps, 3 rings
- `l035-3s`, `ss` / 125 C / 1.08 V: `20261224-214842-2f74c8c` (characterized, wall 1866.78s, 3 batch jobs at two workers);
  `a` = 11.04 [9.69, 12.40], `E_cycle` 4.534 fJ, period 780.6 ps, 3 rings
- `l035-5s`, `ff` / −40 C / 1.32 V: `20261224-214902-2f74c8c` (fail, wall 1497.36s, 3 batch jobs at two workers);
  `a` = 10.34 [8.81, 11.87], `E_cycle` 14.503 fJ, period 529.8 ps, 11 rings; fails `pull_up_band_is_white`
- `l035-5s`, `tt` / 25 C / 1.20 V: `20261224-214900-2f74c8c` (characterized, wall 1995.56s, 3 batch jobs at two workers);
  `a` = 11.57 [10.15, 12.99], `E_cycle` 11.285 fJ, period 823.3 ps, 10 rings
- `l035-5s`, `ss` / 125 C / 1.08 V: `20261224-214858-2f74c8c` (characterized, wall 2169.23s, 3 batch jobs at two workers);
  `a` = 10.11 [8.92, 11.30], `E_cycle` 8.819 fJ, period 1436.8 ps, 11 rings


Sampler-aperture records: for the committed cell the existing record
[`20261220-030837-0cbe769`](../../sim/sampler-aperture/records/20261220-030837-0cbe769.md);
for `l035-5s`,
[`20261224-220412-2f74c8c`](../../sim/sampler-aperture/records/20261224-220412-2f74c8c.md);
for the three-stage cells, records `20261224-221853-2f74c8c` (`l050-3s`) and
`20261224-221855-2f74c8c` (`l035-3s`), both with status `fail`: they ran the
ring decks only and state the loaded swing and period.

From `sim/`, on a batch fleet with capacity:

```sh
python3 -m harness.jitter_energy --backend batch --max-workers 2 --capacity-wait-s 2700 \
    --candidate l050-3s --tuples nominal
python3 -m harness.sampler_aperture --backend batch \
    --ring ../design/starved-ring/candidates/l050-3s.sp
```

Each appends a new record; nothing here is re-run in place.

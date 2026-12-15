# Target specification — sg13g2-trng (IHP SG13G2, 1.2 V `sg13_lv` CMOS)

- **Status: RATIFIED (targets)** — per
  [`DR-0001`](decision-records/DR-0001-target-spec.md). Every row below is a
  **binding target**. **No row is ratified as met**: no schematic, testbench or
  layout of this block exists, so nothing here is a measurement. Design work
  measures itself against these rows; it may not claim compliance with any row
  without an append-only evidence record under `sim/` or `verification/`.
- **Date**: 2026-12-15 (drafted and submitted for ratification, issue #1).
- **Written by**: Builder agent, issue #1. Ratification is a merged PR: the
  record that carries these rows ([`DR-0001`](decision-records/DR-0001-target-spec.md))
  becomes binding when its PR merges with the `2am/ratification` status green.
- **Block kind** (per
  [`klayout-tools/docs/design-evidence-tiers.md`](https://github.com/2AMLogic/klayout-tools/blob/main/docs/design-evidence-tiers.md)
  § "Block kind"): **mixed-signal**. The block satisfies both columns of the T1
  checklist. The partition boundary is stated in "External boundary" below.
- **Rule for this document**: no number is presented as measured. Every bound
  is labelled by where it comes from — (P) the PDK, read directly; (S) a
  public sibling repository's recorded evidence; (L) public literature or a
  public standard; (E) an engineering target chosen here. A row whose
  attainability depends on a quantity nobody has measured on this PDK carries
  a **flag** naming that quantity.

## How to read a row

**Status** — exactly one per row, and today it is the same for all of them:
`RATIFIED (target), unmeasured`. A later characterization report gives each
row a verdict (`met`, `missed`, `unmeasured`) against the bound written here.

**Kind** (T1 item 6):

- **Det** — deterministic: the bound is a worst case over the declared corner
  set, checked by a corner sweep.
- **Stat** — statistical: the bound is a distribution quantity (noise,
  mismatch). A corner sweep is evidence of its deterministic part only; it
  needs Monte Carlo evidence with recorded seeds, a sample count and a
  negative control, combined with (never instead of) the process corners.

**Partition** — `analog` (ring array, starve bias, samplers, combiner),
`digital` (everything from the synchronized raw bit onward), or `both`.

**Flags**:

- `GATE` — the row cannot be sized or verified until a named measurement
  exists on this PDK. The measurement is the first consumer of the sim
  harness.
- `HIGH-RISK` — the evidence available today puts the row's attainability in
  doubt. Ratifying it is a statement of intent, not a prediction. If the gate
  measurement shows the row cannot be met inside the other rows, the row moves
  by a superseding decision record, never by an edit here.
- `TOOL-GAP` — the open toolchain cannot currently produce the evidence the
  row asks for; the row states the interim evidence it accepts and the
  upstream issue that would close the gap.

## External boundary, components and load model

Stated once; every row's test condition refers to it. A testbench that
departs from it must state the departure beside its own recorded number, and
such a number is not comparable to the row.

**Block boundary.** The block is the entropy source: ring array, samplers,
combiner, health tests, conditioner, register/streaming interface. It
contains no DRBG and defines no seeding semantics; an integrator that needs a
DRBG supplies it and treats this block as its seed source. Pad ring, I/O
cells, the sample-clock source and any off-chip filtering are **outside** the
boundary and are not counted in AREA or power.

**Partition boundary.** *Analog*: the N ring oscillators and their starve
bias, the N per-ring sampler cells, and the XOR that combines the sampled ring
bits. *Digital*: from the `clk`-synchronized `raw_bit` register onward —
synchronizer, per-ring liveness, RCT, APT, conditioner, FIFO, status and the
streaming handshakes. The wire between them is one bit per sample clock.

**External components**: none required. Specifically:

- **Supplies**: one `VDD` and one `VSS`, from ideal voltage sources at the
  block pins (zero source impedance). No external decoupling is assumed; any
  on-block decoupling is inside the boundary and counted. The injection row
  adds a sinusoidal source in series with `VDD` and nothing else.
- **Sample clock**: a fixed-frequency external clock on `clk`, from a
  crystal-referenced source. Its frequency is the raw sample rate `f_s`. The
  block has no oscillator other than the entropy rings and no clock divider.
  The entropy model credits clock jitter with nothing.
- **Loads**: every output is loaded with 50 fF to `VSS`; every input is
  driven rail-to-rail from 0 V to `VDD` with a 10–90 % slew of at most 1 ns
  and presents at most 5 fF.

**Ports** (all `sg13_lv` levels):

| Port | Dir | Meaning |
|---|---|---|
| `VDD`, `VSS` | in | 1.2 V supply and ground |
| `clk` | in | sample clock; one raw sample per rising edge while enabled |
| `enable` | in | 1 = operating; 0 = rings stopped, outputs quiescent |
| `clear_fault` | in | pulse: clears the sticky fault and restarts the start-up test |
| `test_req` | in | pulse: re-runs the start-up test on demand |
| `raw_bit`, `raw_valid` | out | the unconditioned raw tap; **never gated** |
| `data[31:0]`, `data_valid` | out | conditioned 32-bit words |
| `data_ready` | in | consumer ready; the block stalls (does not discard) when low |
| `fault` | out | sticky: a health test latched a failure |
| `fault_src[2:0]` | out | sticky source bits: RCT, APT, ring liveness |
| `trip_count[15:0]` | out | saturating count of non-latching health-test trips |

## Operating box and verification corners

**Analog SPICE rows** (ngspice, `cornerMOSlv.lib` sections read at the pinned
PDK revision — source (P)):

| Axis | Set | Source |
|---|---|---|
| MOS process | `mos_tt`, `mos_ff`, `mos_ss`, `mos_sf`, `mos_fs` | `ihp-sg13g2/libs.tech/ngspice/models/cornerMOSlv.lib`, `.LIB` sections |
| Temperature | −40, 25, 125 °C | "extracted for the temperature range −40 °C < T < 125 °C", process spec §1.2 |
| Supply | 1.08, 1.20, 1.32 V (±10 %) | VDD row |
| Passives | `res_typ`/`res_bcs`/`res_wcs`, `cap_typ`/`cap_bcs`/`cap_wcs` | `cornerRES.lib`, `cornerCAP.lib`; swept only for a family the schematic instantiates, as a full factorial with the axes above |

Full factorial: **5 × 3 × 3 = 45 PVT points**. The nominal point is
`mos_tt` / 25 °C / 1.20 V. 25 °C is chosen, not the PDK card's extraction
temperature (TNOM = 27 °C, `sg13g2_moslv_parm.lib` line 54), so that both
partitions are quoted at one temperature: IHP ships the digital library's
typical corner at 25 °C. A 25 °C run is a 2 °C extrapolation from TNOM inside
the characterized range.

**Digital rows** (Yosys/OpenROAD and cocotb against `sg13g2_stdcell`): the
three 1.2 V-class corners IHP ships are *paired*, not a cross product —
`sg13g2_stdcell_typ_1p20V_25C`, `sg13g2_stdcell_fast_1p32V_m40C`,
`sg13g2_stdcell_slow_1p08V_125C`. STA uses exactly these three. The 1.5 V
overdrive liberty files in the same directory are outside the operating box
and are not used.

**Statistical rows** (T1 item 6):

| Campaign | Set | Requirements |
|---|---|---|
| Mismatch Monte Carlo | `mos_tt_mismatch` at 25 °C/1.20 V, `mos_ss_mismatch` at 125 °C/1.08 V, `mos_ff_mismatch` at −40 °C/1.32 V | ≥ 1000 samples per point, `mm_ok = 1`, seed recorded per run (ngspice `setseed`); negative controls: `mm_ok = 0` (every mismatch term off — the spread must vanish) and the harness's corner sabotage (all sections forced typical — proves the process axes are live) |
| Transient noise | every PVT point a statistical row binds at | ≥ 8 independent fresh-process runs per point; see the seed caveat under H-RAW |

**Binding corner** — the corner at which a row is compared against its bound
is the worst over the full matrix. It is a *measured finding*: a campaign that
finds a different binding corner supersedes the expectation written in the
row, and the expectation being wrong is not a spec failure.

## Row table

Target and Stretch columns are reproduced verbatim in the repository
`README.md`; the two tables are kept identical row for row.

| ID | Parameter | Target | Stretch | Kind | Partition | Binding corner (expected, unverified) |
|---|---|---|---|---|---|---|
| `VDD` | Supply (`VDD`, `sg13_lv` CMOS) | 1.2 V ± 10 % (1.08–1.32 V) across −40 °C to +125 °C | — | Det | both | the rails and temperature ends themselves |
| `ENT-SRC` | Entropy source | N free-running starved ring oscillators in `sg13_lv`, each sampled by its own sampler, the sampled bits XOR-combined; N set by the sizing law at the entropy-binding corner | metastability hybrid as a secondary tap on the ring core | Stat | analog | entropy-binding corner |
| `H-RAW` | Raw min-entropy (`H_min` per raw bit, stochastic noise model) | ≥ 0.50 bit/sample at the rated sample clock, worst-case PVT and mismatch | ≥ 0.75 bit/sample | Stat | analog | `mos_ss` / +125 °C / 1.08 V |
| `RAW-TAP` | Raw tap and sample-clock window | Unconditioned, un-gated raw-bit tap at the sampler output. Fixed sample clock `f_s`: 8.0 MHz ≤ `f_s` ≤ `f_s,max`, where `f_s,max` is the ceiling the sizing law sets at the entropy-binding corner | — | Stat | both | entropy-binding corner for `f_s,max` |
| `H-COND` | Conditioned output min-entropy | ≥ 0.99 bit/bit, credited per SP 800-90B §3.1.5.2 for a non-vetted conditioner; raw bypass tap preserved for SP 800-90B testing | full-entropy credit through a vetted conditioner | Stat | digital | follows H-RAW |
| `COND` | Conditioner | 32-bit CRC-32 LFSR compressor, state cleared per block, K = 4 (128 raw bits in, one 32-bit word out) | K = 8; a vetted conditioner | Det | digital | — |
| `HT` | Online health tests (NIST SP 800-90B §4.4) | Hardware RCT and APT on the raw stream, window W = 1024, false-positive rate α ≤ 2⁻³⁰ per evaluation (design point 2⁻⁴⁰: C_RCT = 81, C_APT = 824 at H₀ = 0.5), plus a per-ring liveness RCT, start-up holdoff and sticky fault flag | — | Det (cutoffs) | digital | — |
| `HT-FA` | Health-test false-alarm policy | A single trip gates output and re-runs the start-up test without latching; `fault` latches on a second trip. Worst-case intervals at `f_s` = 8.0 MHz: non-latching trip ≥ 1 day, spurious latch ≥ 10 years | — | Det | digital | — |
| `TTFV` | Time-to-first-valid (start-up holdoff) | ≤ 150 µs after `enable` or `clear_fault` at `f_s` = 8.0 MHz (`data_valid` low until 1024 consecutive raw samples pass both tests and one conditioner block is ready) | — | Det | digital | slowest allowed `f_s` |
| `RATE` | Conditioned throughput | ≥ 2.0 Mbit/s sustained at the conditioned port (`tt`, 1.2 V, 25 °C, `f_s` = 8.0 MHz, `data_ready` high) | ≥ 10 Mbit/s (`f_s` = 40 MHz, inside `f_s,max`) | Det | both | rate-binding corner for `f_s,max` |
| `INJ` | Injection-locking / supply-ripple resilience | With ±30 mV sinusoidal `VDD` ripple at any frequency from 10 kHz to 200 MHz, including every ring sub-harmonic and harmonic of order ≤ 16: the H-RAW floor holds, or `fault` asserts within 2048 samples — no silent collapse | — | Stat | analog | entropy-binding corner |
| `PWR` | Active power (`tt`, 25 °C, 1.2 V) | ≤ 1.0 mW with `enable` high, rings running, 50 fF loads, conditioned stream flowing | ≤ 0.4 mW | Det | both | nominal point (as stated); PVT envelope reported, not bounded |
| `AREA` | Area (block bounding box) | ≤ 0.04 mm² | ≤ 0.02 mm² | Det | both | — |
| `AREA-EFF` | Area efficiency (layout economy) | `klt economy`: `bbox_tightness` = 1.0; `dead_margins_um` ≤ 5 µm on every edge; largest single empty region ≤ 10 % of the bounding box; utilization ≥ 0.40; `economy-review` verdict `pass` | utilization ≥ 0.60 | Det | both | — |
| `IF` | Interface | 32-bit valid/ready conditioned stream; raw tap never gated; sticky `fault` with source bits; on-demand test; loads per "External boundary" | — | Det | digital | — |
| `PDN` | Digital partition power delivery (T1 item 11) | All three reads of `flow/README.md` pass on the routed digital partition: `power.pdn: true` in the P&R response, `power_connectivity.status: "match"` in a gate-level `klt lvs`, and a `klt erc` supply read with one island per supply and zero `missing_tie` | — | Det | digital | — |
| `CORNERS` | PVT and statistical corner matrix | 45-point analog PVT factorial, three paired digital liberty corners, mismatch Monte Carlo ≥ 1000 samples × 3 points, transient noise ≥ 8 runs per bound corner, as defined in "Operating box" | — | Det | both | — |

## Test conditions

What each row is measured on, with what, and what would count as evidence.
"Pre-silicon" evidence is an append-only record under `sim/` or
`verification/`; "silicon" evidence is a record under `measurements/`. A row
whose only evidence can be silicon says so and is not claimed earlier.

| ID | Test condition and external model | Pre-silicon evidence | Silicon evidence | Flag |
|---|---|---|---|---|
| `VDD` | Ideal source at each of 1.08, 1.20, 1.32 V; every other row re-evaluated at all three and at both temperature ends | 45-point factorial for the analog partition; three liberty corners for the digital partition | operating-life and corner characterization | — |
| `ENT-SRC` | Ring array sized by the law under "Entropy model and sizing law"; rings at non-integer nominal frequency ratios; each ring on its own supply branch from the block rail (no shared segment between rings) | jitter-energy characterization of the delay cell (the `a` constant) across the factorial; aperture measurement of the sampler cell | — | `GATE` |
| `H-RAW` | Transient-noise SPICE with calibrated physical noise (see "Entropy model"), at the entropy-binding corner, at the rated sample clock, ≥ 8 independent runs; deterministic runs are **not** evidence of entropy | Stochastic-model lower bound from measured jitter statistics (Baudet bound, see below), reported with its run count and the seed caveat of "Entropy model" §1; negative controls listed under INJ | SP 800-90B §6 IID/non-IID estimators on the raw tap | `GATE`, `TOOL-GAP` |
| `RAW-TAP` | `f_s,max` computed from the measured `a`, `E_cycle` and sampler resolution at the entropy-binding corner with margin M = 1.5, and published in the characterization report | sizing tool with a `--check` that re-evaluates the inequality over the measured grid | re-derived from measured jitter | `GATE` |
| `H-COND` | Output of COND fed by the behavioural raw model and by transient-noise raw streams; ≥ 10⁶ conditioned bits; credited per §3.1.5.2 with `n_in` = 128, `n_out` = `n_w` = 32, `h_in` = H-RAW × 128 | SP 800-90B §6.1/§6.2 estimators on the simulated stream (design-stage estimate, labelled as such) | SP 800-90B validation on the conditioned output | — |
| `COND` | RTL checked bit-exact against a normative behavioural model; state cleared at every block boundary; one output word a function of exactly 128 raw samples and of no earlier sample | cocotb bench, randomized and directed vectors | — | — |
| `HT` | Both tests on the raw stream before conditioning, at full `f_s`, undecimated; APT evaluated once per 1024-sample window; RCT and liveness continuous; liveness is an RCT with `C_LIVE` = C_RCT on each ring's own sampled bit. Detection latency: APT ≤ 2048 samples, RCT ≤ 2 × C_RCT, liveness ≤ 2 × C_RCT | cocotb replay of RCT/APT over ≥ 10⁹ simulated raw samples from the behavioural model, false-positive rate measured and compared with α; cutoffs computed by the formula tool, not hard-coded | health-test counters read over operating life | — |
| `HT-FA` | Arithmetic bound under the worst-case biased iid source at H₀ = 0.5 (RCT interval 1/(α·`f_s`), APT interval W/(α·`f_s`)), reproduced by the formula tool; the two-trip policy exercised in cocotb with injected single and repeated trips | formula tool `--check`; cocotb fault-policy bench | `trip_count` read over operating life | — |
| `TTFV` | Cycle count from `enable` rising to first `data_valid`, `data_ready` high | cocotb bench; arithmetic: (1024 + 128 + 4) sample periods = 144.5 µs at 8.0 MHz | — | — |
| `RATE` | Sustained: counted over ≥ 10⁶ sample periods with `data_ready` high; the floor is `f_s` ÷ K | gate-level simulation of the digital partition; `f_s,max` from RAW-TAP must exceed 8.0 MHz for the row to be met | — | `HIGH-RISK`, `GATE` |
| `INJ` | Statistical (the entropy half) with a deterministic fault-latency bound. Ripple source `30 mV × sin(2πf·t)` in series with `VDD`; f on a geometric sweep 10 kHz–200 MHz at ≥ 20 points per decade plus a dense set (±5 %, 21 points) around every `f_osc,i`/m and m·`f_osc,i` for m ≤ 16 and every `f_s`/m, m ≤ 16. At each point: ≥ 8 transient-noise runs at the binding corner | Model H-RAW at every point (bound ≥ 0.50), or `fault` within 2048 samples. Negative controls, each with zero physical noise: (a) rings driven to one common frequency — RCT or APT must latch `fault`; (b) one ring stopped — liveness must latch `fault`; (c) rings at non-integer ratios — the statistical battery must show the entropy collapse, and whether RCT/APT respond is recorded, not assumed | conducted ripple injection on the supply pin | — |
| `PWR` | Average `VDD` current over ≥ 1024 sample periods, all outputs loaded with 50 fF and toggling, `data_ready` high; analog at `mos_tt`/25 °C/1.20 V, digital at `sg13g2_stdcell_typ_1p20V_25C` | SPICE for the analog partition; gate-level activity-based power for the digital partition; roll-up with both terms labelled | current measurement | — |
| `AREA` | Bounding-box area of the top-level block in the committed GDS, guard ring included, pad ring excluded, read from `klt economy` | `klt economy` on the composed layout | — | — |
| `AREA-EFF` | `klt economy` with `--area-eff-*` bounds from the row, on the same layout; `economy-review` verdict recorded beside the numbers | `klt economy --area-eff-...` report and the review artifact | — | — |
| `IF` | cocotb benches: valid/ready protocol, raw tap available in every state including `fault`, `clear_fault` and `test_req` behaviour; STA on the three liberty corners with the stated loads | protocol benches; `klt sta` across the three corners | — | — |
| `PDN` | The three reads of `flow/README.md` on the routed digital partition; every `klt place-and-route` request carries a `power` block | `klt place-and-route`, `klt lvs` (`reference.form: gate-level-verilog`), `klt erc` reports | — | `GATE` (no tap or endcap master in the pinned library — see "Power delivery") |
| `CORNERS` | Every Det row: full factorial pass/fail with the binding corner recorded. Every Stat row: Monte Carlo and transient-noise campaigns with the stated seeds and counts | `klt sim` envelopes per row; `klt yield` for the statistical rows | corner and operating-life characterization | `TOOL-GAP` (transient-noise seeds) |

## Entropy model and sizing law

This section is the physical model the H-RAW, RAW-TAP and RATE rows are
computed from. It is adopted from the fleet's two TRNG repositories, with the
constants they measured and the corrections their records accumulated
([`DR-0001`](decision-records/DR-0001-target-spec.md) lists each adopt-or-keep
decision).

### 1. Device noise to timing jitter

`sg13_lv` devices are PSP 103.6 cards whose channel noise is set by the
thermal factor `fnto` and the flicker terms `nfalw`, `nfblw`, `nfclw`, `efo`
(P — `sg13g2_moslv_parm.lib` lines 124–126 for the nMOS, 405–407 for the
pMOS; `fnto` 1.0 and 1.85). On this toolchain (S — `2AMLogic/sg13g2-dll`,
record 0014):

- An ngspice **transient** of these models contains **no device noise**: only
  explicitly declared `trnoise`/`trrandom` sources contribute. A plain
  transient is deterministic and is never entropy evidence.
- An ngspice **`.noise`** analysis *does* sum the device noise. It is the
  source of every injected equivalent: the output-referred band integral at
  the cell's operating point is the target a noise equivalent must reproduce.
- The equivalent is one shunt-current `trnoise` source per node, amplitude
  **calibrated on the very deck that runs it** (ngspice's `trnoise` amplitude
  is a process rms whose delivered density is deck-context dependent); the
  series-voltage form aborts the transient at the first driven edge.
- A statically calibrated equivalent over-predicts a switched stage's timing
  spread (0.60 measured on the known case). The ratio is reported, never
  claimed as headroom.
- Flicker is excluded from the transient: ngspice's transient noise
  underestimates 1/f, so the simulated jitter — and everything derived from
  it — is a **lower bound** on the physical value.
- `trnoise` streams are seeded from the process id and cannot be pinned or
  reported ([klayout-tools#5772](https://github.com/2AMLogic/klayout-tools/issues/5772)).
  Independence is real (≥ 8 sequential fresh processes, pairwise-distinct
  outputs); recorded seed values are not available until that gap closes.
  Mismatch Monte Carlo is unaffected: its `agauss` draws are reproducible
  with `setseed` and `reset` (S — `2AMLogic/pdks`, mismatch examples).

### 2. Jitter to phase, phase to entropy

For a ring of period `T₀` whose phase performs a random walk, the jitter
accumulated over a sample interval `T_s` is `σ²_acc(T_s) = κ² · T_s` with
`σ²_acc(t) = κ² · t` (white accumulation; measured exponent 0.47–0.50 on the
gf180 starved cell). With `σ₁² = κ² · T₀` the per-ring normalized phase
variance is

```
Q₁ = σ₁² · T_s / T₀³
```

and Baudet, Lubicz, Micolod and Tassiaux bound the min-entropy of one sampled
bit of that ring by (L, as quoted by S — gf180-trng DR-0007)

```
H ≥ 1 − (4 / (π² · ln 2)) · exp(−4π² · Q₁)
```

For N independent rings whose sampled bits are XOR-combined the variances
add, `Q_array = Σ Q_i`, and the bound holds with `Q₁` replaced by `Q_array`.
No "piling-up" bonus is credited for the XOR (the single-ring bound is used
unchanged). That is gf180-trng's conservative reading (S, DR-0007 §2), kept
here: its argument for a bonus rests on a first-harmonic truncation of the
phase distribution that is invalid exactly in the low-Q regime this design
works in.

`H = 0.5` requires `Q_H₀ = 3.96 × 10⁻³`; `H = 0.75` requires `2.15 × 10⁻²`.

### 3. The sizing law

The array **shall be sized so that, at the entropy-binding corner and at the
rated sample clock**,

```
Q_array(T_s) ≥ M · Q_H₀ ,    Q_H₀ = 3.96 × 10⁻³ ,    M = 1.5
```

`M = 1.5` is margin on the *model*. It is not sized to cover the measurement
uncertainty on `Q` itself (a factor 2–4 on the gf180 grid); that uncertainty
is a named risk, closed by measurement.

Three constraints bound the free design variables (ring stage count, ring
period `T₀`, ring count N, ring power). All three must hold at once:

1. **Entropy.** gf180-trng measured, over a 27-point PVT grid of inverter
   rings, that the random-walk rate times the ring's dissipated power is set
   by temperature alone: `κ² · P_ring = a · k_B · T` with `a = 1.79 ± 0.14`
   for plain cells and 7.32 (binding corner, accumulating component) to 24.84
   (lag-1 mean) for its series-starved cell. With `E_cycle = P_ring · T₀` the
   energy switched per ring cycle, this puts the sizing inequality in the form
   (S — gf180-trng DR-0010, its equation `(★)`)

   ```
   Q_array = a · k_B · T · T_s · P_rings / E_cycle²
   ```

   so the sample-rate ceiling at the entropy floor is linear in the total
   ring power and in the jitter-energy constant, and **inverse square** in
   the energy per ring cycle. It does not depend on N or on ring frequency
   separately. `a` has never been measured on SG13G2.
2. **Sampler resolution.** Each ring's output is sampled by its own sampler
   cell, so the ring half-period must be long against the sampler's aperture:
   `T₀ ≥ 2 · A_s · margin`, with `A_s` the measured setup-plus-hold aperture
   of the chosen sampler cell. The IHP library flip-flop `sg13g2_dfrbp_1`
   has setup −0.037 to +0.515 ns and hold −0.339 to +0.064 ns at the typical
   corner (P — its liberty timing tables), too slow to sample a ring of a few
   hundred picoseconds; the sampler is a custom cell and its aperture is
   measured, not assumed.
3. **Injection tolerance.** N ≥ 2 with deliberately non-integer nominal
   frequency ratios, each ring on its own supply branch — the XOR-combined
   ring-array family whose injection tolerance Sunar–Martin–Stinson analyzed
   (L); SP 800-90B §3.1.6 counts sampled, XOR-combined rings as one noise
   source.

`f_s,max` — the RAW-TAP ceiling — is the largest `1/T_s` at which constraint
1 holds with M = 1.5 at the entropy-binding corner. It is a ceiling on what
an integrator may clock, not a target: above it the H-RAW floor is void.

### 4. Why these rows carry `HIGH-RISK`

DR-0001 §"First-cut sizing" evaluates constraint 1 with the only constants
the fleet has measured and planning values for the rest. The result: the
2.0 Mbit/s conditioned floor needs the SG13G2 jitter-energy constant `a` to
lie between about 2 and 3.5 at the rated power — a quantity nobody has
measured on this PDK. That sits inside the gf180 range (1.79–7.32) only if
the delay cell's switched capacitance stays near the minimum-size value
(about 1.5 fF per stage); at 2.5 fF per stage the requirement (5.6–9.6)
leaves the measured range. Both siblings started from a 1 Mbit/s-class rate
row and moved it on their own measurements — sky130-trng by 20×, gf180-trng
by 500×. This spec keeps the operator's floor because no SG13G2
measurement contradicts it, flags it, and makes the jitter-energy bench the
first consumer of the harness.

## Health-test parameters

Formulas per SP 800-90B §4.4 (L), parameterized in the assessed min-entropy
H so that a change of H is an edit to one parameter, not a redesign. Both
cutoffs are computed by a formula tool, never hard-coded. **H₀ = 0.5
bit/sample is the design point of H** — the value the cutoffs are computed
from until H is measured, equal to the H-RAW floor. If the measured
worst-corner H differs, the cutoffs are recomputed from it by record; the
cutoffs are never looser than the measured H supports.

- **RCT**: `C_RCT = 1 + ⌈(−log₂ α) / H⌉`.
- **APT**, binary source, window `W = 1024`: `C_APT` is the smallest `C` with
  `Pr(B ≥ C) ≤ α` for `B ~ Binomial(W, 2^(−H))` — the standard's own
  spreadsheet form `1 + CRITBINOM(W, 2^(−H), 1 − α)`.
- **α**: the row's bound is α ≤ 2⁻³⁰ per evaluation. The design point is
  **2⁻⁴⁰**, inside the band SP 800-90B §4.3 recommends (2⁻²⁰ to 2⁻⁴⁰) and
  the value gf180-trng ratified and sky130-trng adopted, chosen here for the
  rate: the RCT's
  worst-case false-alarm rate is α per sample, 134 s apart at 2⁻³⁰ and 8 MHz.

Cutoffs at the design-point H₀ = 0.5, and at the stretch:

| α | H = 0.50: C_RCT / C_APT | H = 0.75: C_RCT / C_APT | H = 1.00: C_RCT / C_APT |
|---|---|---|---|
| 2⁻³⁰ (bound) | 61 / 810 | 41 / 703 | 31 / 609 |
| 2⁻⁴⁰ (design point) | **81 / 824** | 55 / 719 | 41 / 625 |

The 2⁻⁴⁰ column reproduces gf180-trng DR-0002's table and the formula
reproduces SP 800-90B Table 2 exactly (DR-0001 §"Reproduction").

**Degeneracy floor.** `C_APT` cannot exceed W. At 2⁻⁴⁰ it reaches 1024 at
H = 0.04 and no valid cutoff exists at H ≤ 0.03: the APT can never trip and
the block would carry a health test that is structurally unable to fail.
This parameterization is meaningful only for H ≳ 0.05. If the measured H
lands below that, the response is structural (decimation ahead of the tests,
a larger W, or fixing the source) by superseding record — never a lower row
of the table.

**Failure policy** (SP 800-90B §4.3 items 2 and 6):

1. A first trip of RCT, APT or any ring's liveness RCT gates the conditioned
   output at once, increments `trip_count`, and re-runs the start-up test.
2. A second trip inside that re-run latches `fault` and its `fault_src` bit.
   The conditioned path stays gated until `clear_fault` and a passing
   start-up test.
3. The raw tap is never gated: it keeps producing in every state, including
   `fault`, so a consumer can read the stream that failed.
4. Start-up test: 1024 consecutive raw samples must pass both tests before
   `data_valid` can rise. It runs after `enable`, after `clear_fault`, and
   on `test_req` (the standard's on-demand test).

Health tests observe the raw stream **before** conditioning.

## Area and area efficiency

`AREA` is the absolute bound: the drawn bounding box of the top-level block.
`AREA-EFF` is the companion row that tells area the block *needs* from area
the block *wastes*, per the area-efficiency convention of
[`design-evidence-tiers.md`](https://github.com/2AMLogic/klayout-tools/blob/main/docs/design-evidence-tiers.md)
(klayout-tools#1086). Its three components:

- **Hard bounds on unambiguous waste** — `bbox_tightness` = 1.0 (the box does
  not extend past drawn content), `dead_margins_um` ≤ 5 µm on each edge, no
  single empty region above 10 % of the box. No analog-legitimacy defence
  applies to these.
- **Calibrated bound** — utilization ≥ 0.40, the low end of the 0.40–0.65
  range that convention gives mixed-signal top-level integration. It is a
  provisional floor: the convention sets analog-kind floors from a block's
  own evidence, so the first `klt economy` read may move it by record.
- **Judgment layer** — an `economy-review` verdict of `pass`, which
  distinguishes guard rings, matching symmetry and isolation spacing from
  waste as the numbers cannot.

A revision of `AREA` requires a passing `AREA-EFF` read at the proposed size
before it is ratified.

For sizing, not as rows: 1 gate equivalent (`sg13g2_nand2_1`) is 7.26 µm²
(P — `sg13g2_stdcell.lef`, 1.92 × 3.78 µm). The digital section should be
held to ≤ 0.020 mm² placed, the analog partition to ≤ 0.015 mm² and
integration (guard ring, fill, straps) to ≤ 0.005 mm². The siblings' area
rows both missed: gf180-trng by 3.5×, on a digital section its DR-0019 found
output-FIFO-dominated before DR-0020 cut the FIFO to two words; sky130-trng's
four-word layout by 2.5×. This spec adopts a two-word output FIFO and the
port list above as the whole register surface from the start.

## Power delivery (digital partition, T1 item 11)

Every digital claim built on a `klt place-and-route` run is gated on the
three reads `flow/README.md` names, not on a routed `status: ok`: the P&R
response's `power.pdn: true` with a named tapcell master; `power_connectivity.status: "match"`
from a `klt lvs` against a gate-level Verilog reference; and a `klt erc`
supply read with one island per supply and zero `missing_tie`. `row_rail.emitted: true`
is not evidence of a PDN.

Facts read from the pinned library (P, `ihp-sg13g2/libs.ref/sg13g2_stdcell`):
power and ground pins of every cell are on **Metal1**, which
`sg13g2_tech.lef` routes horizontally, so straps must run vertically —
TopMetal1 (vertical, 2 µm thick, 18 mΩ/□ typical — process spec §2.13) is
the candidate strap layer. The library has **84 macros and no tap or endcap
master** (classes: 77 CORE, 1 CORE ANTENNACELL, 6 CORE SPACER; `fill_*` and
`decap_*` only). Whether the cells carry their own body ties is to be read
from the GDS before the first P&R; if they do not, a tap cell is a
prerequisite the PDN row's `GATE` names.

## Evidence rules

- **Append-only.** A re-run is a new record; a result is superseded by a later
  record that says why, never by deletion.
- **Every claim carries its corner.** No nominal-only results.
- **Physical noise, and its absence.** An entropy claim rests on transient-noise
  runs with calibrated physical noise. The same benches carry deterministic
  zero-noise and locked-oscillator negative controls, and the health tests'
  response to them is recorded. A deterministic oscillation is not evidence
  of entropy; a health test that does not trip on a zero-noise stream is a
  finding to record, not to hide.
- **Behavioural model is normative; RTL implements it.** The digital
  partition is specified by a behavioural model; cocotb benches check the RTL
  bit-exact against it; statistical and health-test replays run on the model.
- **Silicon is the final gate.** SP 800-90B validation attaches to measured
  silicon. A simulated min-entropy estimate is not an entropy assessment and
  is never presented as one.

## Changes from the draft

The README table this document replaces was marked `DRAFT`. Differences:

- `Area` split into `AREA` (the draft's bound, unchanged) and `AREA-EFF` (new).
- Rows added that the draft carried only as prose or not at all: `ENT-SRC`,
  `RAW-TAP`, `COND`, `HT-FA`, `TTFV`, `IF`, `PDN`, `CORNERS`.
- `PWR` nominal temperature kept at 25 °C, now with its reason stated (the
  digital liberty corner) instead of silently.
- The health-test bound is written as α ≤ 2⁻³⁰ per evaluation with a stated
  design point; the draft gave no number.
- Every number the draft carried is unchanged — 1.2 V ± 10 %, −40 to 125 °C,
  0.50 and 0.75 bits per sample, 0.99 bits per bit, 2.0 and 10 Mbps, ±30 mV,
  1.0 and 0.4 mW, 0.04 and 0.02 mm² — with units written in SI form
  (Mbit/s, bit/sample, bit/bit).

## Open items

Each names its gate. None blocks design work on the rows it does not touch.

1. **SG13G2 jitter-energy constant `a` and delay-cell switched energy**
   (`E_cycle`) — unmeasured. Gate for ENT-SRC, RAW-TAP, RATE and the
   H-RAW verdict. First bench: the jitter-energy characterization on the
   chosen delay cell across the 45-point factorial.
2. **Sampler aperture `A_s`** for the custom sampler cell — unmeasured. Gate
   for the ring period and therefore N.
3. **Entropy-binding corner** — expected `mos_ss` / +125 °C / 1.08 V, by
   sibling precedent (gf180-trng DR-0015 found it there) and by a first-order
   reading of the law: ring current and `V³` fall at the hot, slow,
   low-voltage point faster than `k_B·T` rises. Confirmed or moved by the
   campaign.
4. **Tap and endcap masters** for the digital partition — absent from the
   pinned library. Gate for PDN.
5. **Transient-noise seed recordability** — klayout-tools#5772. Until it
   closes, transient-noise evidence states its seeds are pid-sourced and
   unreproducible.
6. **PDK pin.** This document reads IHP-Open-PDK release v0.3.0, commit
   [`5cccb161`](https://github.com/IHP-GmbH/IHP-Open-PDK/commit/5cccb161f7492697cfa52eb14dc03beb00bdca9e),
   the release the fleet's PDK bootstrap pins and sanity-checks. A later
   release exists (v.0.4.0, published 2026-11-19). A pin bump re-reads every
   (P) row before anything else is rebuilt on it.
7. **Vetted conditioner cost.** The H-COND stretch needs a costed estimate of
   a serialized AES-CBC-MAC or SHA-3 conditioner in `sg13g2_stdcell`. The
   only fleet figure is gf180-trng's (88–124 % of its block budget at 3.3 V);
   this library's gate is smaller, so the answer may differ.
